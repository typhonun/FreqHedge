# FreqHedge 对上游 freqtrade 的本地修改
#
# 基线：freqtrade 2026.5.1（以 freqtrade/freqtrade/__init__.py 的 __version__ 为准）
# 应用顺序：本目录按文件名排序逐个应用；全部成功后才能 pip install -e。
#
# 打 patch 前请确保 freqtrade/ 是干净的上游 checkout 且未打过任何 patch；
# 重复打 patch 会失败，此时先 git -C freqtrade checkout -- . 还原再重试。
#
# 生成方式（维护者）：在基线 commit 与当前 HEAD 之间 diff 导出：
#   git diff <baseline> HEAD -- freqtrade/freqtrade/ > patches/freqtrade-core.patch
# 注意路径前缀为 a/freqtrade/...，在仓库根目录执行：
#   git -C freqtrade apply --directory=. ../patches/freqtrade-core.patch
# 或进入 freqtrade 目录后：git apply ../patches/freqtrade-core.patch

2026.5.1
2026-12-20
