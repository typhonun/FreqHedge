<div align="center">

# FreqHedge

用一个 Web 界面管理多个交易机器人：配置动态网格（手动单币 / 多因子多币 / 多空对冲）或 DCA 策略、运行回测并下载报告、监控持仓、追踪交易事件，并执行统一风控与机器人间联合止盈。

[快速了解](#freqhedge-是什么) · [功能预览](#-功能预览) · [核心能力](#核心能力) · [开始使用](#快速开始) · [数据库设计](./DATABASE_DESIGN.md) · [核心业务流程](./CORE_WORKFLOWS.md)

</div>

---

### FreqHedge 是什么

Freqtrade 负责执行交易策略，FreqHedge 负责把多个 Freqtrade 实例组织起来，让策略从“写好并运行”变成一个更容易使用的完整工作流：

```text
配置策略 → 准备数据 → 回测验证 → 启动机器人 → 实时监控 → 复盘与调整
```

它适合希望使用 Web 界面管理量化交易的个人用户和小型团队，尤其适合同时运行多策略、多交易对或多方向机器人的场景。通过多币种、多方向的独立机器人组合，可以把资金和策略暴露分散到不同市场，再配合全局风控管理组合级风险。


### FreqHedge 可以帮你解决什么


- 不再为每个机器人手动维护配置文件、端口和启动命令；

- 不再在多个终端和日志文件之间切换查看持仓；

- 不再只看最终收益，可以在 K 线上复盘每次加仓、减仓和退出；

- 不再让回测参数与运行参数分离，保存的配置可以直接用于回测和启动；

- 不再从终端翻找回测输出，可以在结果页直接下载包含汇总指标与逐笔订单明细的详细报告；

- 不再只依赖单笔交易止损，可以按机器人整体收益执行止盈、止损和追踪止损。
- 不再只能单独管理每个机器人，可以按全部机器人合计收益执行联合止盈、止损和追踪止损。


> FreqHedge 是交易管理工具，不承诺收益，也不构成投资建议。接入真实账户前，请先使用 `dry_run`，并自行验证策略、手续费、滑点和交易所配置。

## 功能预览


[//]: # (### 📹 视频演示)


[//]: # ([![Demo Video]&#40;https://img.shields.io/badge/▶_观看演示视频-3分钟-red?style=for-the-badge&#41;]&#40;https://www.bilibili.com/video/xxxxx&#41;)


[//]: # (> 演示流程：登录 → 选择策略 → 查看实时 K 线 → 复盘交易事件 → 调整参数 → 发起回测。)


[//]: # (### 📸 界面截图)


#### 实时 K 线与交易事件


[//]: # (![Chart]&#40;./screenshots/chart.png&#41;)


K 线上集中展示信号开仓、DCA 补仓、网格加仓/减仓、止盈、止损和全局平仓等事件。不同机器人使用各自对应的事件类型，你可以直接看到策略为什么在某个时间点调整仓位，而不必从长日志中人工还原交易过程。


#### 策略配置面板


[//]: # (![Strategy Config]&#40;./screenshots/strategy-config.png&#41;)


根据机器人类型，通过表单配置 DCA 参数或网格区间、选币模式、启动方式、止损、指标、ROI 规则和 K 线周期。网格支持手动、多因子和对冲三种模式，各自的扫描范围、并发、动态白名单和止盈风控参数均可在同一面板内调整。保存后由 FreqHedge 自动生成对应实例的 Freqtrade 配置，无需手动编辑复杂 JSON。


#### 实时持仓监控


[//]: # (![Dashboard]&#40;./screenshots/dashboard.png&#41;)


在一个仪表盘中查看多个 bot 的持仓、方向、盈亏、杠杆、保证金和“目标止盈%”，并按 bot、方向或交易对筛选。目标止盈对 DCA 机器人显示当前 ROI 档位，对网格机器人显示预计下次减仓价对应的收益率。


#### 回测结果


[//]: # (![Backtest]&#40;./screenshots/backtest.png&#41;)


使用当前策略配置发起回测，查看初始/结束资金、收益、年化、回撤、胜率、夏普、盈亏比和退出原因，再决定是否启动模拟盘或真实交易实例。支持一键下载 TXT 详细报告；网格对冲组还可以执行多空回测，并在启用联合止盈换币时模拟联合止盈触发。

## 核心能力

### 多实例管理

每个 bot 都是独立的运行单元，可以单独配置、启动、停止、重启和查看状态。一个 bot 可以按需启用 Long、Short，两个方向使用独立的 Freqtrade 进程：

```text
Bot #N
├── Long  → 独立端口 → 独立配置 → 独立数据库与日志
└── Short → 独立端口 → 独立配置 → 独立数据库与日志
```

- 实例之间互不覆盖，适合运行多个策略和参数组合；
- 配置、日志、交易记录按 bot 隔离；
- 启动后自动检查 Freqtrade RPC 是否可用；
- 支持后台启动、状态查询、方向重启和健康监控；
- 可按交易所账户、交易对、资金和杠杆创建不同 bot；
- 策略类型（DCA / 网格）作为统一标识贯穿前后端：前端表单、后端存储、Freqtrade 配置生成和持仓回显保持一致。

独立机器人组合可以覆盖多个币种、多个策略和多个方向：某一币种出现单边行情时，其他币种或方向仍可能保持独立运行，从组合层面降低对单一市场的依赖。全局止盈、止损、追踪止盈和多空持仓差风控会对机器人组合进行统一约束，避免单个机器人风险无限扩大。

> **交易所持仓模式**：期货 bot 同时启用 Long 和 Short 时，配置会启用 Hedge Mode，并要求交易所账户已经处于双向持仓模式。

### 参数可配置化

策略参数通过 Web 表单统一管理，并保存为可复用的 bot 配置：

| 配置范围 | 可配置内容                                  |
| --- |----------------------------------------|
| 交易基础 | 交易对、资金、单笔金额、杠杆、最大持仓、K 线周期、交易模式（现货/合约）  |
| DCA 机器人 | 入场指标、分层补仓、每层加仓金额、金额/百分比模式、冷却时间         |
| 退出规则 | ROI 阶梯、止损、DCA 止盈、TP/KDJ 减仓金额、时间止损      |
| 行情保护 | 高周期趋势过滤、Pump 保护、单交易对仓位上限               |
| 网格机器人 | 价格上下限、网格数量、最大持仓网格、等差/等比间距、每格加仓/减仓金额、启动模式、动态网格边界、上下追踪 |
| 多因子模式 | 成交量/市值 TopN、目标方向数量、区间策略（7/30/90 天）、并发数与资金均摊、动态白名单及刷新间隔、单币止盈 |
| 网格对冲 | 对冲扫描范围、同组多空双向、资金对半分、联合止盈换币、组级联合风控 |
| 加仓节奏 | 动态加仓步长、加仓金额衰减（倒金字塔）、加仓冷却、网格趋势过滤 |
| 保证金占用 | 单交易对占用率、全部持仓占用率（默认按单币占用率 × 最大持仓数自动推导） |
| 选币模式 | 手动指定交易对，或多因子扫描自动选币（网格 / DCA 均支持）       |
| 实例风控 | bot 级止盈、止损、追踪止损和触发后自动停止                |
| 组合风控 | 机器人止盈、止损、追踪止损、联合止盈和多空持仓差限制             |

配置流程：

```text
Web 表单 → 保存参数 → 生成 bot/方向配置 → 回测 → 启动实例
```

### DCA 机器人

DCA 机器人适合希望按价格回撤分层补仓、等待反弹退出的交易场景：

- **分层补仓**：按价格偏移触发下一层补仓，支持自动或手动层级；
- **分层金额**：每个加仓层可独立配置金额或账户百分比，不同层可以使用不同投入规模；
- **灵活减仓**：止盈、KDJ 减仓或风控触发时，可以按固定金额、比例或目标仓位部分减仓，也可以直接全平；
- **仓位控制**：支持固定金额或账户百分比，配置基础金额、倍率、最大次数和冷却时间；
- **入场过滤**：可使用 RSI、KDJ、MACD、EMA 和布林带组合条件；
- **多级止盈**：支持 ROI 阶梯、浮亏反弹止盈、分段减仓和时间止损；
- **高周期保护**：支持 4h、12h、1d 趋势过滤，减少逆势开仓和补仓；
- **多因子选币**：可切换为扫描模式，由多因子选币器自动挑选交易对，并在持仓轮换时动态替换白名单。

DCA 使用限价单逻辑，模拟盘和回测按 maker 费率估算，实盘以交易所成交回报为准。Long 和 Short 方向共用一份策略配置，通过独立的 Freqtrade 进程分别执行。

### 网格机器人

网格机器人支持手动单币、多因子多币和多空对冲三种模式：手动模式在设定的绝对价格区间内自动低买高卖，适合有明确震荡区间判断的场景；多因子模式由选币器动态挑选交易对、自动计算网格区间，并按最大并发数均摊资金；对冲模式则创建多空双向，对同一交易对进行双向对冲。

- **价格区间**：手动模式设置网格下限价和上限价；多因子模式由扫描结果动态生成区间，并提供激进（7 天）/ 稳健（30 天）/ 保守（90 天）三种区间策略，按各币种历史极值独立计算；
- **网格间距**：支持等差和等比两种间距算法，网格数量可配置，K 线周期可选（1m / 3m / 5m / 15m / 30m）；
- **动态网格**：以当前持仓和已成交网格为锚点动态推进，不依赖固定一次性挂满所有订单；价格向区间边缘运行时继续生成相邻网格，成交后更新网格状态；
- **网格交易**：多头价格下跌触发加仓、上涨到相邻网格减仓；空头逻辑相反；
- **启动方式**：支持网格触发、触发价启动和立即启动；
- **仓位限制**：支持最大同时持有网格数，并按资金和网格数量计算每格规模；多因子模式下按并发数均摊资金；
- **区间止损与追踪**：可配置价格跌破下沿 / 突破上沿时清空仓位，也可开启向上、向下追踪，让区间随价格逐格平移；
- **节奏控制**：动态加仓步长（连续加仓时加宽间距）、加仓金额衰减（倒金字塔，越深加仓越小）、加仓冷却（避免击穿后立刻重复加仓）与趋势过滤（防止单边行情连续接刀）；
- **保证金占用**：可限制单交易对保证金占用率，多因子模式还可限制全部持仓占用率（默认自动 = 单交易对占用率 × 最大持仓数）；
- **网格预览**：配置页面展示网格线、格距、单格预期利润和预计投入，并在利润无法覆盖手续费时给出警告。

#### 多因子模式参数

多因子模式在配置面板中统一管理扫描与运行参数：

- **筛选范围**：24h 成交量 TopN、市值 TopN（设为 0 可关闭市值过滤）、返回数量与目标方向数量；
- **并发与资金**：最大持仓数即并发币数，机器人资金按并发数均摊，单币止损止盈互不影响；
- **动态白名单**：支持平仓触发换币或定时刷新（刷新间隔按小时配置，0 表示仅平仓触发）；扫描期间会锁定开仓，避免重复下单，平仓后自动更新白名单；
- **单币止盈**：按收益率或金额设置单个交易对本轮累计净利阈值，达到后市价全平该币种；开启动态白名单时会自动扫描替换新币；
- **回测口径**：回测时会先准备全市场筛选数据，再按历史时间点选出实际可交易对，避免使用当前排名回放历史。

#### 网格对冲模式

对冲模式是在网格基础上组合出的“同组多空双向”运行方式：

- 保存配置时自动创建「名称-多」「名称-空」两个独立机器人，二者属于同一对冲组、交易同一交易对，资金对半分，方向固定为多空双向；
- 对冲扫描寻找「高波动 + 低方向性」币种：ATR 越高、ADX 越低、EMA 均线越纠缠、Hurst 越低（更偏均值回归），对冲评分越高；
- 两侧共用同一份对冲评分榜进行动态白名单轮换，换币时同步切换，避免一侧换币导致敞口错配；
- **联合止盈换币**：开启后，组合风控「联合止盈」达标并统一平仓时，会重新扫描并同步切换对冲币种；关闭则仅平仓，不自动换币；
- 对冲模式下隐藏普通单币止盈、全部持仓占用率等单侧风控项，改用组级联合风控；多空双向必须在同一对冲组内同时存在才会生效。

网格使用市价单逻辑，模拟盘和回测按 taker 费率估算，实盘以交易所成交回报为准。

网格机器人的典型流程：

```text
选择模式（手动 / 多因子 / 对冲）→ 设置区间或扫描参数 → 预览网格 → 回测 → 启动机器人
```

### 回测与数据准备

回测和历史数据下载由 FreqHedge 统一管理：

- 检查本地 K 线是否覆盖交易对、周期和时间范围，缺少数据时触发下载；
- **下载预检**：过滤交易所不存在、已下架、非 USDT 线性永续等不支持的交易对，并在界面提示过滤原因；
- **多因子回测**：先准备全市场 4h 筛选数据（历史选币快照），再下载历史入选交易对的回测周期；严格历史回测要求关闭市值 TopN，避免用当前市值代替历史排名；
- **进度与日志**：按数据文件统计下载进度，支持查看实时日志、取消任务；
- **报告下载**：回测结果页可一键下载 TXT 详细报告，包含汇总指标、资金/策略统计、交易对与退出原因、逐笔交易与订单成交明细（含开平仓价、手续费、资金费、止盈止损等）；
- **对冲双向回测**：对冲组可同时回测多空双向；启用「联合止盈换币」时，会按历史扫描排名仿真换币并回放联合止盈触发，未启用时则回测固定单币多空持仓；
- 后台执行 Freqtrade，不阻塞 Web 请求，并对配置错误、数据缺失、进程异常和无回测报告给出明确提示；
- 使用与机器人相同的配置，减少回测与实际运行之间的偏差。

### 实时监控与交易复盘

- 汇总多个 bot 的账户、持仓、已平仓收益和浮动收益；
- 查看资金曲线、收益曲线、保证金和风险暴露；
- 按 bot、方向和交易对筛选持仓；
- 持仓表展示当前收益率和目标止盈率（DCA 按 ROI 档位、网格按下次减仓价估算）；
- 支持手动开仓、平仓以及机器人启停；
- 将交易事件保存并映射到 K 线，方便定位每次策略动作；
- 点击持仓可跳转到对应 K 线图，按策略类型展示网格或 DCA 的交易事件。

### 统一风控

风控以 bot 为单位计算“轮次收益”，同时考虑已实现收益和浮动收益：

- 按金额或收益率触发止盈、止损；
- 支持盈利回撤和亏损方向的追踪止损；
- 触发后执行全量平仓，并等待持仓确认清空；
- 可按配置自动停止 bot；
- 避免同一个风控条件重复触发。

在 bot 级风控之外，FreqHedge 还支持**机器人间联合止盈**：把多个独立 bot 的已实现收益和浮动收益汇总为组合收益，达到金额目标后统一平仓。网格对冲组可在此基础上开启「联合止盈换币」，在统一平仓后重新扫描并同步切换多空双向的交易对。

### 安全与密钥

- **鉴权**：除 `/auth/*` 与 `/` 健康检查外，所有接口必须携带有效 JWT；策略回调（动态白名单扫描、方向状态、事件上报、区间预取）额外允许携带 `X-Service-Token` 请求头。
- **交易所凭据落库加密**：`apiSecret`、`passphrase` 写入前经 Fernet 加密（`enc:v1:<密文>`，密钥来自 `FREQHEDGE_ENCRYPTION_KEY`），接口返回经脱敏处理，明文不会离开后端。
- **配置走环境变量**：所有机密集中在环境变量 / `backend/.env`（模板见 `.env.example`），不写入源码。`FREQHEDGE_SECRET_KEY` 为必填项；`FREQHEDGE_SERVICE_TOKEN`、`FREQHEDGE_RPC_JWT_SECRET`、`FREQHEDGE_RPC_WS_TOKEN` 未设置时本地开发会随机生成，生产环境应固定，否则重启后实例配置失效。
- **登录保护**：按 IP + 邮箱对失败登录限速。
- **部署加固**：反代 + HTTPS、仅绑内网/VPN、端口段避让、先 dry_run 验证等见 [`docker/DEPLOY.md`](./docker/DEPLOY.md)。

## 工作方式

```text
┌────────────────────┐
│  Vue Web 控制台     │  配置 / 仪表盘 / K线 / 回测
└─────────┬──────────┘
          │ REST API
┌─────────▼──────────┐
│  FastAPI 管理服务   │  bot / 配置 / 回测 / 风控 / 监控
└────┬──────────┬────┘
     │          │
┌────▼─────┐ ┌──▼──────────────────┐
│ 本地数据  │  │ Freqtrade 实例池    │
│ 用户/事件 │  │ 每个 bot × 方向独立  │
└──────────┘ └────────────────────┘
```

FreqHedge 使用 Vue 3、FastAPI、SQLite、SQLAlchemy、APScheduler 和 Freqtrade 构建。它不替换 Freqtrade 的交易执行能力，而是提供配置、编排、观测和风控层。策略类型通过统一注册表（`backend/app/core/strategy_registry.py`）定义，新增机器人类型只需注册元信息，无需改动配置生成和持仓回显的主流程。

## 快速开始

FreqHedge 既可在本机开发运行，也可部署到 Linux 服务器。**服务器部署推荐 Docker**；已有 Python 环境管理体系时，Linux 裸机方式可作备选。

| 方式 | 适用场景 | 入口 |
| --- | --- | --- |
| **Docker（推荐）** | 服务器长期运行 | `docker compose up -d --build` |
| Windows 本机开发 | 开发与调试 | `install.ps1` + `pnpm dev` |
| Linux 裸机 | 已有 venv 体系 / 需在宿主机直接调试 | `install.sh` |

### Docker 部署（推荐）

前置：Linux 主机已装 Docker Engine + Compose v2。

```bash
git clone --depth 1 https://github.com/typhonun/FreqHedge.git
cd FreqHedge

cp .env.example backend/.env
# 编辑 backend/.env：至少填写 FREQHEDGE_SECRET_KEY（openssl rand -hex 32）
# 生产环境请固定 FREQHEDGE_SERVICE_TOKEN / FREQHEDGE_RPC_JWT_SECRET / FREQHEDGE_RPC_WS_TOKEN（均 ≥32 字符）

docker compose up -d --build
```

浏览器访问 `http://<服务器IP>:8080`（可在 `.env` 中用 `WEB_PORT` 覆盖）。

- 构建阶段（与 `install.ps1` 同隔离）：浅克隆钉死版上游 Freqtrade（见 `freqtrade_version.txt`）→ 应用 `patches/freqtrade-core.patch` → 先装 `backend/requirements.txt -c backend/constraints.txt` 再装 editable Freqtrade。
- 运行数据在命名卷中（`backend-data`、`freqtrade-user-data`），镜像重建/容器重建不丢已保存配置与历史。
- 代码更新**不会自动同步**：`git pull` 后需重新 `docker compose up -d --build`（前端一并重建）。
- 仅 web 端口对外暴露；后端 9000 与各 bot 的 RPC 端口段 8100–8900 仅在 Compose 网络内可达。
- 完整说明（反代 + HTTPS、仅绑内网/VPN、端口段避让、先 dry_run）：[`docker/DEPLOY.md`](./docker/DEPLOY.md)。

### Windows 本机开发

请先安装以下软件：
- [Python 3.12.x](https://www.python.org/downloads/)（支持 3.11 - 3.12。安装时请勾选 `Add Python to PATH`）
- [Node.js 20 LTS](https://nodejs.org/)（支持 18+）与 [pnpm 10](https://pnpm.io/installation)
- [Git](https://git-scm.com/)

### 安装项目依赖

FreqHedge 运行在本地打过 patch 的 Freqtrade 之上（双向持仓限制、回测日志/进度、配置编码修复等）。上游源码**不**随本仓库分发——需单独克隆、checkout 钉死版本、应用 `patches/` 后再 editable 安装：

```powershell
git clone --depth 1 https://github.com/typhonun/FreqHedge
cd FreqHedge

# 一键安装：浅克隆上游 freqtrade → 打 patches → 建 venv 并装依赖 → 生成 backend/.env
powershell -ExecutionPolicy Bypass -File .\install.ps1

# 然后在生成的 backend/.env 里至少填写这两项（脚本已打印提示）：
#   FREQHEDGE_SECRET_KEY=<随机字符串，至少 32 字符>
#   FREQHEDGE_FREQTRADE_DIR=<指向 .\freqtrade-src 的绝对路径>
notepad backend\.env
```

> **说明**
> - 如果不想用一键脚本，手动等价步骤：`git clone --depth 1 --branch 2026.5.1 https://github.com/freqtrade/freqtrade.git freqtrade-src` → 在 checkout 内 `git apply patches\freqtrade-core.patch` → `py -3.12 -m venv venv` 并激活 → `pip install -r backend\requirements.txt -c backend\constraints.txt && pip install -e .\freqtrade-src` → 复制 `.env.example` 为 `backend/.env` 并填上面两项 → `cd frontend; pnpm install`。

### 启动服务

后端和前端分别使用两个终端窗口。

#### 启动后端

```powershell
# 在仓库根目录执行
venv\Scripts\activate
cd backend
python -m uvicorn app.main:app --reload --port 9000
```

#### 启动前端

```powershell
# 在仓库根目录新开 PowerShell 窗口中执行
cd frontend
pnpm dev
```

打开浏览器访问 http://localhost:5173，即可进入 FreqHedge 控制台。创建 bot 后选择 DCA 或网格策略，配置交易对、方向、资金和策略参数；网格策略可选择手动、多因子或对冲模式。

### Linux 裸机部署（备选）

无需 Docker，流程与 `install.ps1` 等价：

```bash
git clone --depth 1 https://github.com/typhonun/FreqHedge.git
cd FreqHedge
bash install.sh        # 浅克隆钉死版 Freqtrade → 打 patch → venv + 依赖 → 生成 backend/.env
# 编辑 backend/.env：填写 FREQHEDGE_SECRET_KEY，并确认 FREQHEDGE_FREQTRADE_DIR 为绝对路径（指向 freqtrade-src）
cd backend && ../venv/bin/python -m uvicorn app.main:app --host 0.0.0.0 --port 9000
cd ../frontend && pnpm build   # dist/ 交给宿主机 nginx 托管，并按后端路由前缀反代（配置参考 docker/nginx.conf）
```

无特殊需求时请优先使用 Docker。

### 测试与 CI

测试套件锁定共享数学口径与关键不变量，每次 push/PR 由 [`.github/workflows/ci.yml`](./.github/workflows/ci.yml) 自动运行两个 job：

```bash
# 后端 + 策略金标准测试（共享用例在 tests/golden/grid_math_cases.json）
python -m pip install -r backend/requirements-dev.txt
python -m pytest tests/ -q

# 前端：lint（零错误门禁）、vitest 金标准对齐、生产构建
cd frontend
pnpm lint
pnpm test
pnpm build
```

- `tests/test_grid_golden_backend.py` 与 `tests/test_grid_golden_strategy.py` 用同一份金标准 JSON 校验后端 `position_grid` 与策略 `pure_*` 函数；`frontend/src/config/__tests__/gridMath.spec.js` 校验前端 `gridMath.js`，三端实现保持同步。
- `tests/test_hedge_backtest_smoke.py` 校验 `HedgeGridBacktest` 的浅拷贝双腿信号帧与整帧深拷贝结果一致。
- CI 后端 job 按 `backend/requirements.txt -c backend/constraints.txt` 安装并运行 `pip check` 与 pytest；前端 job 用 `pnpm install --frozen-lockfile` 安装后跑 lint、test、build。后端依赖由 `backend/requirements.txt`（直接依赖）+ `backend/constraints.txt`（传递依赖精确版本）锁定，测试专用依赖在 `backend/requirements-dev.txt`。

## 项目结构

```text
FreqHedge/
├── backend/
│   ├── app/api/                 # bot、回测、图表、持仓、风控、联合止盈、扫描、日志、交易所、认证接口
│   ├── app/services/            # bot/配置/进程/风控/RPC 服务；backtest_* 与 position_* 已拆分
│   │   ├── backtest_job.py      # 回测任务生命周期与进度
│   │   ├── backtest_data.py     # 本地数据检查与下载工具
│   │   ├── backtest_config.py   # 配置解读、预检与对冲回测计划
│   │   ├── backtest_scanner.py  # 历史选币快照
│   │   ├── backtest_report.py   # 报告解析与生成
│   │   ├── position_account.py  # 账户聚合、资金/收益指标
│   │   ├── position_profit.py   # 已平仓/归档收益汇总
│   │   ├── position_grid.py     # 网格目标止盈与共享网格纯函数
│   │   ├── bot_validation.py    # payload 校验与归一化
│   │   └── bot_hedge.py         # 对冲组辅助逻辑
│   ├── app/core/                # 策略注册表、默认值、配置管理、加密、策略同步
│   ├── app/models/              # 用户、交易事件、收益/资金快照、归档 bot/trade/profit
│   ├── app/scheduler/           # APScheduler 收益/资金历史任务
│   ├── config/settings.py       # 环境变量驱动的路径与运行配置（无硬编码密钥）
│   ├── scripts/                 # 一次性脚本（如 migrate_encrypt_secrets.py）
│   ├── requirements.txt         # 后端直接依赖（范围约束）
│   ├── constraints.txt          # 传递依赖精确版本锁定
│   └── requirements-dev.txt     # 测试专用依赖（pytest）
├── frontend/
│   ├── src/
│   │   ├── features/            # dashboard、策略配置、多因子/对冲选币等功能模块
│   │   ├── views/               # 仪表盘、持仓、图表、bot 和设置页面
│   │   ├── config/              # 前端策略注册表、默认配置、gridMath.js、vitest 金标准用例
│   │   ├── api/                 # 后端接口封装（生产环境走相对路径）
│   │   └── stores/              # Pinia 状态管理
│   ├── vitest.config.js
│   └── pnpm-workspace.yaml      # pnpm 构建脚本批准清单
├── strategies/                  # DCA/网格策略基类、方向策略、事件记录器（唯一事实来源）
│   ├── DcaTpBotBase.py          # DCA 机器人基础策略（含 pure_* 纯函数）
│   ├── GridBotBase.py           # 网格机器人基础策略（含 pure_* 纯函数）
│   ├── HedgeGridBacktest.py     # 对冲双腿回测策略
│   ├── core/config_manager.py   # 策略侧共享数据库/KV 访问
│   └── config_template.json     # Freqtrade 配置模板
├── patches/                     # 对上游 freqtrade 的本地修改（说明见 patches/README.md）
├── tests/                       # pytest 测试与共享金标准用例（tests/golden/grid_math_cases.json）
├── pytest.ini                   # pytest 配置（pythonpath=backend）
├── docker/
│   ├── Dockerfile               # 多阶段镜像构建（前端 + 后端 + 打补丁的 Freqtrade）
│   ├── nginx.conf               # 静态托管 + 按路由前缀正则反代
│   └── DEPLOY.md                # 服务器部署文档（Docker 与裸机）
├── docker-compose.yml           # Docker 一键部署（含命名数据卷）
├── install.ps1                  # Windows 本机安装脚本
├── install.sh                   # Linux 裸机安装脚本（install.ps1 等价移植）
├── freqtrade_version.txt        # 钉死的上游 freqtrade 版本
├── freqtrade/                   # 仅保留上游依赖清单参考（见快速开始）
├── freqtrade-src/               # 钉死版上游 checkout（安装脚本生成，不入库）
│   └── user_data/bots/{bot_id}/ # 实例配置、日志与交易数据库（运行时生成）
├── DATABASE_DESIGN.md           # 存储布局、表结构、JSON 列与文件存储
├── CORE_WORKFLOWS.md            # 关键业务链路与文件/函数定位
└── .github/workflows/ci.yml     # CI：后端（pip check + pytest）与前端（lint + test + build）
```

## 免责声明

FreqHedge 仅用于软件工程实践、量化研究和学习交流，不保证任何收益，也不构成投资建议。加密货币交易具有高风险，使用者应自行承担 API Key、资金、策略和交易风险。

如果 FreqHedge 对你有帮助，欢迎点一个 Star。
