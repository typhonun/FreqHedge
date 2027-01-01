# NOTICE — 版权与来源清单（Copyright & Provenance Inventory）

本文件是 FreqHedge 项目的版权与许可证事实记录，用于回应「本项目使用了什么、版权来自哪里」。
**它不是法律意见**；如涉及商业分发或许可变更，请咨询律师。

> 项目主许可证：GNU General Public License v3.0，全文见根目录 `LICENSE`。
> 所有项目自有代码（除本文件明确列出的第三方外）以 GPLv3 授权。
> 任何人都可以按 GPLv3 使用、修改、再分发本项目；再分发时须保留版权声明与 GPLv3 许可。

## 1. 项目自有部分（本项目作者原创）

以下目录/文件为本项目原创代码，版权归 FreqHedge 项目贡献者所有（见 `CONTRIBUTORS.md`）：

| 路径 | 说明 | 许可证 |
| --- | --- | --- |
| `backend/` | FastAPI 后端（应用、API、服务、调度、数据模型） | GPL-3.0 |
| `frontend/` | Vue 3 前端 | GPL-3.0 |
| `strategies/` | 交易策略源码（`DcaTpBotBase.py`、`GridBotBase.py`、`GridScanner.py`、`HistoricalScanner.py`、`HedgeGridBacktest.py`、方向策略、`event_logger.py`） | GPL-3.0 |
| `tests/` | 三端金标准对齐与回测冒烟测试 | GPL-3.0 |
| `docker/`、`docker-compose.yml`、`install.sh`、`install.ps1` | 部署与安装脚本 | GPL-3.0 |
| `license-server/` | 订阅授权服务（独立部署的辅助服务） | GPL-3.0 |
| `patches/freqtrade-core.patch` | 本项目对上游 freqtrade 的本地修改（修改内容版权归本项目；被修改的上游代码仍归上游） | GPL-3.0 |
| `README*.md`、`DATABASE_DESIGN.md`、`CORE_WORKFLOWS.md` 等文档 | 项目文档 | GPL-3.0 |

### 需要作者自行确认的来源项（提交前或商业分发前必须处理）

以下内容由本项目作者编写，但其实现可能参考或改编自第三方（例如网络上的策略代码、示例、博客）。
**请在商业分发（收费）前逐项确认它们为原创或已获得/保留了兼容的许可**：

- `strategies/` 下各策略文件的算法实现与参数公式（如 DCA 分层补仓、网格间距、评分函数）
- `backend/app/services/` 下与 freqtrade 交互、扫描、回测逻辑中借鉴第三方思路的片段
- 前端图表/复盘组件的实现
- `screenshots/` 中的截图素材（须确认为本项目自截或无版权冲突）

确认方式建议：Git 历史作者信息 + 与来源逐一核对；有疑问的片段在文件头加来源与许可注释。

## 2. 上游 freqtrade（第三方）

- 项目：freqtrade — <https://github.com/freqtrade/freqtrade>
- 许可证：**GNU GPL v3.0**（上游仓库自带 `LICENSE` 文件）
- 使用方式：**不在本仓库内 vendored**。安装脚本（`install.sh` / `install.ps1` / `docker/Dockerfile`）浅克隆钉死版本
  （见 `freqtrade_version.txt`，当前基线 `2026.5.1`）到 `freqtrade-src/`，再应用 `patches/freqtrade-core.patch`，然后 editable 安装。
  本仓库中的 `freqtrade/` 目录**不入库**（见 `.gitignore`），仅存放运行时生成数据。
- GPLv3 兼容性：本项目同为 GPLv3，与上游兼容；对 freqtrade 的修改通过 `patches/` 公开发布，符合 GPLv3 要求。

**分发注意事项**：Docker 镜像内包含打过补丁的 freqtrade。按 GPLv3，向他人分发该镜像时须同时提供
上游源码及本项目的修改（`patches/`）与许可证文本；本仓库 + 上游仓库地址已满足源码可得性，请在发布镜像时保留说明。

## 3. 主要第三方依赖（运行时，非本项目版权）

依赖自身的许可证以其上游仓库为准，本项目不拥有其版权。主要依赖列表：

**后端（`backend/requirements.txt`）**：FastAPI、Uvicorn、SQLAlchemy、passlib、python-jose、cryptography、fastapi-mail、
Pydantic、Requests、ccxt、pandas、pyarrow、numpy、tenacity、APScheduler 等（多数为 MIT / BSD / Apache-2.0，以其各自许可证为准）。

**前端（`frontend/package.json`）**：Vue 3、Pinia、Vue Router、Element Plus、axios、ECharts、vue-echarts、
lightweight-charts、lodash.merge 等（多数为 MIT 或 Apache-2.0，以其各自许可证为准）。

**授权服务（`license-server/requirements.txt`）**：FastAPI、Uvicorn、Pydantic、cryptography、Requests。

完整传递依赖版本固定见 `backend/constraints.txt`；升级依赖时请各自核对许可证。

## 4. 素材与商标

- 项目名称「FreqHedge」、Logo 与界面品牌元素不在 GPLv3 授权范围内（见 `TRADEMARK.md`）。
- 文档中的截图为本项目自身界面截图。
- 未使用第三方图标库以外的受版权限制的图片素材。

## 5. 如何更新本清单

- 新增第三方代码/资源/素材时，在对应小节补充来源与许可证。
- 升级 freqtrade 基线时，更新 `freqtrade_version.txt` 并在第 2 节记录新版本。
- 定价分发（收费）前，完成第 1 节「需要作者自行确认的来源项」。
