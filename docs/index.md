---
title: FreqHedge
description: 用 Web 界面管理多个 Freqtrade 交易机器人（DCA / 动态网格 / 多空对冲）的开源量化管理平台
---

# FreqHedge

用 Web 界面管理多个交易机器人：**DCA** 与**动态网格**（手动单币 / 多因子多币 / 多空对冲），支持弹性仓位、超时释放、最优筛选，统一回测、监控、复盘与组合级风控。

Freqtrade 负责执行交易策略，FreqHedge 负责把多个 Freqtrade 实例组织成完整工作流：

```text
配置策略 → 准备数据 → 回测验证 → 启动机器人 → 实时监控 → 复盘与调整
```

适合希望用 Web 界面管理量化交易的个人用户和小型团队，尤其适合同时运行多策略、多交易对或多方向机器人的场景。

## 它能帮你解决什么

- 不再为每个机器人手动维护配置文件、端口和启动命令；
- 不再在多个终端和日志文件之间切换查看持仓；
- 回测与实盘共用同一份策略参数，保存的配置可直接用于回测和启动；
- 在 K 线上直接复盘每次加仓、减仓、止盈、止损与退出；
- 不再只依赖单笔交易止损，可按机器人或全部机器人合计收益执行风控。

## 界面预览

![策略配置](assets/bot-config.png){ loading=lazy }

![回测结果](assets/backtest.png){ loading=lazy }

## 文档地图

<div class="grid cards" markdown>

-   [**:material-rocket-launch: 快速开始**](quickstart.md)  
    本地开发与 Linux 服务器部署（Docker / 裸机）

-   [**:material-chart-line: 功能总览**](features.md)  
    K 线事件、策略配置、持仓监控、回测结果

-   [**:material-cog: DCA 机器人**](dca.md)  
    分层补仓、趋势加仓、浮盈回补、时间止损

-   [**:material-grid: 网格机器人**](grid.md)  
    手动 / 多因子 / 对冲模式、智能仓位与节奏控制

-   [**:material-filter: 多因子与最优筛选**](scanner.md)  
    评分因子、动态白名单、资金均摊

-   [**:material-source-branch: 回测**](backtest.md)  
    同源策略、历史选币因果性、成本与成交口径

</div>

## 免责声明

FreqHedge 是交易管理工具，**不承诺收益，也不构成投资建议**。接入真实账户前请先使用 `dry_run`，并自行验证策略、手续费、滑点和交易所配置。加密货币交易具有高风险，使用者应自行承担 API Key、资金、策略和交易风险。

## 许可

FreqHedge 以 **GNU GPL v3.0** 发布，详见 [许可证](license.md)、[版权与来源](NOTICE.md) 与 [商标声明](TRADEMARK.md)。

<div align="center" markdown>

[在 GitHub 上查看](https://github.com/typhonun/FreqHedge){ .md-button .md-button--primary }
[立即开始](quickstart.md){ .md-button }

</div>
