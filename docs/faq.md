# FAQ

## FreqHedge 是什么？

Freqtrade 负责执行交易策略，FreqHedge 负责把多个 Freqtrade 实例组织成完整工作流：配置策略 → 准备数据 → 回测验证 → 启动机器人 → 实时监控 → 复盘与调整。

## 它能保证收益吗？

不。FreqHedge 是交易管理工具，**不承诺收益，也不构成投资建议**。加密货币交易风险很高，请自行评估。

## 支持哪些交易所？

通过 Freqtrade / ccxt 支持其兼容的主流交易所（如 Binance、OKX、Bybit 等）；具体以 Freqtrade 的上游支持为准。

## 接入实盘前要注意什么？

先使用 `dry_run`（模拟盘）验证，再逐步接入真实账户；验证手续费、滑点、杠杆与保证金设置；确保交易所已处于双向持仓模式（同时启用多空时需要）。

## 为什么部署时还要单独克隆 freqtrade？

上游 freqtrade 不随本仓库分发。安装脚本会浅克隆钉死版本并应用 `patches/freqtrade-core.patch`，然后 editable 安装，以便使用双向持仓、回测进度等本地修改。版本见 `freqtrade_version.txt`。

## 可以同时运行多个策略吗？

可以。每个 bot 是独立运行单元，Long / Short 各用独立 Freqtrade 进程；配置、日志、交易记录按 bot 隔离。

## 项目是开源的吗？可以商用/二次分发吗？

是，以 GNU GPL v3.0 开源。你可以按 GPLv3 使用、修改与再分发（再分发须保留版权声明与许可）。项目名称与 Logo 不在 GPL 授权范围内，详见 [商标声明](TRADEMARK.md)。

## 有订阅/云版本吗？

当前自托管版**功能完整且免费**，默认不启用任何授权门控。项目保留了可选的订阅授权层（`license-server/`），作为未来托管（云）版的可选骨架。详见 [许可证](license.md)。

## 遇到问题去哪里反馈？

在 GitHub 提 Issue（附上环境、日志与复现步骤）：<https://github.com/typhonun/FreqHedge/issues>。
