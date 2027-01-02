# 工程质量与测试

- **统一策略注册表**：策略类型在 `backend/app/core/strategy_registry.py` 中定义元信息，新增机器人类型无需改动配置生成和持仓回显主流程；
- **三端金标准对齐**：网格与 ROI 的核心数学抽成纯函数（网格层级/步长、加仓步长系数、加仓金额衰减、ROI 目标、未实现盈亏等），由后端 `position_grid`、策略 `pure_*` 函数和前端 `gridMath.js` 共用同一组 `tests/golden/grid_math_cases.json` 用例校验，避免回测、实盘和界面计算口径漂移；
- **CI 门禁**：GitHub Actions 执行后端 pytest（含金标准对齐与对冲回测冒烟测试）、前端 lint、前端单元测试和生产构建；依赖使用 `requirements.txt` + `constraints.txt` 锁定并通过 `pip check` 校验；
- **上游可维护性**：对 Freqtrade 的本地修改集中在 `patches/freqtrade-core.patch`，钉死上游版本并通过 `freqtrade_version.txt` 管理，安装脚本可重复执行；
- **配置与密钥分离**：路径、默认值和环境相关配置集中在 `backend/config/settings.py`，机密项全部走环境变量。

## 项目结构

```text
FreqHedge/
├── backend/
│   ├── app/api/                 # bot、回测、图表、持仓、风控、日志、交易所、鉴权接口
│   ├── app/services/            # 实例、进程、配置、回测、RPC、风控、扫描、鉴权服务
│   ├── app/core/                # 策略注册表、默认值、配置管理、密钥加解密
│   ├── app/models/              # 用户、交易事件、收益和资金快照
│   └── config/settings.py       # 项目路径、环境变量与运行配置
├── frontend/src/
│   ├── features/                # dashboard、策略配置、多因子/对冲选币等功能模块
│   ├── views/                   # 仪表盘、持仓、图表、bot 和设置页面
│   ├── config/                  # 前端策略注册表、默认配置与网格纯函数
│   ├── api/                     # 后端接口封装与 token 注入
│   └── stores/                  # Pinia 状态管理
├── strategies/                  # DCA/网格策略基类、方向策略、事件记录器（唯一事实来源）
├── patches/                     # 对上游 freqtrade 的本地修改（说明见 patches/README.md）
├── tests/                       # 金标准三端对齐测试、对冲回测冒烟测试
├── docker/                      # Dockerfile、nginx.conf、DEPLOY.md
├── docker-compose.yml           # Docker 一键部署（含数据卷）
├── mkdocs.yml                   # 文档站配置（MkDocs Material）
├── docs/                        # 文档站源码（本目录）
├── install.ps1 / install.sh     # 安装脚本
└── freqtrade_version.txt        # 钉死的上游 freqtrade 版本
```
