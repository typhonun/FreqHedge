# FreqHedge 一键安装前置步骤（Windows PowerShell）
# 做四件事：浅克隆上游 freqtrade → 应用 patches → 建 venv 并装依赖 → 生成 backend/.env（若不存在）。
# 用法（在本脚本所在仓库根目录执行）：
#   powershell -ExecutionPolicy Bypass -File .\install.ps1
# 可选参数：-Python py -3.12（默认 python）、-SkipFrontend（跳过前端 pnpm install）、-Force（覆盖 backend/.env）
param(
    [string]$Python = "python",
    [switch]$SkipFrontend,
    [switch]$Force
)
$ErrorActionPreference = "Stop"
# PS 7.3+：原生命令非 0 退出默认抛终止错误；本脚本多处需要按退出码分支，显式关闭。
if ($PSVersionTable.PSVersion.Major -ge 7) { $PSNativeCommandUseErrorActionPreference = $false }

# 按退出码分支执行 git：经 cmd.exe 子进程执行，重定向参数在 cmd 内解析，
# 退出码直接由子进程返回，不经 PowerShell 管道（避免 PS5.1 把 stderr 当终止错误、
# 以及 2>&1 | Out-Null 时 $LASTEXITCODE 被管道命令覆盖的问题）。
# PS5.1 与 PS7 行为一致；探测/校验丢弃输出，克隆/status 保留输出。
function Invoke-GitQuiet {
    param([string[]]$GitArgs)
    $argStr = ($GitArgs | ForEach-Object { '"' + ($_ -replace '"', '\"') + '"' }) -join ' '
    $old = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    $null = & cmd /c "git $argStr 2>nul"
    $code = $LASTEXITCODE
    $ErrorActionPreference = $old
    return $code
}
function Invoke-GitNormal {
    param([string[]]$GitArgs)
    $argStr = ($GitArgs | ForEach-Object { '"' + ($_ -replace '"', '\"') + '"' }) -join ' '
    $old = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    & cmd /c "git $argStr"
    $code = $LASTEXITCODE
    $ErrorActionPreference = $old
    return $code
}

$repoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $repoRoot

# 1) 上游 freqtrade（钉死版本见 freqtrade_version.txt）
$version = (Get-Content .\freqtrade_version.txt | Where-Object { $_ -match '^\d{4}\.' } | Select-Object -First 1).Trim()
if (-not $version) { $version = "2026.5.1" }
$ftDir = Join-Path $repoRoot "freqtrade-src"
if (Test-Path $ftDir) {
    Write-Host "[1/4] freqtrade-src 已存在，检查是否为干净的 $version ..."
    $null = Invoke-GitNormal @("-C",$ftDir,"status","--porcelain")
} else {
    Write-Host "[1/4] 浅克隆上游 freqtrade $version 到 freqtrade-src ..."
    $cloneRc = Invoke-GitNormal @("clone","--depth","1","--branch",$version,"https://github.com/freqtrade/freqtrade.git",$ftDir)
    if ($cloneRc -ne 0) { throw "克隆 freqtrade 失败（退出码 $cloneRc），请检查网络后删除 freqtrade-src 重跑。" }
}

# 2) 应用补丁（已应用过则跳过：先 --reverse --check 探测）
#    探测在“未应用”时必然非 0 退出，这是预期分支而非错误：
#    只看 $LASTEXITCODE；不要用 2>nul（PowerShell 的 Out-File 不支持 NUL 设备，会抛 OpenError）。
#    注意：浅克隆 + git pull 后，补丁文件在本机可能已被 core.autocrlf 转成 CRLF，
#    而上游源码是 LF，CRLF 补丁的上下文必然对不上而 apply 失败。
#    因此先把补丁规范化为 LF-only 的临时文件再应用，不修改仓库内的原文件。
$patchSrc = (Resolve-Path .\patches\freqtrade-core.patch).Path
$patch = Join-Path $env:TEMP ("freqhedge-" + [guid]::NewGuid().ToString("N").Substring(0,8) + ".patch")
$patchBytes = [System.IO.File]::ReadAllBytes($patchSrc)
$patchText = [System.Text.Encoding]::UTF8.GetString($patchBytes).Replace("`r`n", "`n").Replace("`r", "`n")
[System.IO.File]::WriteAllBytes($patch, [System.Text.Encoding]::UTF8.GetBytes($patchText))
Write-Host "[2/4] 应用 FreqHedge 补丁 ..."
$probeCode = Invoke-GitQuiet @("-C",$ftDir,"apply","--reverse","--check",$patch)
if ($probeCode -eq 0) {
    Write-Host "  补丁已应用，跳过。"
} else {
    # 未应用：先正向 --check，通过后再真正 apply
    $checkCode = Invoke-GitQuiet @("-C",$ftDir,"apply","--check",$patch)
    if ($checkCode -ne 0) {
        throw "补丁 --check 失败：freqtrade-src 不是干净的 $version 基线（或补丁上下文不匹配），请删除该目录后重跑；仍失败请把这一步的 git 输出贴出协助定位。"
    }
    $applyRc = Invoke-GitNormal @("-C",$ftDir,"apply",$patch)
    if ($applyRc -ne 0) { throw "补丁应用失败（退出码 $applyRc）。" }
    Write-Host "  补丁应用成功。"
}
Remove-Item -Force $patch -ErrorAction SilentlyContinue

# 3) 虚拟环境 + 依赖
Write-Host "[3/4] 创建 venv 并安装依赖 ..."
if (-not (Test-Path .\venv\Scripts\python.exe)) {
    & $Python -m venv venv
}
& .\venv\Scripts\python.exe -m pip install --upgrade pip
& .\venv\Scripts\python.exe -m pip install -r .\backend\requirements.txt -c .\backend\constraints.txt
& .\venv\Scripts\python.exe -m pip install -e .\freqtrade-src
if (-not $SkipFrontend) {
    Write-Host "  安装前端依赖 (pnpm install) ..."
    Push-Location .\frontend
    try { & pnpm install } finally { Pop-Location }
}

# 4) backend/.env（不存在才复制模板；存在则不动，避免覆盖已有密钥）
#    随后自动补齐缺失/留空的固定运行期机密，保证生产模式可直接启动且重启不漂移。
Write-Host "[4/4] 准备 backend/.env ..."
if ((Test-Path .\backend\.env) -and -not $Force) {
    Write-Host "  backend/.env 已存在，跳过模板覆盖（加 -Force 可覆盖模板）。"
} else {
    Copy-Item .\.env.example .\backend\.env -Force
    Write-Host "  已生成 backend\.env。"
}
& .\venv\Scripts\python.exe .\backend\scripts\ensure_env_secrets.py .\backend\.env
Write-Host "  请确认 backend\.env 中 FREQHEDGE_FREQTRADE_DIR 指向 freqtrade-src（绝对路径）。"

Write-Host ""
Write-Host "完成。启动后端：cd backend; ..\venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 9000"
Write-Host "启动前端：cd frontend; pnpm dev"
