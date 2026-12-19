# FreqHedge 对上游 freqtrade 的本地修改
#
# 基线：freqtrade 2026.5.1（以 freqtrade/freqtrade/__init__.py 的 __version__ 为准）
# 应用顺序：本目录按文件名排序逐个应用；全部成功后才能 pip install -e。
#
# 打 patch 前请确保 freqtrade checkout 是干净的上游版本且未打过任何 patch；
# 重复打 patch 会失败，此时先 git -C freqtrade-src checkout -- . 还原再重试。
#
# 推荐安装方式（见根目录 README「快速开始」）：单独浅克隆上游到 freqtrade-src，
# 在该 checkout 内部应用补丁（补丁路径相对上游仓库根目录），
# 再用环境变量 FREQHEDGE_FREQTRADE_DIR 指向该目录。不要在仓库内名为
# freqtrade 的目录上建 Junction——该目录已存在（仅含 requirements.txt），
# 建链接会报 DirectoryNotEmpty。
#
# 生成方式（维护者）：在基线 commit 与当前 HEAD 之间 diff 导出：
#   git diff <baseline> HEAD -- freqtrade/freqtrade/ > patches/freqtrade-core.patch
# 注意路径前缀为 a/freqtrade/...，在 freqtrade checkout 根目录执行：
#   git -C freqtrade-src apply <freqtrade-core.patch 的绝对路径>

2026.5.1
2026-12-20
