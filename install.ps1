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

$repoRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $repoRoot

# 1) 上游 freqtrade（钉死版本见 freqtrade_version.txt）
$version = (Get-Content .\freqtrade_version.txt | Where-Object { $_ -match '^\d{4}\.' } | Select-Object -First 1).Trim()
if (-not $version) { $version = "2026.5.1" }
$ftDir = Join-Path $repoRoot "freqtrade-src"
if (Test-Path $ftDir) {
    Write-Host "[1/4] freqtrade-src 已存在，检查是否为干净的 $version ..."
    git -C $ftDir status --porcelain | ForEach-Object { Write-Host "  $_" }
} else {
    Write-Host "[1/4] 浅克隆上游 freqtrade $version 到 freqtrade-src ..."
    git clone --depth 1 --branch $version https://github.com/freqtrade/freqtrade.git freqtrade-src
}

# 2) 应用补丁（已应用过则跳过：先 --reverse --check 探测）
#    注意：探测命令在“未应用”时必然以非 0 退出并向 stderr 写报错，
#    这是预期流程而非脚本错误。必须用 cmd.exe 或把 stderr 同时重定向到 stdout，
#    否则 PowerShell 的 $ErrorActionPreference=Stop 会把原生命令的 stderr 当终止错误抛出、
#    在探测阶段就把脚本打断（表现为 error: patch failed ... interface.py）。
$patch = (Resolve-Path .\patches\freqtrade-core.patch).Path
Write-Host "[2/4] 应用 FreqHedge 补丁 ..."
$probeOut = & cmd /c git -C $ftDir apply --reverse --check $patch 2>nul
$probeCode = $LASTEXITCODE
if ($probeCode -eq 0) {
    Write-Host "  补丁已应用，跳过。"
} else {
    # 未应用：先正向 --check，通过后再真正 apply；任一步失败都给出明确可操作提示
    git -C $ftDir apply --check $patch
    if ($LASTEXITCODE -ne 0) {
        throw "补丁 --check 失败：freqtrade-src 不是干净的 $version 基线，请删除该目录后重跑。"
    }
    git -C $ftDir apply $patch
    Write-Host "  补丁应用成功。"
}

# 3) 虚拟环境 + 依赖
Write-Host "[3/4] 创建 venv 并安装依赖 ..."
if (-not (Test-Path .\venv\Scripts\python.exe)) {
    & $Python -m venv venv
}
& .\venv\Scripts\python.exe -m pip install --upgrade pip
& .\venv\Scripts\python.exe -m pip install -r .\freqtrade\requirements.txt
& .\venv\Scripts\python.exe -m pip install -e .\freqtrade-src
if (-not $SkipFrontend) {
    Write-Host "  安装前端依赖 (pnpm install) ..."
    Push-Location .\frontend
    try { & pnpm install } finally { Pop-Location }
}

# 4) backend/.env（不存在才复制模板；存在则不动，避免覆盖已有密钥）
Write-Host "[4/4] 准备 backend/.env ..."
if ((Test-Path .\backend\.env) -and -not $Force) {
    Write-Host "  backend/.env 已存在，跳过（加 -Force 可覆盖模板）。"
} else {
    Copy-Item .\.env.example .\backend\.env -Force
    Write-Host "  已生成 backend\.env，请在其中至少填写 FREQHEDGE_SECRET_KEY 和 FREQHEDGE_FREQTRADE_DIR（绝对路径指向 freqtrade-src）。"
}

Write-Host ""
Write-Host "完成。启动后端：cd backend; ..\venv\Scripts\python.exe -m uvicorn app.main:app --reload --port 9000"
Write-Host "启动前端：cd frontend; pnpm dev"
