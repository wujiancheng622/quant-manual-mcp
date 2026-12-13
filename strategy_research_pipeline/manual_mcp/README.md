# 量化研报流水线人工 MCP

本地六工具版。Windows 负责人工任务登记和工作区准备。研报成绩、历史台账与证据从 WSL2 只读获取，Codex CLI 在 WSL2 的隔离任务中执行。服务采用官方 MCP Python SDK 的 stdio 传输。 [官方 MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk)

## 接入

交付目录为 `D:/CodexTasks/quant-manual-mcp/strategy_research_pipeline/manual_mcp`，独立解释器为 `D:/CodexTasks/quant-manual-mcp/.venv-manual-mcp/Scripts/python.exe`。这次未改动 QMT 的虚拟环境。使用 [mcp_config.snippet.json](mcp_config.snippet.json) 作为 Antigravity 配置片段。六个工具的日常研报查询默认使用 WSL 成果库。

| 工具 | 参数与结果 |
| --- | --- |
| `lookup_candidate` | `query`、`limit=10`、可选 `status_filter`。按原文 SHA 合并版本，匹配多篇原文时返回 `ambiguous`。留空查询可查状态。`passed` 包含账本及送检清单指纹匹配、独审仍待核的 V1 PASS 候选。指纹不符时返回 `v1_receipt_unverified`，原队列值保存在 `recorded_v1` |
| `request_review` | `question` 必填。可用精确候选、已结束父任务、白名单 `target_paths` 或点名数据源的覆盖问题确定核查对象。`focus_paths` 只能是该候选的相对工件路径 |
| `request_sandbox_experiment` | `user_intent` 和完整 `study_brief` 必填。可选候选、已结束沙盒父任务和白名单 `reference_paths`，也可从零立项。支持按中文实验名找回新任务。每次新建独立目录，结果恒为 `sandbox` |
| `list_tasks` | 按 `query`、`task_type`、`status` 及 `limit=10` 找回任务。倒序列出摘要，`active` 包括 queued 和 running，对列表中的进程做探活校正 |
| `get_task` | 按原任务号查询状态、父子关系、参考路径、报告和错误。`execution_cleanup` 反映后台是否已退出。任务的 `succeeded` 表示取得了合规回执，策略结论仍以回执内容和结果层级为准 |
| `cancel_task` | 仅可取消独立任务库内的人工任务，可附 `reason`。排队任务不再领取，运行任务的 WSL 监督进程停止自己的隔离进程组。保留历史日志，已结束任务返回原状态 |

只读覆盖调研可用一句话发起，例如「核对 8002、Tushare、FtShare 的 ETF 510300.SH 日线，2026-11-23 至 2026-11-27」。给一个标的及两端日期时，Windows 受控入口查询固定日线接口，仅将覆盖回执投影给模型。缺少标的或起止日期时交代可用入口与未核实范围。FtShare 使用现有本机 DPAPI 加载入口，Tushare 使用现有只读探查脚本。**这条受控取数路径仅用于只读 review，沙盒实验只用已投影的本地缓存。**

## 安全边界与运行位置

- 正式 `strategies.sqlite3` 和 `queue.sqlite3` 以 SQLite URI `mode=ro` 加 `query_only` 打开。任务写入独立的 `D:/CodexTasks/quant-manual-mcp-data/runtime/manual_mcp_tasks.sqlite3`。升级会在自己的事务中保留 v1 任务记录。
- 目标和参考只允许固定研究白名单 `D:/src/new_policy_test`、`D:/src/etf`、`/home/wjc/src/quant-report-archive`、`D:/网页端研报目录`。阻断真实交易、QMT 终端、生产运行目录、凭据、邮件配置、软链接、目录联接、路径穿越。候选工件和父任务分别通过专用入口解析。
- 各任务在 `pilot_manual_runs/<task_id>/` 存放工作、报告、命令、独立日志、PID 和退出回执。仅在父任务已结案且确认写入停止后，才从其工件制作 `input/parent/` 只读副本。
- Windows 用本机 WMI 托管工作进程，脱离 stdio 客户端的进程树。关闭客户端后可续查同一编号。Runner 的正式队列和 `retest/reaudit/resume` 未接入此服务。
- WSL 隔离不挂载宿主盘，不继承凭据环境。投影只读，复核工作目录只读，实验只写本任务 `work/`。Codex 工具命令使用禁网权限配置，启动前会实际探测投影读写、账户文件不可见及代理不可访问。CLI 推理经仅允许官方 HTTPS 目标的中转，模型看不到盘面端口。 [Codex 权限配置](https://learn.chatgpt.com/docs/permissions)
- 取消和超时都向当前任务发停止信号。WSL 父进程只停止它自己启动的私有 PID 命名空间。Windows 与 WSL 共用任务截止时刻，过期派发不能再开始推理。若停止动作尚在收尾，`cancel_cleanup` 显示 `pending`，确认退出后变为 `confirmed`。
- 人工任务默认并行接收 5 个活动任务，可用 `MANUAL_MCP_MAX_ACTIVE_TASKS` 在 1 到 10 之间调整。达到上限时返回 `manual_capacity_reached`，已有任务可以继续查询和取消。

## 当前部署路径

| 路径 | 用途 |
| --- | --- |
| `D:/CodexTasks/quant-manual-mcp/strategy_research_pipeline/manual_mcp` | Windows 上的 MCP 源码，由 Commander 导入，也可通过 stdio 启动。 |
| `D:/CodexTasks/quant-manual-mcp/.venv-manual-mcp/Scripts/python.exe` | Windows MCP 专用解释器。 |
| `D:/src/new_policy_test` | 兼容旧客户端传入的项目标识，并可选作研究资料根。服务启动时会将旧标识映射到独立数据目录。Commander 旧查看器仍需要此处的任务目录联接。 |
| `/home/wjc/data/quant-report-research` | 历史只读快照。台账位于 `strategy_catalog/strategies.sqlite3`，队列和逐篇证据在 `strategy_research_pipeline/runtime/queue.sqlite3` 与同级 `jobs/`。 |
| `D:/CodexTasks/quant-manual-mcp-data/runtime/manual_mcp_tasks.sqlite3` 和 `D:/CodexTasks/quant-manual-mcp-data/pilot_manual_runs/` | MCP 自己的任务数据库及沙盒工作、日志和回执。 |
| `D:/src/etf`、`/home/wjc/src/quant-report-archive`、`D:/网页端研报目录` | 可按需读取的参考材料目录，与默认项目根一同受路径白名单和文件类型检查约束。 |
| `/home/wjc/src/github/tushare-official-client/tushare_probe.py` 和 `D:/CodexTasks/FtShare/Invoke-FtShare.ps1` | Tushare 和 FtShare 的只读取数入口。 |
| `/home/wjc/.local/bin/codex`、`/home/wjc/.local/share/codex-research-venv` 和 `/home/wjc/.codex/auth.json` | WSL 沙盒使用的 Codex CLI、Python 环境和本机授权文件。 |
| `/mnt/d/CodexTasks/web-codex-test-deps` | 仅在沙盒请求运行 pytest 时挂载的只读测试依赖。 |

WSL2 的正式流水线源码位于 `/home/wjc/src/quant-report-replay`。`lookup_candidate` 从 `/home/wjc/src/quant-report-archive/live/index.json` 读取按 SHA 合并的研报和独立版本。输入完整 SHA、标题、候选 ID 或批次编号即可查询。`other_runs` 列出同一研报的其他运行，批次分数放在 `recorded_v1`，正式 V1 仅在正式来源校验通过时列在 `v1`。使用 `catalog:红利` 等查询可显式访问 WSL2 的历史台账。定制项目根继续使用自己的本地目录。

历史快照仅供读取。安装时先核对每张表及逐篇证据，确保数据库已合并所有写入并停止更新。默认部署使用 SQLite 的 `mode=ro&immutable=1`，遇到非空预写日志或回滚日志时停止查询。快照不可用时会报错，不会静默改读另一套台账。此入口不负责同步 Windows 台账的后续改动，也不会改变正式流水线的写入位置。

归档查阅可把 `/home/wjc/src/quant-report-archive/index.csv` 或具体版本的设计和结果文件传给 `target_paths` 或 `reference_paths`。旧的 D 盘成果库路径会映射到同一 WSL 目录。按候选编号启动复核时，服务从历史快照中定位原文及证据并校验指纹。历史数据库、收件箱和任意 UNC 目录均不开放为参考路径。仅在 WSL 成果库登记的批次请使用对应的设计文档或成果页。

Tushare 点查由 Ubuntu 登录环境启动客户端项目的独立解释器，参数通过位置参数传入。安装与回执校验说明见 `/home/wjc/src/github/tushare-official-client/README.md`。

Windows 默认项目根为 `D:/CodexTasks/quant-manual-mcp-data`，人工任务库和每项任务的工作目录都在这里。服务、Commander 和独立 worker 共用此位置。自定义研究根和测试工作区继续各自使用所在项目的任务库。迁移时保留任务号与历史回执，待库中没有活动任务时切换。

## 本机验证命令

在 `D:/CodexTasks/quant-manual-mcp/strategy_research_pipeline` 运行以下命令。实际 WSL 用例会按现有订阅调用所指定的 Codex 模型，样本工作目录必须新建，运行时不使用正式队列。

```powershell
& '../.venv-manual-mcp/Scripts/python.exe' -B -X utf8 -m pytest -q -s -p no:cacheprovider manual_mcp/tests
& '../.venv-manual-mcp/Scripts/python.exe' -B -X utf8 -m pytest -q -s -p no:cacheprovider manual_mcp/tests/test_stdio.py
& '../.venv-manual-mcp/Scripts/python.exe' -B -X utf8 -m manual_mcp.tests.live_stdio --root 'D:/quant-manual-mcp-six-smoke-new' --extended
```

如需重建独立环境，从交付根运行以下命令。

```powershell
uv venv --python 3.13 .venv-manual-mcp
uv pip install --python '.venv-manual-mcp/Scripts/python.exe' -r 'strategy_research_pipeline/manual_mcp/requirements-dev.txt'
```

本机隔离 venv 全套复测为 **48 passed**，覆盖六工具 stdio 契约、账本与独审指纹、路径隔离、任务中止、并发上限、旧任务库迁移和按中文实验名跨进程查询。

真实 WSL 复核在 `D:/quant-manual-mcp-production-recheck-20261203` 执行。两条任务的提交端关闭后，都用原编号查到了成功回执。验证了两轮沙盒实验、父任务投影、无候选覆盖调研，以及模型已经运行 Python 子命令时的取消。QMT 8002、Tushare 与 FtShare 对 `510300.SH` 的五个指定交易日各返回 5 行。取消后 WSL 监督进程和隔离命名空间原 PID 均已退出。父任务的证据文件指纹与快照一致。独立超时用例中，受管进程退出，另一个合成测试进程继续运行。

回执位于该测试目录下的 `synthetic-project/verified-live-tasks.json`、`synthetic-project/verified-extended-tasks.json`、`synthetic-project/verified-sandbox-iteration.json` 和 `timeout-local-probe/verified-timeout.json`。Windows `agy mcp list` 在独立用户配置中识别了交付片段。

正式接入验收还包括 Antigravity 桌面使用最终配置发单和查询，以及 WSL 登录续期后的再发单。长期运行前要确定沙盒盘容量与保留期。当前对活动任务数、输入投影和任务日志设有限额。

## 文件清单

新增文件均在 `strategy_research_pipeline/manual_mcp/`。旧试点原件及正式 runner 未改动。

| 文件 | 用途 |
| --- | --- |
| `__init__.py`、`server.py` | 官方 MCP SDK 的六工具 stdio 接口 |
| `catalog.py`、`paths.py` | 只读台账、状态与分词、真实路径白名单 |
| `tasks.py`、`evidence.py` | 独立任务库、持久化与迁移、取消、只读快照 |
| `worker.py`、`wsl_exec.py`、`market_probe.py` | 后台领取、沙盒与回执校验、受控覆盖探查 |
| `tests/conftest.py`、`tests/test_manual_mcp.py`、`tests/test_six_tools.py` | 夹具与单元测试 |
| `tests/test_stdio.py`、`tests/live_stdio.py` | 精确六工具协议冒烟与可选的真实 WSL 验收 |
| `requirements.txt`、`requirements-dev.txt`、`mcp_config.snippet.json`、`README.md` | 独立环境依赖与接入说明 |
