# XCAGI 企业 AI 桌面平台

XCAGI 位于 [XCMAX](https://github.com/xcagi/XCMAX) 的 `FHD/` 子树。Windows 与 macOS 共用由 `main` 构建的宿主；客户定制通过版本化 Mod、账号权益和数据归属隔离交付。

本页只保留入口。功能、版本、架构和发布事实在既有 SSOT 中维护，避免重复说明漂移。

候选计划选优复用 [Google OR-Tools v9.15](https://github.com/google/or-tools/tree/v9.15) 的
`ortools==9.15.6755`（[Apache-2.0](https://github.com/google/or-tools/blob/v9.15/LICENSE)），
由原 Codex 工具提交候选，Pydantic 验证协议，CP-SAT 处理依赖、资源容量和期限。
简单有限候选直接比较；原 SoftConstraints 保存宿主权重，原 SQL 保存评估及切换证据。
自有代码只负责本产品原目标、账号/租户、审批、回执、预算和 CAS 的连接；通用求解、
模型运输和业务执行仍归原组件。求解最优仅指冻结候选及明确目标函数，不能证明模型预测成真。
48 项落点、单次目录时间上界与生产验收限制见 [流程 SSOT §10](docs/architecture/PROCESS_FLOW_SSOT.md#10-wg06-候选计划评估与最优选择)。

## 快速入口

| 内容 | 文档 |
|---|---|
| 日常工作与维护文档 | [START_HERE](docs/START_HERE.md)、[SSOT_INDEX](docs/SSOT_INDEX.md) |
| 多 AI 施工、共享工程状态与 PR 生命周期 | [根仓 CI SSOT](../docs/CI_SSOT.md#共享工程状态与-pr-生命周期) |
| 开发环境与运行 | [QUICK_START](docs/QUICK_START.md) |
| 功能边界与目录职责 | [FEATURE_MAP](docs/FEATURE_MAP.md) |
| Mod 开发与权限 | [MOD_AUTHORING_GUIDE](docs/guides/MOD_AUTHORING_GUIDE.md) |
| AI 员工配置 | [AI_EMPLOYEE](docs/AI_EMPLOYEE.md) |
| 迁移与历史入口 | [MIGRATION_REGISTRY](docs/MIGRATION_REGISTRY.md) |
| 更新内容 | [CHANGELOG](CHANGELOG.md) |

## 客来来模块

企业客户端的“数据来源”入口现统一为“客来来”，主路径 `/kellai`，标题为“智能生态 / 客来来”。普通模块 `mods/tools/kellai` 随企业包交付，五个工作区为连接与账号、消息中心、联系人、数据接入、自动化。原 `/data-sources` 和 ERP Mod 旧链接保留查询参数与定位片段并转到新入口；内部导航键保持兼容已有角色和移动菜单。

模块复用已有 `KellaiCustomerInbox`、本机文件授权、ELT、AI 模型和跟进任务，Pinia 中共享绑定、客户、会话及回执。渠道目录、实际收发能力与连接状态直接读取客来来；没有渠道能力就不显示可用发送，未实现的静态 planned 来源不再充当产品能力。每类渠道当前只有客来来配置的主实例，渠道凭据、回调和自动回复规则在客来来管理。

默认旧配对仍只申请 `customer_profiles.read`、`customer_conversations.read`。模块入口另申请 `channels.read`；`messages.send` 需用户主动选择并在客来来确认，保存当前 XCMAX 登录账号与企业范围，原只读绑定不自动升级。新代理固定访问本机 `127.0.0.1:8793`，复用客来来 `integrations/xcmax/channels`、`messages/send`、`messages/requests/{client_request_id}`。令牌不交给前端，不接受浏览器提供的渠道密钥或任意发送地址。

手动发送只使用已授权客户会话中的渠道联系人编号。每条发送按请求号保留独立回执，同一联系人的后一次发送不会覆盖前一次查询入口；任何未决请求仍阻止对该目标重复发送。超时和未知结果只查询原回执；同一账号与连接在关闭窗口或重启后仍恢复所有已保存请求编号，内容与令牌不进入该恢复存储。恢复或持久保存失败时拒绝发送；用户清除应用数据不在恢复保证内，多窗口存储也不提供原子互斥。账本 `accepted` 表示渠道受理，界面和小 C 按真实 `provider_state` 显示已发送、送达、已读或失败；未知请求不会因附带状态被升级为成功。桌面执行型渠道明确返回 `requires_desktop_execution`，不冒充服务端已发送。解除绑定不能撤回已受理的消息。

小 C 通过既有 `execute_erp_capability` 注册表调用 `kellai.channels/customers/conversations/send/receipt`，没有第二套 Agent 运行时。发送属于 high 风险、必须写审批、不自动重试；执行前复核封存的登录身份、客来来 scope、已持久化审批的精确收件人和正文，再以运行与步骤生成稳定请求编号。自动化页复用客来来配置入口；本模块人工发送授权不会自动开启自动发送规则。

摘要与草稿沿现有 `chat_completion_openai_format(profile="customer_copilot", request=request)` 使用宿主账户模型。独立客来来可配置现有 OpenAI 兼容账户网关 `/v1/models` 与 `/v1/chat/completions`（`xcauto-account`、`stream=false`）；需已有账户 JWT，或明确配置了钱包签名和 `llm:use` 的 PAT。渠道配对令牌不等于模型授权，LiteLLM 服务端主密钥不下发给模块，不建立另一套供应商密钥池。

验证边界：单元与本机契约测试只证明代码边界；真实外部渠道仍需要有效账号、凭据、可达回调和原始供应商回执，候选代码不能作为已发布或真实送达证据。

## 开源组件选型

执行迁移沿用本节固定的 SQLAlchemy、LangGraph 和 Codex SDK，并复用 [Pydantic 2.13.5](https://github.com/pydantic/pydantic)（MIT）校验合同。原任务先持久准备记录、冻结受影响的新派发，再以原 SQL CAS 同时激活计划和迁移回执；续跑在新模型请求前恢复交接。前向修复保留原失败节点，仅凭原 SQL 冻结回执证明未产生效果时允许显式替代，原目标继续独立验收。通用编排组件不掌握宿主的租户、审批及业务效果证据，新增代码只表达这些准入和继承规则；详细范围见[流程 SSOT §13](docs/architecture/PROCESS_FLOW_SSOT.md#13-执行迁移与生命连续性)。

Agent 持久化与生命连续性继续复用 Xiaox Runtime、固定 Codex SDK、[LangGraph 1.2.10](https://github.com/langchain-ai/langgraph)（MIT；checkpoint 4.3.0、SQLite 3.1.2、仓内 PostgreSQL 3.1.1+xcagi.1）和 [SQLAlchemy 2.0.51](https://github.com/sqlalchemy/sqlalchemy)（MIT）。原 SQL 任务、执行队列与事件账本保存状态和父子关系，LangGraph 同步保存检查点；已完成步骤按原业务回执恢复，未知副作用先对账。新增适配仅约束产品的租约代际、控制状态与回执身份，不新增调度器或检查点存储。

003 子任务合同复用仓内已锁定的 [Pydantic 2.13.4](https://github.com/pydantic/pydantic) 与 [jsonschema 4.26.0](https://github.com/python-jsonschema/jsonschema)（均为 MIT），使用 JSON Schema 2020-12 校验模型提案、输入和实际交付数据。宿主只补充这些通用组件不掌握的原父目标、task/run/员工身份、授权、预算和业务证据绑定；合同及修订保存在原 SQL 任务，不建立第二份任务账本。Codex SDK 接收冻结的交付 Schema，原 AgentToolExecutor、LangGraph、goal_verifier、Redis 资源协调及 OpenTelemetry 继续承担执行、编排、独立验收与观测；父任务只消费绑定原回执的核验结果。实施边界及 48 项、10 类考试证据维护在 [PROCESS_FLOW_SSOT](docs/architecture/PROCESS_FLOW_SSOT.md)，本地组件回归不替代真实企业环境验收。

模型和工具统一回读 `xcagi.call-receipt.v1`：已授权任务 API 与 Xiaox 原业务回执的 `call_receipts` 从上述 SQL 原记录派生，包含 task/run/step/call/request、租户、尝试、执行、独立核验、用量、时序及原记录摘要。预留或未决模型请求也可读；缺少计量为 `null`，不假设零消耗。执行完成不替代业务核验，未知结果不重放；投影视图不授予重试权限、不写第二份账本，也不进入原快照 CAS。相同原调用按身份去重并保留终态，不按用量相似性合并。此适配只表达宿主授权和证据语义，继续复用既有 SQLAlchemy 事务与结果核验器，版本和许可不变。
异常与补偿沿用上述检查点、SQL 账本和独立核验器；退避仍复用已锁定的 [Tenacity 9.1.4](https://github.com/jd/tenacity/tree/9.1.4)（Apache-2.0）。`domain/task_lifecycle/failure_protocol.py` 只把宿主确认的异常、派发和副作用事实投影为恢复动作，不执行重试或创建状态存储。通用重试库不掌握本产品的原请求回执、审批范围与补偿核验，故这些判定保留为薄适配；`RECOVERABLE_ERRORS` 仅定义捕获边界，不代表可再次执行。协议与验证范围见[流程 SSOT §2.2](docs/architecture/PROCESS_FLOW_SSOT.md#22-统一执行入口与任务状态实现与证据边界)。
A01 入口收敛和历史 JSON 续跑协议的退休边界统一维护于 [唯一执行链](docs/architecture/PROCESS_FLOW_SSOT.md#21-智能对话与业务工作流的唯一执行链)。员工及群聊回复使用原 Runtime，固定业务计划继续使用原 AgentOrchestrator；架构门禁阻止薄适配器重新引入模型选工具或自行重派。固定预览、已签名员工包的工具原语与外部 CLI 进程读写不作为第二个 Agent 内核。
旧聊天的 `ApiMixin`、`ConversationLlmMixin`、`IntentMixin` 和 `HandlersMixin` 已删除；调用方使用 `AIChatApplicationService`，经 `agent_runtime.chat` 转发至现役内核。会话配置、身份、历史、记忆及权限仍由原模块维护。超级员工的历史消息回读只消费原请求记录，不注入生成回复或启动 CLI 的能力；旧会话工作树创建、进程全局模式切换与不可达批量分支也已清退。离线评测通过现有 Runtime 计量接口和实际账本读回验证用量，不再实例化旧聊天执行器。本次清退不新增组件或依赖；员工连续性及外部工具执行入口的迁移须另按当前代码和原回执验收，不能由这些无消费者模块的删除推定完成。

复杂任务识别沿同一 [Codex SDK 0.171.0](https://github.com/openai/codex/tree/ccf9be8cc458bd6b8336fe84d68d8893f2691a5e)（Apache-2.0）轮次和既有 MCP/Pydantic 契约校验，复用 CognitiveRouter、ModelRouter、GoalContract、PlanGraph 及原 SQL CAS；不新增依赖。十二维语义、C0–C5、来源绑定与风险/授权/预算分离是 XCMAX 产品协议，通用 SDK 不拥有这些业务事实，因此仅增加宿主适配。默认 `FHD_TASK_COMPLEXITY_ENABLED=1`，显式 `0` 保留停用。原运行冻结的模型、任务及预算不因等级改变；纯文字回复复用已付费的原独立核验。冻结集比较接入 `scripts/dev/xiaoc_independent_eval.py complexity`，观察数据不直接训练或发布线上权重；完整48项落点及未验收边界见 [流程 SSOT](docs/architecture/PROCESS_FLOW_SSOT.md#复杂任务识别001)。
替代策略继续由上述固定 Codex SDK `0.171.0`（Apache-2.0）的原线程生成、比较与细化。宿主使用现有严格模型合同、PlanGraph 校验、SQLAlchemy CAS 和原工具桥登记候选；这些薄适配绑定 XCMax 的原目标、租户、授权、预算和业务回执，通用搜索或工作流组件不能替代这些产品事实。候选登记不会派发业务，已选方案通过原 `revise_task_plan` 原子交接同一任务；未新增模型循环、规划器、调度器、数据库表或依赖。原始探查、ELT 原生预演与工作簿签名计划审查分别标注证据范围；进程隔离不作为业务沙箱，当前并发容量不作为未来资源预留。实现、源码回归与真实模型/业务验收边界见 [流程 SSOT §2.5](docs/architecture/PROCESS_FLOW_SSOT.md#25-wg05-替代策略自主生成)。

Worker 的心跳、副作用登记与完成回执必须携带首次认领的 owner 和 execution_count；过期或被接管的执行者不得更新新租约或提交业务。入队、认领、接管与重启中断事件同原 SQL 事务提交。重启保留合法父子等待，只恢复原任务可证明安全的余步；取消、暂停及旧回执不能自动重新唤醒任务。回归入口为 `test_task_event_durability.py`、`test_stale_run_reconciler.py`、`test_task_execution_repository.py`、`test_worker_repository.py`、`test_native_task_recovery*.py` 与 `test_xiaox_receipt_projection.py`；原 PostgreSQL 事务 CI 同时执行新增账本用例。本地文件库、真实 PostgreSQL 和进程中断回归只证明相应恢复边界，真实模型及长时生产验收另行取证。

独立目标核验沿用固定 Codex SDK `0.171.0`、仓库内 LangGraph 检查点及现有 SQLAlchemy 任务、租约、请求和计费账本。产品适配只保存原目标、完整回执、候选回复、模型路由和核验器版本的摘要，以及已结算模型响应与未完成目标；通用编排组件不掌握这些宿主授权与业务证据，因此在原运行时增加适配，不另建 Agent Runtime。执行阶段从原调用、费用和活跃时长预算中预留核验资源；调用和费用通常保留四分之一、至少一次完整核验，核验总调用上限至多三次。补偿前仍须留出下一次核验资源，所有请求消耗原账本，不补充原总预算；同一核验检查点最多尝试三次（含首次）。未决副作用或模型费用继续等待原账本对账；核验恢复不启动 SDK 执行，缺口补偿仍经过原工具权限、审批与幂等入口。

Excel 公式复用 [LibreOffice Calc](https://github.com/LibreOffice/core)（MPL-2.0，发行版附带第三方许可）真实计算，现有 [openpyxl 3.1.5](https://foss.heptapod.net/openpyxl/openpyxl/-/tags/3.1.5)（MIT）及 [defusedxml 0.7.1](https://github.com/tiran/defusedxml/tree/v0.7.1)（PSF-2.0）负责读取、结构核对和安全 XML 解析。部署须配置 `LIBREOFFICE_PATH` 与完整 `LIBREOFFICE_EXPECTED_VERSION`，执行器版本不匹配即待核对。Linux 通过现有进程等待器和 `prlimit` 在启动前限制单进程 CPU 60 秒、地址空间 2 GiB、单文件 64 MiB 及文件描述符 256 个，并保留宿主更严格的既有限额；缺少限额机制即拒绝启动。共享应用数据目录的文件锁只允许一个 Calc 调用，等锁和执行共用原截止时间；这些限制不声称提供进程树总内存、PID 或文件系统沙箱。每次只在隔离副本和独立 profile 强制 OOXML 重算，保留原交付文件及 SHA，证据记录计算器版本、源/计算副本摘要和公式值摘要；宏、外链、外部函数及不支持的公式形态拒绝计算。原请求冻结的 `plan.expected.formula_values` 可声明独立预期值与数值容差；写入公式文本本身不构成计算或业务正确性证据。

历史 Linux 资格探测记录（以下是第三方引擎身份，不是产品发布版本）：开发版为 `LibreOfficeDev 26.8.0.0.alpha0 2c87e51eeaa2b413ff4ae097b2705eea1995d8e5`，连续复验出现退出 137 及系统 OOM 事件；可信发行包 `4:25.2.3-2+deb13u12` 的完整身份为 `LibreOffice 25.2.3.2 520(Build:2)`，真实启动受本地 IPC 权限阻断。这些历史探测未通过公式引擎验收；固定稳定版实算、Excel/跨平台兼容及客户原题完整执行仍须独立验收，不以本地合成回归替代。

业务导入边界复用现有 [Import Linter 2.15](https://github.com/seddonym/import-linter/) 与 [Grimp 3.17](https://github.com/python-grimp/grimp/)（均为 BSD-2-Clause），CI 从 `uv.lock` 安装精确版本。12 条合同统一在 `pyproject.toml`，覆盖领域纯度、工作流端口、LangGraph 接入和回执读取边界；已清退旧 AST 扫描器及其 YAML 规则副本。LangGraph 由原 `ServiceContainer` 组装，缓存失效、聊天显示与流式取消分别复用原工具注册表、显示规则和 `StreamWorker`；回执分类与投影由原领域结果模块和基础设施回执模块共同承接。边界检查及其负例沿用现有 arch-fitness 门禁，运行时改动由原变更分类器触发业务合同测试。

软件购买继续复用 lockfile 固定的 [Vue 3.5.45](https://github.com/vuejs/core)、[Vue Router 5.5.1](https://github.com/vuejs/router) 与 [Element Plus 2.14.8](https://github.com/element-plus/element-plus)（均为 MIT），沿原组件、登录回跳、订单与支付结果页面展示一个软件买断选项。支付履约复用 [SQLAlchemy 2.0.51](https://github.com/sqlalchemy/sqlalchemy)（MIT）的事务和已有订单幂等机制；独立支付服务沿用 [Spring Boot 4.0.8](https://github.com/spring-projects/spring-boot) 与 [WeChat Pay Java 0.2.17](https://github.com/wechatpay-apiv3/wechatpay-java)（Apache-2.0，版本见 `java_payment_service/pom.xml`）。新增适配只处理标准 SKU、历史授权兼容、固定试用到期和商业条款镜像；定制仍走确认报价后的原订单，AI 仍走原钱包，不新增计费框架。当前价格与交付边界见[账号 SSOT](docs/account_system_ssot.md#221-企业购买形态)；受控测试支付不代表生产验收。

企业 Agent 的固定本地执行器复用 [OpenAI Codex Python SDK / App Server](https://github.com/openai/codex/tree/ccf9be8cc458bd6b8336fe84d68d8893f2691a5e) `0.171.0`（Apache-2.0）；`uv.lock` 同时固定 `openai-codex-cli-bin`。SDK/App Server 负责模型工具循环、会话与事件，使用 `thread/inject_items` 将同会话已核验的历史消息按原角色导入新任务。XCMAX 负责身份、额度、工具权限、持久任务与独立结果核验。受控工具使用已锁定的 [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk/tree/77001c96f9507be0f4d009b83210a384a5e08bda) `2.3.0`（MIT）；原动作工具在员工执行时发布该能力的嵌套输入 Schema，权限和回执仍由原宿主校验。模型流解析复用 [httpx-sse](https://github.com/florimondmanca/httpx-sse) `0.4.3`（MIT），私有回环服务使用现有 Uvicorn。标准服务器、Linux 热更新和桌面依赖均安装固定 SDK/CLI，已移除旧 `codex-runtime` 空 extra。桌面包收集 SDK 模块、CLI 资源及版本元数据，构建门禁实际启动 App Server 并核验协议版本。

CI 调度参考 [VS Code 的 PR 工作流](https://github.com/microsoft/vscode/blob/82a40f4bfe8f38e4b712be169251e23cd2f7b993/.github/workflows/pr.yml)（MIT），复用 GitHub Actions 原生事件过滤、PR 并发取消和任务输出。变更范围继续由现有 `change_classifier.py` 统一判断，完整分片及覆盖率证据保留，具体执行口径见根仓 [CI SSOT](../docs/CI_SSOT.md#分片执行与耗时观测2026-11-22)。后端质量检查、全部分片和发布验证从现有 `uv.lock` 同时读取 pytest、pytest-cov、coverage 的精确版本；锁缺失或歧义时在安装前停止，避免排队期间工具发版造成报告工具链漂移。

Smoke 与真实 API E2E 使用官方 [setup-uv 6.8.0](https://github.com/astral-sh/setup-uv/tree/d0cc045d04ccac9d8b7881df0226f9e82c39688e)（MIT）缓存依赖下载，每次仍从当前检出源码安装并校验依赖；离线 Agent 评测通过 Python 标准库输出脱敏 JUnit，由官方 [upload-artifact 4.6.2](https://github.com/actions/upload-artifact/tree/ea165f8d65b6e75b540449e92b4886f43607fa02)（MIT）按源码、运行和重试身份保存。过期 CI 清理复用官方 [github-script 9.0.0](https://github.com/actions/github-script/tree/3a2844b7e9c422d3c10d287c895573f7108da1b3)（MIT，Node 24）；清理复用 GitHub REST 2022-11-28 的 [cancel](https://docs.github.com/en/rest/actions/workflow-runs?apiVersion=2022-11-28#cancel-a-workflow-run) 与 [force-cancel](https://docs.github.com/en/rest/actions/workflow-runs?apiVersion=2022-11-28#force-cancel-a-workflow-run)，本仓只增加 PR、运行和提交身份核验。可信主线的 `pull_request_target` 不检出或执行 PR 内容；新 head 冲突而未触发原生取消时，只对同 PR 旧 head 的原始 attempt 请求普通取消。强制收尾仍要求同 attempt 已有 cancelled job 证据；当前提交的 `always()` 门禁保留。新增 Action 引用固定完整提交。真实 API E2E 的随机端口是构建输入，因此仍独立严格构建。

自主编程继续调用已集成的 [OpenAI Codex `rust-v0.153.4`](https://github.com/openai/codex/tree/rust-v0.153.4)（Apache-2.0），GitHub worker 的版本由既有 manifest/lock 固定；本机设备记录实际探测到的 CLI 版本，不能用云端锁版代替本机身份。`cli_output_stream.mjs` 依据同版原生 JSONL 事件与进程退出共同形成回执；`turn.completed`、退出码 0、完整事件流须同时成立，单条工具完成或文本不是整轮成功。保留可内部重试的错误事件，最终仍核对原生终态。旧安装入口转发同一 Para 执行器，真实执行开始后不因配额或工具失败重放；失败补丁保留用于核对，不能进入发布。版本、thread、usage 和执行回执沿原任务报告/outbox 回传。

Para 首次派工先核对 `/api/health` 的 `task_request_recovery_version=1`，冻结全部设备计划和每次原请求正文。`POST /api/tasks` 与 `GET /api/tasks/by-request/:client_request_id` 都核对服务端计算的正文 SHA-256、原 task/subtask/device；消息轮询只读恢复，获授权的原调用续接只派发尚未发送的设备。配套服务 `42433422/devfleet-private` 沿用 SQLite 原生事务、唯一约束和既有重连调度，不能只升级客户端。客户端复用已固定的 [filelock 4.2.4](https://github.com/tox-dev/py-filelock/tree/4.2.4)（MIT）单例可重入文件锁，保留跨进程原请求互斥；未知结果不切换 webhook/CLI 重做。新任务须配置原 Para 地址、账号令牌、仓库与在线设备，旧服务在创建前停止；历史已知 task 仍可读取。

工具回执复用现有 `app/domain/task_lifecycle/results.py`、SQL 幂等账本及 LangGraph，统一首次执行、已观察工具记录、后继节点与历史恢复的 unknown 语义；普通业务 `data.status` 不冒充执行状态。LangGraph 检查点包使用仓库带回补的版本，源码基线与补丁见 `packages/xcagi_langgraph_*/PROVENANCE.json`，不是声明上游发行了同名 fork 版本。[MCP Python SDK 2.3.0](https://github.com/modelcontextprotocol/python-sdk/tree/77001c96f9507be0f4d009b83210a384a5e08bda) 与 [jsonschema 4.26.0](https://github.com/python-jsonschema/jsonschema/tree/v4.26.0)（均为 MIT）承接工具参数校验和 `isError` 回执，校验详情只返回字段路径、约束和缺少的字段名。账号、审批、原任务身份和副作用核对属于产品适配，不重建通用代理或编排引擎。完整缺口及验收边界见 [自治手册](../docs/autonomy.md#自主编程与工具执行)。

客来来工作区复用前端 lockfile 已固定的 [Vue 3.5.45](https://github.com/vuejs/core/tree/v3.5.45)、[Pinia 4.1.0](https://github.com/vuejs/pinia/tree/v4.1.0)、[Element Plus 2.14.8](https://github.com/element-plus/element-plus/tree/2.14.8)（均为 MIT）。采用现有 tabs、table、switch、状态 store 和请求工具，不搬入 React/Tauri 页面或新增渠道 SDK；渠道协议仍由客来来统一负责。

Computer Use 在现有 `desktop_automation` 工具内复用 [Playwright Python 1.65.1](https://github.com/microsoft/playwright-python/tree/v1.65.1)（Apache-2.0）、[PyAutoGUI 0.9.54](https://pypi.org/project/PyAutoGUI/0.9.54/)（[BSD-3-Clause 源码](https://github.com/asweigart/pyautogui)）及 [Pyperclip 1.9.0](https://pypi.org/project/pyperclip/1.9.0/)（[BSD-3-Clause 源码](https://github.com/asweigart/pyperclip)），版本与传递依赖锁于 `pyproject.toml` 的 `computer-use` extra 和 `uv.lock`。 Unicode 剪贴板输入仅接受可确认的纯文本格式；Linux 需 `xclip` 枚举格式，图片、富文本及未知格式均拒绝覆盖。浏览器使用独立 Context，桌面使用主屏截图、鼠标键盘与剪贴板；沿用 Agent 审批、租户归属与 `run_id`，不另建 Agent。启用条件、安装及核验边界见 [AIOPEN 的 Computer Use 说明](docs/aiopen.md#computer-use桌面与浏览器执行器)；源码回归不代表安装包或 Windows/macOS 真机验收通过。

浏览器执行复用 [Playwright Python 1.65.1](https://github.com/microsoft/playwright-python/tree/v1.65.1)（Apache-2.0，`browser` extra 与 `uv.lock` 固定版本，与现有前端版本一致）的 BrowserContext、严格 locator、自动等待、断言、上传与下载。内部页面沿用 AIOPEN 光标；任务、模型路由、审批、租约、幂等和文件存储均复用现有 Agent。未引入另一套 Agent 循环：[Playwright MCP](https://github.com/microsoft/playwright-mcp) 可作外部客户端接入，普通 MCP 通道保留逐调用语义，多步 AI 浏览器另由同一任务绑定的持久 MCP 会话维持页面状态，页面丢失后仍不重放操作，直接浏览器和 MCP 共用来源、定位与证据脱敏政策，各自保留原会话、审批和执行账本；[Browser Use](https://github.com/browser-use/browser-use) 与 [Stagehand](https://github.com/browserbase/stagehand)（均 MIT）提供更高层模型编排，本次选择更薄的 Playwright 原语适配。配置、代码边界与剩余缺口见 [浏览器执行接入](docs/aiopen.md#agent-浏览器执行闭环)。

小 C 桌面浮窗复用已锁定的 [Electron 45.3.4](https://github.com/electron/electron/tree/v45.3.4)（MIT）`BrowserWindow` 和 `Tray`，沿用现有小 C 对话组件和同一登录会话。

浏览器进程预算复用既有 [psutil 7.2.2](https://github.com/giampaolo/psutil)（BSD-3-Clause，`uv.lock` 与部署锁均已固定）和 Agent 子进程握手、截止及回收器。真实 Chromium 对照确认 2 GiB 虚拟地址上限会阻止启动，浏览器任务因而使用整棵已观测进程树的 RSS 预算，默认仍为 2 GiB；CPU、句柄和 Chromium sandbox 保留。RSS 轮询是运行预算监督，严格内核内存隔离需部署侧 cgroup 等机制，不能把前者当成后者。

Computer Use 在现有 `desktop_automation` 工具内复用 [Playwright Python 1.65.1](https://github.com/microsoft/playwright-python/tree/v1.65.1)（Apache-2.0）、[PyAutoGUI 0.9.54](https://pypi.org/project/PyAutoGUI/0.9.54/)（[BSD-3-Clause 源码](https://github.com/asweigart/pyautogui)）及 [Pyperclip 1.9.0](https://pypi.org/project/pyperclip/1.9.0/)（[BSD-3-Clause 源码](https://github.com/asweigart/pyperclip)），版本与传递依赖锁于 `pyproject.toml` 的 `computer-use` extra 和 `uv.lock`。 Unicode 剪贴板输入仅接受可确认的纯文本格式；Linux 需 `xclip` 枚举格式，图片、富文本及未知格式均拒绝覆盖。浏览器使用独立 Context，桌面使用主屏截图、鼠标键盘与剪贴板；沿用 Agent 审批、租户归属与 `run_id`，不另建 Agent。启用条件、安装及核验边界见 [AIOPEN 的 Computer Use 说明](docs/aiopen.md#computer-use桌面与浏览器执行器)；源码回归不代表安装包或 Windows/macOS 真机验收通过。

浏览器执行复用 [Playwright Python 1.65.1](https://github.com/microsoft/playwright-python/tree/v1.65.1)（Apache-2.0，`browser` extra 与 `uv.lock` 固定版本，与现有前端版本一致）的 BrowserContext、严格 locator、自动等待、断言、上传与下载。内部页面沿用 AIOPEN 光标；任务、模型路由、审批、租约、幂等和文件存储均复用现有 Agent。未引入另一套 Agent 循环：[Playwright MCP](https://github.com/microsoft/playwright-mcp) 可作外部客户端接入，普通 MCP 通道保留逐调用语义，多步 AI 浏览器另由同一任务绑定的持久 MCP 会话维持页面状态，页面丢失后仍不重放操作，直接浏览器和 MCP 共用来源、定位与证据脱敏政策，各自保留原会话、审批和执行账本；[Browser Use](https://github.com/browser-use/browser-use) 与 [Stagehand](https://github.com/browserbase/stagehand)（均 MIT）提供更高层模型编排，本次选择更薄的 Playwright 原语适配。配置、代码边界与剩余缺口见 [浏览器执行接入](docs/aiopen.md#agent-浏览器执行闭环)。
浏览器执行复用 [Playwright Python 1.65.1](https://github.com/microsoft/playwright-python/tree/v1.65.1)（Apache-2.0，`browser` extra 与 `uv.lock` 固定版本，与现有前端版本一致）的 BrowserContext、严格 locator、自动等待、断言、上传与下载。内部页面沿用 AIOPEN 光标；任务、模型路由、审批、租约、幂等和文件存储均复用现有 Agent。[Playwright MCP](https://github.com/microsoft/playwright-mcp) 复用原 LangGraph 和按任务保留的浏览器会话；[Browser Use](https://github.com/browser-use/browser-use) 与 [Stagehand](https://github.com/browserbase/stagehand)（均 MIT）提供更高层模型编排，本次选择更薄的 Playwright 原语适配。配置、代码边界与剩余缺口见 [浏览器执行接入](docs/aiopen.md#agent-浏览器执行闭环)。


客来来工作区复用前端 lockfile 已固定的 [Vue 3.5.45](https://github.com/vuejs/core/tree/v3.5.45)、[Pinia 4.1.0](https://github.com/vuejs/pinia/tree/v4.1.0)、[Element Plus 2.14.8](https://github.com/element-plus/element-plus/tree/2.14.8)（均为 MIT）。采用现有 tabs、table、switch、状态 store 和请求工具，不搬入 React/Tauri 页面或新增渠道 SDK；渠道协议仍由客来来统一负责。


开发自动化继续使用 [LangGraph 1.2.10](https://github.com/langchain-ai/langgraph)（MIT；checkpoint 4.3.0、SQLite 3.1.2 与已吸收的 PostgreSQL 适配版本见 `packages/retort_engine/pyproject.toml`）保存审批、中断和交付等待，不增加另一套任务引擎。GitHub 执行迁移到官方 Actions 独立 job：执行候选、受信发布、恢复原验证、独立验收；[checkout 4.4.0](https://github.com/actions/checkout/tree/11d5960a326750d5838078e36cf38b85af677262)、[upload-artifact 4.6.2](https://github.com/actions/upload-artifact/tree/ea165f8d65b6e75b540449e92b4886f43607fa02)、[setup-node 4.4.0](https://github.com/actions/setup-node/tree/49933ea5288caeca8642d1e84afbd3f7d6820020)、[setup-python 7.1.0](https://github.com/actions/setup-python/tree/6d4fd22b20465ccc0f7354476588e8df7c9ca0e0) 均为 MIT，并在相关源 workflow 固定完整提交。候选用 Git 原生 bundle 传递，发布任务只导入对象，不执行候选代码；原共享身份发布入口保持禁用。

GitHub 业务适配复用 [HTTPX 0.28.1](https://github.com/encode/httpx/tree/0.28.1)（BSD-3-Clause；沿用既有依赖锁）及 GitHub REST `2022-11-28` 的 merge SHA 并发守卫、dispatch run ID、Issues/Actions 持久回执；配置使用 PyYAML 6.0.3（MIT）。共享工程状态继续使用现有 [GitHub CLI](https://github.com/cli/cli)（[MIT](https://github.com/cli/cli/blob/trunk/LICENSE)）和 [Git References REST](https://docs.github.com/en/rest/git/refs?apiVersion=2022-11-28#update-a-reference)，复用 Git 不可变对象、单父提交与非强制快进实现台账 CAS；Git/gh 沿用现有 runner 安装，不新增下载器、依赖锁或协调服务。产品适配仅增加仓库/PR 身份、路径租约、快照新鲜度和生命周期合同，规则只在[共享工程状态权威节](../docs/CI_SSOT.md#共享工程状态与-pr-生命周期)维护。已知 Para 控制任务优先恢复；未知外部写入结果保留待核对，不能保证跨 GitHub/Para 的恰好一次。正式完成需受保护主干合入、同提交 CI/安全扫描、已有发布审批、部署证据及线上 SHA/制品摘要一致；分支验收不会提前归档为上线成功。共享宿主交付不替代桌面安装包及客户 Mod 的原有验收。交付操作见根仓 [CI SSOT](../docs/CI_SSOT.md#自治闭环autonomy)。

Retort 复用 Git 原生归档与 [GitHub Compare REST 2022-11-28](https://docs.github.com/en/rest/commits/commits?apiVersion=2022-11-28#compare-two-commits) 核对修复提交与实际发布的祖先关系。MODstore 通过 [GitHub artifact attestations](https://github.com/actions/attest-build-provenance/tree/e8998f949152b193b063cb0ec769d69d929409be)（MIT，锁定提交 `e8998f949152b193b063cb0ec769d69d929409be`）签署原生 Git tar（Git GPL-2.0），由 GitHub CLI 验证签名和签名工作流身份。部署回执绑定签名制品摘要、版本、实际发布 SHA 与公共运行读回。策展员沿用已审查执行包、Python 标准库 `zipfile` 和 Retort 已有加密证据存储，核对批准和原包后生成私有候选 `.xcemp`，读回包与执行凭证后登记完成。

客户反馈改进接入已有 Retort 的 LangGraph 和正式发布核验。管理端复用已锁定的 [Element Plus 2.14.8](https://github.com/element-plus/element-plus/tree/2.14.8)（MIT）表格、步骤和抽屉；审批仍显示准确脱敏复现并绑定摘要，公开计划不含客户原文。客户复现是不可信输入，管理员审批不授权其访问执行器凭据。原 Retort 反馈/训练工作单仅在固定 OpenCode/SRT 的 `srt-0.0.83-header-only-platform-v1` 准入、原派工审批和公司/组合预算绑定全部有效时继续；隔离 worker 只有占位符，模型 grant 由原 event/task/subtask/attempt 核验后领取。原候选发布、独立验证、main 和交付验收仍逐步核对。原 PR repair 沿同一隔离与发布组件，使用自身 MacControlTask、原请求摘要、独立预算 UUID 和 `control_task_id` grant，禁止借用 Retort event 身份；候选经受信消费者核对后 CAS 快进原分支，再核对原候选 CI。缺少原批准、隔离或可信用量时保持相应 waiting/blocked，未知执行只核对原回执；普通非修复任务沿用原路径。群体效果按 [GrowthBook 5.2.0](https://github.com/growthbook/growthbook/tree/0bd125f5a1df8dcde5b1dd1996bc0bc7e1b1e73d)（开源核心 MIT，企业目录另行许可）的 REST v1 读取原统计，真实付费复用客户价值账本的支付源与退款排除规则。

已有 `MODSTORE_RETORT_PROTOCOLS` 的冻结验收方案可选配 `customer_feedback`。其中 `domain` 为 `platform` 或 `software`，`surface` 固定为 `shared_web`，`goal` 为适合公开派工的目标。若同时配置 `MODSTORE_RETORT_FEEDBACK_ACTOR_ID` 和 `MODSTORE_RETORT_FEEDBACK_TEMPLATE`，现有调度器每天自动选题一次；审批不能代替上述隔离身份和预算准入。可选的 `growthbook` 指定 `project`、`metric`、`minimum_users`，由 `MODSTORE_RETORT_GROWTHBOOK_URL` 和服务端只读 API 密钥连接实验。实验 `trackingKey` 使用 `xcagi-retort-<运行 ID>`，标签使用 `xcagi-release-<正式提交>`。`track_paid_outcome` 启用同一账号、订单、目标与制品的商业对账。实验或付费证据缺失时保持待核对。

演化信号的时间与数值护栏复用 Python 标准库 `datetime` / `math`：`generated_at` 按既有信号回看窗口判断新鲜度，`window` 仅表示统计范围，缺测和证据不足沿用原 `needs_human` 账本回执。

智能对话执行流复用现有 AI SDK / Vue 栈，选型和许可证如下：

| 层 | 固定来源 | 复用边界 |
|---|---|---|
| 桌面更新 | [electron-updater 6.8.11](https://github.com/electron-userland/electron-builder/tree/electron-updater%406.8.11/packages/electron-updater)，MIT | 沿用上游频道、灰度、制品哈希校验与安装。产品 provider 在同一次清单请求上验 Ed25519。Windows 未签名候选沿用 NSIS 安装包和临时手动下载流程。 |
| 桌面长时运行 | [psutil 7.2.2](https://github.com/giampaolo/psutil)，BSD-3-Clause；[Playwright Python 1.65.1](https://github.com/microsoft/playwright-python/tree/v1.65.1)，Apache-2.0；[electron-log 5.4.4](https://github.com/megahertz/electron-log/tree/v5.4.4)，MIT | 复用进程树采样、真实窗口/CDP 与同步文件轮转；版本固定于现有 Python 锁、原生工作流和桌面 npm 锁。产品胶水仅绑定安装身份、隔离账号、故障观察与原始工作流证据，取代旧 Bash 探针和自制日志流。运行入口、资源预算与实机证据边界见 [CI SSOT](../docs/CI_SSOT.md#桌面双平台长时运行)。 |
| 执行卡片 | [shadcn-vue v2.9.0](https://github.com/unovue/shadcn-vue/tree/39cb0b277f009e47de2dc62c4217755fb9a27eec/apps/v4/registry/bases/reka/ui/trace)，MIT | `frontend/src/components/ui/trace/` 保留上游 Trace / Collapsible 结构及许可；仅替换样式、图标和 Vue getter，使用已有 Reka UI 2.11.0，无额外 CSS 框架。 |
| 消息状态 | [Vercel AI SDK 7.0.173](https://github.com/vercel/ai)，Apache-2.0，版本由前端 lockfile 固定 | `readUIMessageStream` 组装文本和工具事件，`ChatStatus` 提供会话状态。参考 [Open WebUI 的会话任务事件](https://docs.openwebui.com/features/extensibility/plugin/development/events/) 按会话分发，产品层只绑定账号、Mod、会话和审批回执。 |
| SSE 解析 | [eventsource-parser 4.1.3](https://github.com/rexxars/eventsource-parser)，MIT | 从现有传递依赖提升为直接锁定依赖，代替手写 SSE 分隔解析，支持碎片、CRLF、多行 data。 |
| 文件下载完整性 | [@noble/hashes 2.4.0](https://github.com/paulmillr/noble-hashes)，MIT，精确版本固定于前端 package 和 lockfile | 复用 SHA-256 核对原文件回执与实际下载字节；HTTPS、桌面和局域网 HTTP 使用同一校验，不依赖安全上下文专属 WebCrypto。 |
| 员工办公室 | [Pixel Agents v1.6.0](https://github.com/pixel-agents-hq/pixel-agents/tree/4dd14d612fd37d89ffbbc977959f572395c4eec8)，MIT | 固定提交 `4dd14d612fd37d89ffbbc977959f572395c4eec8` 的 Canvas 2D 渲染、工位、精灵与动画核心；仅加 Vue/部门/任务胶水，异步加载，无新增运行时依赖。角色来源为 MetroCity CC0，原许可、源文件校验和可复现导入脚本见 [third_party/pixel-agents](third_party/pixel-agents/README.md)。 |
| 执行打转检测 | [openhands-sdk 1.64.1](https://pypi.org/project/openhands-sdk/1.64.1/)，MIT | 复用上游 `StuckDetector` 的“动作/观测重复、动作/错误重复、动作/观测交替”判定与默认阈值（4/3/6，20 事件窗口），迁移到 `app/infrastructure/xiaox/stuck_detection.py`；仅把 OpenHands 事件模型替换为本宿主可观测的工具调用/业务观测/工具错误，产品层保留停止原因与回执边界。上游文件校验和、迁移范围与未覆盖项见 [third_party/openhands-stuck](third_party/openhands-stuck/README.md)。 |
| 员工任务与图谱 | [Vue Flow 1.48.2](https://github.com/bcakmakoglu/vue-flow) / [Element Plus 2.14.8](https://github.com/element-plus/element-plus/tree/2.14.8) / [Element-Plus-X Sender 1.3.98](https://github.com/element-plus-x/Element-Plus-X/tree/ac84d0820afe2ccbc2ce515750bca0a61bb82fb9/packages/core/src/components/Sender) / [noUiSlider 15.8.1](https://github.com/leongersen/noUiSlider/tree/15.8.1)，MIT | Dialog 展示工位详情，ElSelect 选择企业模型，Sender 接入对话，noUiSlider 提供跟手拖动、档位吸附及键盘操作。 |
| 执行链观测 | [OpenTelemetry Python v1.45.2](https://github.com/open-telemetry/opentelemetry-python/tree/v1.45.2)，Apache-2.0；SDK/API 1.45.2、OTLP exporter 1.45.1 由现有 `uv.lock` 固定 | W3C 身份、工具/NeuroBus span、批处理队列和关闭复用 SDK；排队属性由原生 `BoundedAttributes` 递归冻结，不增加容量或截断策略。既有 GenAI JSONL 只保留属性适配与文件 sink，共用同一 provider 生命周期。 |
| 审批队列 | [Reka UI 2.11.0](https://github.com/unovue/reka-ui)，MIT，版本由现有前端 lockfile 固定 | Tabs 处理键盘导航与可访问性，审批 Mod 绑定队列、数据和分页。 |
| SLO 错误预算候选规则 | [Sloth v0.16.0](https://github.com/slok/sloth/releases/tag/v0.16.0)，Apache-2.0，CI 镜像固定 `ghcr.io/slok/sloth:v0.16.0` | 复用 Sloth 的多窗口燃烧率规则生成器，针对现有 Prometheus 业务事件指标生成候选告警；不新增第二套 SLO 事实源，不自动替换线上告警。原采集器仍核对样本下限、24h 抓取率和正式发布身份，规则生成/合成测试不代表现场已启用或业务指标达标。 |
| 子进程观测 | Python 标准库 `multiprocessing.Pipe` | 只增加隔离工具与现有 StreamLifetime 的 JSON 进度适配，保留业务回执、绝对截止、进程回收、租户和审批控制。 |
| ELT 预演续租 | [CPython 3.12.13 threading](https://github.com/python/cpython/blob/v3.12.13/Lib/threading.py)，PSF-2.0 | 阻塞解析和字段映射期间使用线程及 Event，在独立短事务校验原租户和租约令牌。 |
| 工作簿原生格式、校验与打印 | [openpyxl 3.1.5](https://foss.heptapod.net/openpyxl/openpyxl/-/tags/3.1.5)，MIT | 复用列宽、表格及其可选计算列和合计行、条件格式、数据验证、定义名称和页面布置对象，由写入员写入和独立质检员重开核验。 |
| ELT 台账证据 | [openpyxl 3.1.5](https://openpyxl.readthedocs.io/en/3.1.5/)，MIT | 复用只读行列坐标。现有结构化模型只判断客户归属，入库校验逐行核对原件。 |
| ELT 事务与提交恢复 | [SQLAlchemy](https://github.com/sqlalchemy/sqlalchemy)，MIT；服务端与桌面锁 `2.0.52`，开发 `uv.lock` 为 `2.0.51` | 使用 `Session.begin_nested()` 保存点隔离失败行，既有租约 UPDATE 建立外层事务；提交应答丢失只在独立 Session 核对原行回执和计数。移除先回滚再重写已成功行的逻辑；知识库独立写入前释放 SQL 写锁，逐行记录回执。 |
| ELT 归档并发 | [filelock 4.2.4](https://github.com/tox-dev/filelock)，MIT；[cryptography](https://github.com/pyca/cryptography)，Apache-2.0/BSD-3-Clause，`uv.lock` 为 `50.0.0`、桌面锁为 `50.0.1` | 复用跨进程文件锁与 Fernet；首次生成密钥互斥且独占创建，已有无效密钥拒绝替换；密文限额按编码开销计算，解密后核对原长度和摘要。 |
| ELT 外部回执 | [Tenacity 9.1.4](https://github.com/jd/tenacity)，Apache-2.0；[jsonschema 4.26.0](https://github.com/python-jsonschema/jsonschema)，MIT；[HTTPX 0.28.1](https://github.com/encode/httpx)，BSD-3-Clause | 成熟重试器只处理连接建立或取得连接池失败；读写超时、协议错误和 HTTP 错误不重发。固定本地 Schema 核对原任务、分片、幂等键和明确提交行数，不远程解析 Schema；每片已收到的回执写回原运行，保存成功后才发送下一片。 |
| ELT 交付文件 | openpyxl `3.1.5`（MIT）与 Python 标准库 `csv`、`tempfile`、`os.replace`（PSF-2.0） | XLSX 逐格核对值、类型与格式，CSV 逐行回读；临时文件通过后原子发布。唯一下载入口发送有界、摘要已核验的字节快照，缺摘要或摘要失配不放行。 |

ELT 仍沿原 `EltRun` / `EltRunRow` 与 Codex、LangGraph 的批准任务执行，不新增调度器或状态账本。重复表头和天然后缀碰撞由现有表头生成器消歧，原标签、列坐标和表头行保存在来源信息中，字段含义继续由模型判断。SQL 保存点、加密、文件锁、表格解析和重试均来自上述固定组件；保留的产品适配只负责原租户/账号、审批版本、行数守恒和业务回执，通用库不能替代这些产品事实。

### 通用表格事实与读取支持

`app.domain.tabular_facts` 定义 `tabular-facts-v1`；`app.application.tabular_workbook` 编排已授权 Excel 快照，格式读取器归 `infrastructure`，员工经 `host_services` 薄适配。文档与位置 ID 绑定原件 SHA256、解析器版本和授权作用域，ID 本身不授予读取权限。原 `ParsedDataset`、`workbook.json` 和 Office 工具返回继续提供兼容投影，原始事实与模型推断分别保留。

| 输入 | 复用来源、现有 uv.lock 版本与许可 | 本次读取范围与明确限制 |
|---|---|---|
| XLSX / XLSM | [openpyxl 3.1.5](https://openpyxl.readthedocs.io/en/3.1.5/)（MIT）及标准库 OOXML ZIP（PSF-2.0） | 实际原生单元格、全部工作表目录、类型、公式/缓存、样式和原生对象；宏和外部链接仅作来源证据，不执行；图表页与未解释对象明确 partial。 |
| CSV / TSV | Python 标准库 `csv`（PSF-2.0） | 共用流式读取，保留重复/空表头、引号内换行、空白及物理行区间；兼容列名消歧不覆盖原表头。 |
| JSON / XML | 标准库 `json`（PSF-2.0）、[defusedxml 0.7.1](https://github.com/tiran/defusedxml)（PSF-2.0） | 原生嵌套树、JSON Pointer/XML 节点路径；拒绝重复 JSON 键、非有限数、DTD/外部实体及超预算结构。 |
| DOCX | [python-docx 1.2.0](https://github.com/python-openxml/python-docx)（MIT） | 段落/表格原顺序、合并、嵌套表格、页眉页脚及 OOXML 来源；绘图与分页渲染不计完整支持。 |
| PPTX | [python-pptx 1.0.2](https://github.com/scanny/python-pptx)（MIT） | 幻灯片、形状、表格合并、备注及 EMU 坐标；组内坐标保留原坐标系，不声称像素渲染等价。 |
| 文本 PDF | [pdfplumber 0.11.10](https://github.com/jsvine/pdfplumber)（MIT）、[pypdf 6.21.4](https://github.com/py-pdf/pypdf)（BSD-3-Clause） | 逐页文字/表格几何与原件来源；无文本页要求 OCR，复杂版面识别不以文字提取成功代替。 |
| HTML | [lxml 6.1.3](https://github.com/lxml/lxml)（BSD-3-Clause） | 静态 DOM、节点路径及 rowspan/colspan；禁网络解析、不执行脚本，动态内容缺失明确 partial。 |
| 复杂版面 / 扫描 PDF / 图片 | [Docling 2.150.1](https://github.com/docling-project/docling)（MIT）、[RapidOCR 1.4.4](https://github.com/RapidAI/RapidOCR)（Apache-2.0）；PP-StructureV3 准入见下文 | Docling 原生导出与 provenance 保留；混合 PDF 按页路由；缺结构后端不能将文本兜底标为完整表格。真实 OCR 权重与中文标注集尚待资格验证。 |
| XLS | [xlrd 2.0.2](https://github.com/python-excel/xlrd)（BSD-3-Clause） | 保留既有 ELT 读取/转换入口；尚未证明与 XLSX 原生事实层逐格等价，不能据此宣称统一保真。 |
| XLSB / ODS / Parquet / Arrow | 本次未引入新依赖 | 新事实读取接口明确 unsupported；Calamine/Arrow 仍为候选，不能把候选或旧 SQL 查询能力计作格式验收。 |

运行库版本保持现有依赖锁；新增 HTML 适配的开发类型检查采用固定 [types-lxml 2026.2.16](https://pypi.org/project/types-lxml/2026.2.16/)（Apache-2.0）及锁定传递类型包，不升级运行库。格式适配只增加来源、预算、完整度与兼容投影，不自行实现计算引擎、调度器或第二业务库。Word/PPT 旧二进制格式沿既有转换能力，缺转换后端须拒绝，不能改后缀冒充新格式。

Excel 原件读取上限 40 MiB，压缩包先检查解压体积、成员、XML 实体与合并物化预算；完整原生事实读取另设 500000 个实际单元格加合并面积的物化上限，预算不足明确拒绝或报告 partial。兼容 pandas 的 OOXML 表格视图另按真实行列位置限制 500000 个矩形槽，在表头识别和物化前拒绝超限；不信任 dimension 或输出 max_rows，超限返回原生 cells 回读指引。原生稀疏路径不受该矩形阈值影响。ELT 仍复用 `ParsedRows` 磁盘分页，远坐标不扫描整片空矩形。导航只用于定位：`excel_analysis.read` 的原生分页/范围回读重新核对当前账号、租户、文件版本与 SHA256，40 KB 导航预算、Office 结果预览预算和业务筛选都不得静默删除原始事实。公式缓存存在只代表原件携带该值，`data_only` 不证明重算，读取不执行公式、宏、DDE 或外部链接。

原生读取复用固定 openpyxl 3.1.5 的 `ExcelReader` 和 `WorkSheetParser.parse_cell`：一次原生加载，直接在已有 OOXML 扫描中解码公式缓存，不再为缓存建立第二份工作簿或重复执行公式扫描。两者属于该版本内部 API，升级须通过日期历元、共享/数组公式、合并覆盖及缓存类型回归。样式键按原生样式元组复用，完整事实读取不再构造随后丢弃的逐格视觉对象。兼容 `workbook.json` 按记录生成投影，经标准库 JSON 编码器写出，保留原字段、顺序、非有限值拒绝及 `fsync` 后原子替换。

分页复用现役 `LRUTTLCache`，只保留已经验证的账号、租户、Mod、会话及原件摘要对应的临时压缩索引；宿主在每次文件授权后绑定作用域，工具参数不能设置它。每页仍重验当前权限、上传收据及实际文件 SHA256，缓存键同时绑定格式、解析版本和资源预算。复用现有 Python 运行时的 [json](https://docs.python.org/3.11/library/json.html)、[array](https://docs.python.org/3.11/library/array.html)、[bisect](https://docs.python.org/3.11/library/bisect.html) 与 [zlib](https://docs.python.org/3.11/library/zlib.html)（Python 封装 PSF-2.0；底层 zlib 使用 zlib 许可），没有新增依赖或持久化事实库。最多缓存两份索引，每份连同 Python 索引对象及压缩块不超过 64 MiB；120 秒 TTL 由现有缓存惰性淘汰，不承诺定时物理擦除。无可信绑定或索引超预算时仍从完整原件回读。每块最多 128 个单元格且解压不超过 128 KiB，范围查询先查行坐标、扫描相关紧凑列坐标计数，只解压实际返回页；40,000 字节预算约束返回的 cells/sheets 数组，外层元数据另计。返回对象不与缓存共享，源文件和授权状态变化不能沿用旧缓存。

同一 Excel `read(view=cells)` 可用原生 `value_match={value_type,value_state,value}` 和 `style_id` 精确定位，二者与坐标范围取交集；必须指定原件 SHA，续页游标同时绑定完整筛选和当前授权作用域。零、False、空字符串、空白和未知状态分别匹配，公式原文不与缓存混合，返回完整原生事实及精确回读位置。值/样式倒排复用上述紧凑位置数组，全部字典键和数组纳入同一 64 MiB 预算；先保留完整坐标/压缩缓存，再尝试可选倒排。高基数倒排超预算时只逐块扫描已有缓存，不丢事实或使普通分页重新解析。此过滤合同仅适用于 Excel，其他格式明确拒绝而非忽略条件。

结构候选继续使用固定 openpyxl 3.1.5 的原生边框、填充和合并属性，按实际单元格生成边框包围、填充连续及占用区间候选；原生 Table、命名区域与未决区域同时保留。现有 Segmenter 和 AI-first 结构索引共用同一候选实现，无分隔相邻表、两列、远处表头和无表头区域进入实际模型导航。候选摘要最多返回 80 项并保留总数、截断状态及原范围回读位置；候选不等于确认表边界。已评估 [NetworkX 3.6.1](https://github.com/networkx/networkx/tree/networkx-3.6.1)（BSD-3-Clause）通用图模型，本场景沿固定解析器的稀疏坐标与样式区间即可完成事实投影，无需增加图运行库或维护第二套分区器；复杂边界的标注准确率仍需独立留出集验证。既有 fallback 明确标记标题、表头、数据、备注、辅助与未知角色，覆盖统计按原件非空位置集合计算未分配和额外位置；语义分批路径对未读区域保留 unknown，角色计数不作为识别正确率。

非 Excel 的 `excel_analysis.read` 沿同一授权快照提供 `pages/regions/tables/cells` 原生分页；不同格式只暴露实际具有的结构，Word 不生成虚构渲染页，JSON/XML 节点保留 Pointer/原生路径。表清单只返回元数据与 cell 数，具体值按稳定 table/fact ID 和原件 SHA 回读。续页游标绑定解析版本、当前授权作用域及筛选位置；每次读取均重新核验账号、租户、会话和文件收据。每页完整响应不超过 40,000 字节、最多 1,000 项，扫描上限 200,000 项；单项过大、结构预算耗尽或后端缺失明确拒绝，扫描 PDF、未执行动态 HTML 继续保留 partial。正式注册入口沿现有允许的上传/原任务产物类型接入，HTML/XML 原生解析测试不扩大上传白名单。

原生表的 `read/query/aggregate/statistics` 要求明确 table ID 与原件 SHA，列名 `c1/c2` 对应原生列坐标，不猜表头或传播合并值。查询与统计先处理完整选定范围，再对结果分页；矩形物化不超过 200,000 格、最多 1,000 列。复用现役安全表达式与聚合器、[pandas](https://github.com/pandas-dev/pandas)（BSD-3-Clause，`uv.lock` 3.0.3）和 [NumPy](https://github.com/numpy/numpy)（BSD-3-Clause，锁中按 Python 版本选择 2.4.6/2.5.1），不新增计算运行库。文本转数值须显式声明列，非法值、有损转换与计算溢出明确拒绝，原值仍可回读；大整数总计逐值核验，不经浮点转换误判通过。导航与分析身份绑定解析器、计算后端版本及完整选择参数，原行结果保留源坐标，聚合结果保留原表及选定范围。

五个读取员工在原授权快照和当前任务内执行，发布并独立回读持久文件回执后才清理临时工作区；成功、失败与中断均退出临时目录。PDF/PPT/Word 按现有格式合同选定主 JSON，连同文字、原备注、PNG/JPEG 及图片索引发布，固定媒体字段改写为持久 URI；不扫描任意正文字符串。媒体须为本次工作区内的真实文件，发布前检查路径、符号链接、格式、最多 256 文件与现有 32 MiB 总预算；未支持的媒体明确拒绝。回执绑定认证账号、租户和原任务，带调用身份时同时核对 step/node/call/参数摘要；缺身份、部分身份或篡改回执拒绝。SDK 与注册入口共用该链路，后续工具通过原产物 URI 继续读取，不依赖已清理的私有临时路径；这不等于长解析已有按页持久断点或强杀后的自动恢复。

PDF/PPT 全量读取不再隐式将图片、正文或备注发送给模型；保留本地原生结果，未执行的图像语义与备注生成明确报告 blocked/partial。文件读取权限、模型配额与 vision 开关不等于逐文件内容外发授权。模板图片增强等其他现役入口尚未完成该授权资格验证，不据此宣称所有外发边界已经验收。

单据解析、ELT 和模板 OCR 文字读取各自持有中间工作簿的临时目录，消费与来源补全后清理，失败和异常同样释放；返回来源仍指原上传及其 SHA/页号/位置，不暴露已删除的中间文件。公开 OCR 转换接口成功返回的文件继续由调用者持有，只有自动创建且保存失败的半成品由转换器清理。页间协作取消和持久按页恢复仍未完成，不能以目录清理或结果分页游标代替。

群聊 Office 读取复用原任务准入、SQL 仓储与回执恢复，以原群组和工单组成幂等请求键，由任务服务创建真实 run/step/call；原账号、租户、会话与 Mod 作用域贯穿转换和持久回读。管理员入口继续导出同一实现，未新增执行器或账本；输入或授权范围变化拒绝复用，取消及结果未知不重复执行。Excel 生成员将运行时 JSON 占位与真实结构化表格区分，普通请求沿现役文字转换路径生成，原表格 JSON 与嵌套工作簿兼容保留。

ELT 多表投影保留每张表的源列和表头别名，别名冲突不覆盖另一原列；完整逐行客户/产品字段走已有通用解析，混合字段不完整的表显式要求复核，不能只导入可识别的部分。两层表头、零值、布尔值及未映射列的原件来源在批准、SQL 写入、独立回读和回滚后保留。业务写入与独立核验使用同一完整复合键提议；缺失键列时沿现有来源身份回退，不把部分键误当成完整业务键。固定模型回答的回归不代表真实模型跨表映射已通过留出集。

工作簿 QC 复用上述 openpyxl 原生类型、样式和结构 API，独立重开原模板及真实产物，按插行后的原坐标和批准字段检查全部已存在单元格与新增单元格。未批准的值、类型、公式、富文本、样式空白、批注、链接和工作表/合并变更均纳入核验；批准写值不同时授权改样式。原生行列尺寸、隐藏/分组及行列样式独立核对，批准行高只改变准确目标的高度，冻结/拆分窗格按原件及批准操作核对完整属性。公式核验遍历实际稀疏单元格，远坐标不会触发整片空矩阵扫描。宿主除核对产物摘要，还要求 QC 返回实际执行原件保留检查的证据；生产者报告成功不能代替独立核验。此链路不执行公式重算，原考试数值和真实 LibreOffice/Excel 资格仍须另验。

写入员保留原生零宽列，独立 QC 核对打印机配置关系及不透明配置字节摘要。固定 openpyxl 会丢弃该打印配置关联，因此含此能力的原件在创建或替换输出前明确返回 unsupported；无法完整解析的工作表关系同样拒绝，不把库的默认值替换当作允许变更。公开税票样本验证了此边界，另外四份公开/仿 ERP 模板可正常保存并通过 QC；公开样本不代表客户原件验收。

读取包 `csv/excel/pdf/ppt/word-full-read-employee` 源码版本为 1.1.0，`excel-generate-employee`、`excel-qc-employee` 与 `excel-template-write-employee` 为 1.0.1，顶层与员工身份版本一致。实际新制品继续由原 Mod 发布流程构建、签名和登记；现有商店旧版本的摘要与文件名不因源码版本变化而改写。

#### 原生读取性能对照（2026-11-27）

基线为 `f1801d1be5a3c110dba9835f141ff867b92bab35`，下表优化版冻结于 #3695 的 `032bfa3613`。共享 Linux worker、Python 3.12.14、openpyxl 3.1.5；每种模式分别启动进程，串行各测一次，本地文件系统已预热。下表是 100001 条记录加表头、3 列、300006 个实际单元格的合成工作簿；原件 2,032,380 字节，SHA256 `8c24cd64bd61079840d6031cddfb86232824bb2a093edaf5125ba450b1e1e9dc`。

| 操作 | 基线耗时 | 优化后耗时 | 进程峰值 RSS：基线 → 优化后 |
|---|---:|---:|---:|
| 完整原生事实读取 | 15.534 秒 | 11.823 秒 | 529.84 → 507.65 MiB |
| 连续三页，每页 64 格、各低于 40 KB | 52.662 秒 | 14.956 秒 | 593.75 → 578.22 MiB |
| 完整兼容 JSON 转换、写盘及原子发布 | 28.950 秒 | 15.459 秒 | 576.17 → 523.44 MiB |

候选首个分页请求为 14.951 秒，其中索引构建 2.490 秒；后两页为 3.110 / 2.769 毫秒，全批原生解析由三次变为一次。分页测量经过实际 `_native_workbook_page`，每页重新读取并摘要校验文件，显式模拟已验证作用域；不包含外层登录/数据库授权、上传收据校验及临时快照创建，不能据此承诺用户端毫秒延迟。索引驻留 25,757,721 字节（24.56 MiB），不等同整个进程内存；首次仍完整解析，范围计数、并发锁和文件读取成本仍存在。本轮七个优化生产文件的实测冻结版与提交版仅差分页索引四处 `array[int]` 类型注解；没有用单次样本推算生产吞吐或百分位延迟。

全量原生事实在固定 `benchmark:synthetic-regression` 作用域下的 canonical SHA256 一致：`92a29c19b0b312bde80c32e4ed0e9558aac15db3803b573cd0270a347f23803d`。两份完整 JSON 均为 287,145,411 字节，SHA256 `c6648823df6ca784c7853a5b5c55574199202bf65f4932ad978db357bf6557c6`；独立重开逐格核对原生、兼容单元格及全部行投影。另用含 `XFD1048576`、veryHidden 表、零/False 与无缓存公式的六格原件验证，原件 SHA256 `857fa5d049a7d96a88a4451e3c9c6c0ccbf62aa542216c2c647a07114a4022af`，两版输出 SHA256 同为 `46bcf2176869396030cf758c572e14316d307bee607109a2bcd19e032c8abe76`。两样本所有实测页经独立重算授权作用域及派生位置 ID 后，全字段和游标一致；真实工具入口另测逐页鉴权、会话隔离、撤权、过期、字节篡改及伪造参数拒绝。合成样本不代替客户原件验收。

实际消费者为 ELT 解析、Excel/CSV/Word/PPT/PDF 员工、Office 解析、Agent 附件/本地文件和 RAG 的既有文档路由；模板与 QC 保留原独立核验链。回滚使用原 Git 版本与原入口合同，不修改历史原件、审批或回执。`verify_tabular_migration_evidence.py` 核对迁移证据身份和完整性；合成格式回归只能证明对应代码路径，不能替代客户原件、原考试、实际公式重算、真实模型/权重留出集、正式部署或客户签收。

新增值/样式倒排在冻结实现 `8e26aa84ea` 上另测同一固定大表：三页耗时 15.493 秒、4.482 毫秒、3.192 毫秒，后续精确筛选与坐标回读仍共用同一次原生解析。高基数倒排确实超预算并清空，完整坐标/压缩索引独立计量为 25,762,470 字节；逐块扫描缓存用 2.753 秒定位 `B100002`，返回事实与精确坐标回读全字段相等，原件 SHA 前后不变。子进程 `getrusage` 与父进程 `RUSAGE_CHILDREN` 报告峰值 565,940 KiB；外部 `/proc` 采样未取得有效峰值，不用其零值宣称内存为零或硬限制有效。这是本地宿主绑定下的单次合成测量，不替代正式上传鉴权、并发、OCR 或用户端延迟验收。

Webhook 接收方对每个业务分片须返回 HTTP 200/201 的 JSON 提交回执，原样携带 `run_id`、`chunk_index`、`idempotency_key`，并返回 `executed_rows` 与该分片行数相同、`committed: true`。202、204、明确失败、无回执或身份/行数不符进入待核对，不根据响应猜测完成或再次发送。回执的 `business_verified: false` 明确表示接收方自报提交尚不等于其业务数据库已独立对账；空分片连接测试只证明连通性。文件回读亦只证明产物字节与批准内容一致，`formulas_recalculated: false` 不冒充公式重算，客户原件 B31 对账与实际部署验收仍需另取证据。

生产稳定性继续使用既有 Prometheus / Grafana 与原发布流程，组件固定如下：

| 路径 | 固定来源与许可 | 产品适配与验收边界 |
|---|---|---|
| SLO 采集与告警 | [Prometheus 3.14.0](https://github.com/prometheus/prometheus/tree/v3.14.0)（Apache-2.0）；现有锁中的 [Tenacity 9.1.4](https://github.com/jd/tenacity/tree/9.1.4)（Apache-2.0）、[filelock 4.2.4](https://github.com/tox-dev/py-filelock/tree/4.2.4)（MIT） | promtool 执行真实规则；安全 GET 有界重试、证据跨进程互斥追加。按固定目标、实际采样数、完整指标和摘要核对；正式 90 天 / 99% 覆盖与近期 7 天观察保持原要求。 |
| 压力与网络故障验收 | [k6 0.54.0](https://github.com/grafana/k6/tree/v0.54.0)（AGPL-3.0，沿用现有性能流水线版本）、[Toxiproxy 2.12.0](https://github.com/Shopify/toxiproxy/tree/v2.12.0)（MIT） | CI 校验官方二进制摘要；真实 TCP 故障接入原执行器和 SQLite 幂等账本，k6 独立回读同一持久轮次。缺工具、版本不符、未知结果和未完成时长均不能通过。 |
| Agent 状态随机回归 | [Hypothesis 6.170.17](https://github.com/HypothesisWorks/hypothesis/tree/hypothesis-python-6.170.17)（MPL-2.0，开发依赖精确锁定） | 复用 `RuleBasedStateMachine` 生成操作序列与缩减失败案例；生产 SQL 队列、控制命令与任务账本执行实际状态变化。测试入口只编排已有 pytest 场景和证据核验，不增加 Agent Runtime。 |
| 在线备份与发布恢复 | [SQLite 在线备份 API](https://www.sqlite.org/backup.html)（Public Domain），经现有 Python 标准库 `sqlite3` 调用；原生 systemd / 原子文件替换沿用部署宿主版本 | 备份包含已提交 WAL 并检查完整性。候选发布核对原归档摘要、运行 SHA 和发布身份，失败恢复旧指针及服务；产品版本、授权和数据库模式边界由既有发布清单决定。 |

遥测队列有界，退出时由 SDK 排空并关闭 exporter；短暂导出失败不永久关闭后续批次。本地查询逐行读取并只保留所需最新记录，持续运行时按日清理过期数据。遥测仍是观察数据，不能替代业务账本；强制结束进程、磁盘故障或队列溢出不承诺零丢失。网络故障与备份回归证明限定代码路径；真实生产 90 天、7 天 staging 压测及 Windows/macOS 安装恢复须提供对应原始证据，短时本地回归不能代替。

工作组10统一入口（从 `FHD/` 执行）：

```bash
# 跨模块定向回归：审批、原回执、恢复、核验与交付；不需要模型凭据或 Toxiproxy。
python scripts/dev/run_agent_fault_regression.py --contracts-only
# PR 工程回归；须安装上表固定版本 Toxiproxy，可用 TOXIPROXY_SERVER_BIN 指定路径。
python scripts/dev/run_agent_fault_regression.py --faults-only
# 完整 WG10 验收：同时重验已有真实模型流水线的原始报告和全部三轮 JSONL。
python scripts/dev/run_agent_fault_regression.py --model-reports test_reports
```

`faults-junit.xml` 与 `wg10.json` 记录当前 SHA、源码是否修改、依赖版本和逐项结果。缺用例、skip/xfail、失败、未生成报告均不算通过；`--faults-only` 成功只表示 J01–J09 与 C01–C03 工程场景通过，`wg10_accepted` 仍为 false。完整验收复用 `verify_task_benchmark_evidence.py`，拒绝旧 SHA、脏源码、缺失或改动的原始回执、规则兜底和观察模式；J10 沿用现有 13×3 留出集及 0.4 门槛，不冒充工作组11的 99% / 长周期目标。

跨模块矩阵继续由同一入口维护：C01 核对审批、任务与执行队列的事务，以及 HTTP 消费者看到的原业务和文件身份；C02 在提交前、提交后丢确认、恢复排队等断点核对原回执与业务不重复；C03 核对独立核验、撤权、租约和交付边界。复用 pytest、SQLAlchemy、原生子进程与已有外部服务替身，不增加故障运行时。模型替身和合成工作簿只证明这些生产代码的工程契约。

`--contracts-only` 的成功字段是 `contracts_passed`；`faults_passed` 与 `wg10_accepted` 始终为 false。报告的 `matrix_sources` 列出实际选择的测试入口，原生 collection 与 JUnit 逐个参数实例匹配。完整和 `--faults-only` 模式也包含 C01–C03。对应 CI 只按这些模块及其依赖的路径触发，始终保留诊断制品；真实模型、PostgreSQL、真机与长周期验收仍须各自原始证据。

| 项目 | 固定回归入口与真实边界 |
|---|---|
| J01–J02 | 模型网关真实响应头/响应体超时、SSE 断流；Toxiproxy 超时、断连与延迟。合成服务端沿真实 TCP、SQL 和 LangGraph 检查点执行，不算真实模型验收。 |
| J03–J06 | 随机种子决定持久化后终止点、原生检查点恢复、真实 SQLite 写锁、E23/E24 提交后回执丢失、四个进程并发接管；保留成功步骤、原业务行与唯一有效租约。 |
| J07–J08 | Hypothesis 30 组、每组最多 40 步；取消前后的 CAS/整条保存与迟到状态交错。生成序列不计作独立业务验收轮次。 |
| J09 | 保留原运行仓储、对话中断、核验、队列、交付回执与重启清扫回归；包括 #3682 等待子任务父任务被清扫，以及取消后迟到保存丢失控制指令。 |
| J10 | 既有 `task-holdout-real-model.yml` 在受保护 main 推送时自动执行。原账号、模型授权、运行资格、完整三轮回执及独立业务核验均必需；缺证据为 BLOCKED。 |

对话执行卡复用同一套 Trace 组件展示规划、附件读取、工具节点、确认和回执。规划占用状态栏，步骤数来自真实工具事件或运行回执。ELT 进度直接读取已持久化的阶段数据；流结束且缺少工具回执时显示“待核对”。正文和执行进度独立更新。

员工办公室遵循 `config/duty_roster.json` 的企业四部门和管理六部门，安装包显式 `enterprise_layer` 优先，部门 ID 与原成员关系保持一致。当前任务和多员工步骤由服务端投影身份、步骤状态及待核对回执；断流保留上次结果并标为过期，慢请求不覆盖较新事件，账号切换丢弃旧响应。派发、审批、暂停、恢复、取消和结果查看沿用原 API；托管开关只控制自动接单。完成数只统计当前可见服务端任务并按任务 ID 去重；地图动画不产生任务、交接或完成回执。

执行链统一传递 `trace_id/span_id/parent_span_id`，保留独立 `request_id/task_id/run_id/call_id/attempt`。HTTP/SSE、后台恢复、工具子进程、结构化日志和模型 OTLP 使用原关联；历史回放不重新生成 ID。Xiaox Responses 沿原绑定账本的父 Trace 输出真实 OTel span，并在原 `model_requests` 保存观测；`final=false` 为在途快照，`final=true` 标明同一请求组的最终观测，不改计费、控制或业务回执。复用锁定的 HTTPX `0.28.1` / HTTPcore trace 扩展测量准入、连接、发送、等待响应和读取；网络与服务端工作混合的等待不冒称纯推理，缺少供应商证据的 `remote_queue_ms/inference_ms` 保持 `null`。

`duration_ms` 使用单调时钟，`run.observed` 的 `duration_scope=active` 累计规划和执行段，审批等待不计入。工具总耗时保留原指标，`xcagi_tool_duration_ms` 以宿主能力注册表内的工具名和结果分类；动态工具只在有权限的 Trace 查看精确身份，避免无限指标标签。正式 `/metrics` 聚合默认和既有 Agent registry；原 Grafana `fhd-performance` 面板单独选择 production/staging 抓取任务。成功率为已观测的 `completed/(completed+failed+cancelled+rejected)`，等待、blocked、unknown 单列，无样本保持未知。它是运行监控，不是全队列完成率或真实模型验收分数。

`run.state_changed` 与原任务同事务保存 `from_status/to_status`、原因事件引用、序号和保存进程的来源 SHA；未提供原因的旧写入显式 `reason_not_recorded`，不从异常正文猜测。仓储并发保护和业务核验先决定实际状态，再记录转换；失败 CAS、回滚与重复保存不制造持久审计，保存点撤销不会吞掉外层已提交终态指标。执行事件、持久化事件和观察器各自记录观测到的构建/提交身份，不能相互追认历史版本，也不证明未提交工作树的内容。观测失败只留下安全告警，不触发业务重试。

工作组09 的诊断观察随原 dispatcher 生命周期启停，以独立线程每30秒开始读取原 SQL 任务/队列；未完成且有进展的扫描每1秒继续有界批次，按现有期限、租约及结构化故障判断架构层；超时只表示疑似卡住，合法审批、子回执和核验等待单独处理。完整扫描结束才更新故障快照和新鲜度，未完成扫描不伪装实时数据。故障候选复用既有工单 SSOT 的持久去重与文件锁，在原不可变创建事件中保存脱敏引用及 `diagnostic_classification` 快照；校验协议与摘要后，可用原分类器复演当时结论，原任务后续变化不影响复演。快照不保存原始提示词、参数或业务输出，原 payload 摘要仅为引用；诊断复演不是业务重放，缺失历史来源保持未知。观察器不认领任务、不改业务状态、不重发动作、不直接外发 GitHub 修复。所有这些薄适配复用上述 OpenTelemetry、Prometheus、SQLAlchemy 和原工单协议；通用监控组件不能替代产品租户、回执和生命周期事实，未增加竞争性 Runtime。


AIOPEN、Workflow、员工与小 C 的可执行能力统一投影现有 `ToolActionSpecV2`，内置动作仍在 `risk_actions.registry.json` 定义，MCP 动态动作沿用现有注册器；重复身份直接拒绝。FastAPI OpenAPI 只提供非执行 HTTP 资源和字段元数据。目录检索复用已锁定依赖 [scikit-learn](https://github.com/scikit-learn/scikit-learn)（BSD-3-Clause）的 TF-IDF 向量化与余弦相似度，语义 overlay 由已有 PyYAML（MIT）读取，不改变契约授权。MCP 协议层沿用官方 Python SDK（`mcp==2.3.0`，MIT）同一生态的 JSON-RPC 约定，未替换现有传输实现。

统一执行继续复用已有 LangGraph、SQLAlchemy 任务仓储、审批工作台和工具幂等账本。产品胶水只负责有效账号/租户/Mod/凭据绑定、同一能力契约投影、原任务回执和独立业务读回，不增加第二个调度器、权限引擎或企业数据存储。客来来适配使用已有 HTTPX 0.28.1 固定本机连接，供应方 gitlink 保留已整合的 `d680714fae8917f692e261c67856e5d266cafb05`，包含原 PR #2 后续修复；已受理不等于送达，核验必须读取原消息与回执。实现、回归入口与尚未取得的供应方/部署证据见 [流程 SSOT §2.4](docs/architecture/PROCESS_FLOW_SSOT.md#24-能力契约与调用方迁移t03t12)。

桌面语音沿用 [HTTPX 0.28.1](https://github.com/encode/httpx/tree/0.28.1)（BSD-3-Clause）和 websockets 16.1（BSD-3-Clause），由 XCAGI 绑定配置的出站地址。通话断句使用 [Pipecat Smart Turn v3.2 CPU](https://huggingface.co/pipecat-ai/smart-turn-v3/commit/f766f81d3cfdf7737ac64aad813d91bbfd56bf93)（BSD-2-Clause），桌面后端构建校验并打包固定权重。

扫描件与图片兜底复用 [RapidOCR](https://github.com/RapidAI/RapidOCR) `rapidocr-onnxruntime` `1.4.4`（Apache-2.0，ONNX，无 torch）：仅在 pdfplumber 提取不到文本的页面渲染后识别，`XCAGI_PDF_OCR=off` 可关闭，默认最多处理 30 个空页；同时支持直接导入 png/jpg/webp/bmp 图片。文本版 PDF 仍走 pdfplumber 的文本与表格。

ELT 图片表格候选复用 [PaddleOCR PP-StructureV3](https://github.com/PaddlePaddle/PaddleOCR)（Apache-2.0；模型许可须另验）。默认离线初始化要求 `FHD_ETL_TABLE_STRUCTURE_MODEL_MANIFEST`，JSON 包含 `paddleocr_version` 与 `models`（键为 `table_structure_ocr._MODEL_ENV` 的模型参数名，每项含来源 `source` 和目录 `sha256`）。目录摘要为排序后相对路径及各文件 SHA256 二元组的紧凑 UTF-8 JSON 再取 SHA256；缺少任何目录、版本不符或摘要不符时不启用结构模型。只有运维显式设置 `FHD_ETL_TABLE_STRUCTURE_ALLOW_DOWNLOAD=1` 才允许供应方下载模型，不属于已验收离线配置。实际 PaddleOCR/PaddleX/权重版本仍须按部署资格锁定。RapidOCR 只提供文本证据，结构降级结果需人工确认；不把候选标为已验证表格。

知识库网页导入复用 [trafilatura](https://github.com/adbar/trafilatura) `2.3.1`（Apache-2.0，纯 Python）提取正文与标题，URL 导入与本地 `.html/.htm` 文件共用同一实现；联网复用锁定的 [urllib3](https://github.com/urllib3/urllib3/tree/2.8.0) `2.8.0`（MIT）连接池，把经全部 DNS 结果校验的数字 IP 作为连接目标，保留原域名的 Host、TLS SNI 与证书校验，不继承环境代理。产品侧只保留 SSRF 防护（拒绝内网/回环/保留地址、逐跳校验重定向、5MB/15s 限制）与租户隔离胶水；真实传输层回归确认路径中的地址不能更改连接目标。`XCAGI_KB_ALLOW_PRIVATE_URLS=1` 仅用于受控内网调试。

知识库对象存储导入复用 [boto3](https://github.com/boto/boto3) `1.44.4`（Apache-2.0）读取 `s3://bucket/key`：产品侧只做 URI 校验、可选桶白名单 `XCAGI_S3_ALLOWED_BUCKETS`、大小上限 `XCAGI_KB_MAX_OBJECT_BYTES`（默认 25MB）与错误归一化；S3 兼容存储用 `XCAGI_S3_ENDPOINT_URL` / `XCAGI_S3_REGION` 指向，凭证沿用标准 AWS 环境。

知识库 Confluence 导入直接调用站点 REST API（`GET /rest/api/content/{id}?expand=body.storage`），产品侧只保留配置校验、5MB/15s 限制与正文抽取；站点用 `XCAGI_CONFLUENCE_BASE_URL` 指定，凭据用 `XCAGI_CONFLUENCE_API_TOKEN`（可选 `XCAGI_CONFLUENCE_EMAIL` 启用 Basic Auth，否则 Bearer Token）。

知识库飞书文档导入调用开放平台 `tenant_access_token` 鉴权与 docx `raw_content` 接口，产品侧只做凭据校验、token 缓存、5MB/15s 限制与纯文本落库；应用凭据用 `XCAGI_FEISHU_APP_ID` / `XCAGI_FEISHU_APP_SECRET`，私有化域名用 `XCAGI_FEISHU_BASE_URL`。

知识库 Notion 导入调用官方 REST API 读取页面标题与块树（递归子块、分页、最多 500 块 / 3 层），扁平化为纯文本；集成 token 用 `XCAGI_NOTION_TOKEN`，自建代理域名用 `XCAGI_NOTION_BASE_URL`。

知识库语雀导入直接调用官方 REST `GET /api/v2/repos/{namespace}/docs/{slug}`（`X-Auth-Token`），正文取 Markdown（缺失时从 `body_html` 抽纯文本）；token 用 `XCAGI_YUQUE_TOKEN`，私有化域名用 `XCAGI_YUQUE_BASE_URL`，文档引用写成 `namespace/repo/doc`。

外部来源入库时记录 `source_kind` / `source_ref`（url、Confluence、飞书、Notion、语雀），`POST /datasets/{dataset_id}/documents/{document_id}/refresh` 可按坐标重新抓取：内容未变不产生新版本，变化则沿用原 source 与分块配置生成下一版本，供 diff / rollback 治理；`POST /datasets/{dataset_id}/documents/refresh` 批量同步当前租户可见来源并返回 changed/unchanged/failed/skipped 汇总；每次刷新记录 `last_source_sync_at`，批量同步传 `max_age_hours` 可只处理超时未同步的来源（返回 `fresh` 计数），适合定时任务反复调用。既有来源 worker 默认自动运行，新鲜度为 24 小时，首次延迟 120 秒，此后每 30 秒处理一个到期来源；原 SQL 授权、每源租约及退避决定是否实际读取。自动刷新仅接受真实受控导入产生、当前原会话与权限仍有效的 SQL 来源证明，旧 metadata 或 API 身份不能自行授权。`XCAGI_KB_AUTO_REFRESH_HOURS` 的显式非正值、空值或无效值关闭该消费者；慢同步调用显示停滞，仍活着的原 worker 不会被重复启动。

知识库语义检索复用 [fastembed](https://github.com/qdrant/fastembed) `0.9.1`（Apache-2.0，ONNX Runtime，不依赖 torch）：`FHD_EMBEDDING_MODE=fastembed` 时默认中文模型 `BAAI/bge-small-zh-v1.5`，精排复用其 `TextCrossEncoder`（默认 `BAAI/bge-reranker-v2-m3-int8`，多语言 int8，约 0.57GB，需显式开启或 `FHD_RERANK_AUTO=1` 在 hash 降级时自动启用）。未安装或未启用时回退到 192 维「中英二元组带符号哈希」向量与词法重排（BM25 中文按字、剔除高频功能字），状态接口会如实报告 `semantic_embedding_available=false`。检索质量用 `scripts/dev/knowledge_retrieval_eval.py` 的 recall@k/MRR 评测，`--multi` 可把语料拆到 3 个知识库验证跨库检索。入库可带 `tags`（≤20 个、每个 ≤32 字），查询与跨库检索支持 `tags` 任一命中过滤（也可用 `metadata_filter` 做同样收窄）。纯文本/外部抓取入库时，同一租户下不同来源的正文完全一致时，入库直接复用已有文档（返回 `duplicate=true`/`duplicate_of`），需要保留副本可传 `allow_duplicate=true`；文件上传仍走指纹幂等。问答默认带低置信拒答：证据覆盖率低于 `XCAGI_KB_MIN_RELEVANCE`（默认 0.1，单次请求可用 `min_relevance` 覆盖）时明确回复「没有找到相关内容」，`--ood` 可验证域外问题拒答率；送入模型的证据默认限制 6000 字（`XCAGI_KB_MAX_CONTEXT_CHARS` 或请求 `max_context_chars` 调整），返回 `context_chars/context_truncated`。`XCAGI_KB_AUTO_QUESTIONS=1` 可在入库时为片段生成检索问题（写入 `metadata.auto_questions`，参与 BM25 与证据覆盖；每片 3 个、单次 20 片可调），默认关闭。检索支持可选的 MMR 多样性重排：查询与跨库检索传 `mmr_lambda`（0–1，0 关闭，也可用 `XCAGI_KB_MMR_LAMBDA` 设服务端默认），按「相关性 − 与已选结果的相似度」挑选片段，避免同一段内容的多份切片占满 top-k；有向量用余弦、hash 降级用查询词 Jaccard，`--diversity 0.7` 可对照评测。检索模式用 `retrieval_mode` 选择 `hybrid`（默认，向量 + BM25 + RRF）/ `vector`（仅语义）/ `keyword`（仅关键词，适合精确编号与型号），单库查询、跨库检索与问答都支持，`--mode` 可对照评测；混合模式还可用 `vector_weight` / `keyword_weight`（0–10，默认 1:1）调两路 RRF 权重。本语料 hash 下 keyword-only 0.8696/1.0/1.0、MRR 0.9348，BM25S 修复后默认混合 0.8551/0.9710/1.0、MRR 0.9147（69 题 hash 小语料，不代表生产语义验收）。需要整章证据时传 `expand_section=true`：命中块扩展为同一 Markdown 章节的完整正文（默认 4000 字预算、从命中块向两侧扩，不跨文档/版本/章节，结果标 `metadata.context_mode="section"`），即成熟的 small-to-big 检索。知识库问答框下方可直接切换「模式 / 整章扩展 / 多样性」，默认混合、关闭、关闭。PDF 表格入库会保留 `[table N]` 标记的 Markdown 表格，查询命中表格附近时结果附带 `metadata.table_context`（完整表头与各行，4000 字上限）。状态接口返回 `source_sync`（可刷新文档数、从未同步数、最近同步时间），检索质量由 `tests/test_application/test_knowledge_retrieval_baseline.py` 在 CI 中锁定基线。问答另提供 SSE 流式端点 `POST /datasets/{dataset_id}/query/stream`（`meta` / `delta` / `done` 事件，无平台模型时回退确定性答案），前端默认使用流式、失败自动回退普通查询；问答框下的「跨库」开关（存在多个知识空间时显示）改为调用 `POST /datasets/multi-query` 一次检索全部可见库。答案可点「有帮助 / 没帮助」提交反馈（`POST /datasets/{dataset_id}/feedback`，按租户隔离，`GET .../feedback` 汇总满意度），反馈独立存于 `dataset_feedback.json`，不触碰查询快照。术语表（同义词）用 `PUT /datasets/{dataset_id}/synonyms` 维护（`{退款: [退货, 退钱]}`），查询命中口语词时自动追加语料写法参与召回，前端问答「术语」按钮可编辑。未命中问题会记入知识缺口（`GET/DELETE /datasets/{dataset_id}/query-gaps`，同问题合并计数、租户隔离），前端空召回时可直接查看与清空。问答引用带 `document_id`/`char_range`，召回面板证据行可点「原文」直接打开该文档分块。知识空间可整体导出为 JSON（`GET /datasets/{id}/export`，含文档/分块/术语，已剔除内部向量字段）并导入恢复（`POST .../import`，需写权限、非空需 `overwrite=true`、强制操作者租户），前端工具栏提供导出/导入按钮。外部只读访问用数据集 API Key：`POST /datasets/{id}/api-keys` 生成（明文只显示一次、仅存哈希、可回收），外部调用 `POST /api/knowledge/v1/public/query` 携带 `X-KB-Key`，密钥绑定单一数据集与创建者租户并按 ACL 过滤。查询结果 `metadata.highlights` 给出命中词区间，前端召回证据行高亮显示。问答对（FAQ）用 `GET/PUT/DELETE /datasets/{dataset_id}/qa-pairs` 维护：`PUT` 接受 `{question, answer}` 列表或「问题,答案」CSV/TSV 文本（默认覆盖当前租户、`replace=false` 追加，按问题+答案去重，单库 2000 对），问答对随数据集持久化并和文档块一起进混合召回与引用（`metadata.type="qa"`），无文档也能直接命中答案；前端问答框的「问答」面板可粘贴导入并预览。

AIOPEN 虚拟光标的蓝色星尘拖尾复用 [cursor-effects](https://github.com/tholman/cursor-effects) `1.0.18`（MIT，已锁定版本）的 `fairyDustCursor`，通过合成 `mousemove/mousedown` 驱动；光标本体、方向倾斜与点击动效仍由产品侧 CSS/薄胶水控制，库仅在首次操作时懒加载。
模板库前端采用 [VueFinder](https://github.com/n1crack/vuefinder) `4.8.0`（MIT，已锁定版本）作为文件管理页面；文档预览沿用 `@vue-office/docx` `^1.6.3` 与 `@vue-office/pptx` `^1.0.1`。业务数据、权限与审批仍由宿主承担，组件仅做只读浏览与交互。

智能生态「AI 市场」复用锁文件中的 [Element Plus 2.14.8](https://github.com/element-plus/element-plus/tree/2.14.8)（MIT）分段选择器呈现「模块 / 员工」。分类复用现有目录身份与 `catalogStoreCollection`，业务模块和员工均沿用原有查询、安装、卸载、更新及授权流程；产品侧只补充分类、路由和界面衔接，无需新增市场引擎或依赖。

前端测试的原生 Canvas 后端复用 [@napi-rs/canvas](https://github.com/Brooooooklyn/canvas) `1.0.13`（MIT，仅开发依赖），满足已锁定 jsdom `31.0.1` 的可选 peer 要求；像素回归使用真实绘制结果，依赖及平台二进制均由锁文件安装，不依赖宿主共享模块。

## AI 浏览器执行（可选）

浏览器自动化复用 [Microsoft Playwright MCP](https://github.com/microsoft/playwright-mcp) `@playwright/mcp==0.0.86`（Apache-2.0）、已锁定的官方 Python MCP SDK `2.3.0`（MIT）与原有 AgentRun / LangGraph。浏览器依赖单独锁在 [browser_mcp_deps](scripts/autonomy/runtime_tools/browser_mcp_deps/package.json)，保持官方发行包的 Playwright `1.66.0-alpha-2026-11-18` 精确依赖及 integrity；这是官方 MCP 包的依赖选择，不把 alpha 浏览器引擎描述成稳定版，也不更改前端 Playwright 版本。

浏览器动作由同一个固定 Codex 会话选择，经原工具桥与 Playwright MCP 执行，使用原任务的预算、模型调用记录、工具契约、逐步审批、租户权限与检查点；旧 `planner_llm_gateway` 和浏览器专用模型循环已删除。产品适配只补任务身份、原执行器进程生命周期和观察证据；纯动作策略与决策/页面证据契约分别位于 `domain/autonomy/browser_policy.py`、`browser_evidence.py`，本地服务信任与执行图入口合同留在原 MCP registry。已调研 [Browser Use](https://github.com/browser-use/browser-use)（MIT）与 [Stagehand](https://github.com/browserbase/stagehand)（MIT）；它们带有另外的 Agent / 模型控制面，本实现直接使用 Playwright MCP 的浏览器能力，保留仓库已存在的执行控制面。AIOPEN 的宿主 DOM 导航与光标仍负责自身页面；Codex CLI 的编码执行、模型路由与超时能力不等同于这个第三方网页回路。

| 已定位的缺口 | 当前代码处理与证据入口 |
|---|---|
| MCP 每调用一次就关闭连接，执行器每步又销毁进程 | 有状态连接与隔离 worker 都按服务器、租户、账号、原 run 复用；普通工具仍用原路径。见 `persistent_sessions.py`、`browser_tool_process.py`。 |
| SDK 2.3 字段变化丢失错误、Schema、分页及结构化结果 | 同时识别新 snake_case 与旧别名；显式结构化 `success=false`、非法成功标记及未完成外层回执不报成功，空的合法 MCP 结果和普通资源正文仍兼容。 |
| 工具发现后只剩必填字段，模型缺少参数类型和枚举 | 原始 JSON Schema 保留至规划、ToolActionSpec 与执行前校验。 |
| 模型预先猜测页面目标，静态计划执行完就宣称完成 | 只接受一个导航/快照起始节点；每步重新观察后仅追加一个节点，仍由原 LangGraph 执行。 |
| 外部动作绕过原权限或复用旧审批 | 工具继续走真实 actor、Mod、allowlist、审批凭据与幂等回执；每个新写动作重新绑定自己的 step。 |
| 页面文字或模型回复被当作成功凭证 | 必须实际等待指定文字，再获取同代会话的新内联快照；拒绝仅出现在工具代码回显中的文字及操作前已存在的静态文字。最终只证明指定页面文字已读回。 |
| 超时、断连、重启后可能重做未知写操作 | 输出持久化 session generation；旧进程/会话丢失、身份或配置变化时明确阻断，未知写结果须核对，不能自动创建新浏览器继续。 |
| 取消可打断 SDK 的受保护清理 | 会话 owner 与 deadline 使用官方 SDK 同体系的 AnyIO 取消域；真实 stdio 回归同时检查进程退出与 transport 关闭，不忽略资源告警。 |
| 模型凭据随 worker 请求进入临时文件 | 请求通过有大小、deadline 与清理边界的匿名 Pipe 传输；模型 scope 与任务输入不写入请求文件。 |
| 无界循环和等待任务占用资源 | 最多 12 次模型决策、32 个步骤，原始 300 秒调度期限不因续跑重置；每步仍受原执行 deadline 约束，终态主动回收，空闲会话默认 300 秒回收。 |
| 目标审核把观察起始节点误判成遗漏后续任务 | 仅对本地配置认可的合法入口补充浏览器控制合同，独立模型仍须审核完整目标、约束和可验证范围；普通计划不获得该合同。后续决策保留原任务内已持久化的用户澄清答案，用户更正优先于原请求，提问文字本身不构成授权。 |
| 原隔离内存上限无法启动现代 V8 | 浏览器单独设置虚拟地址上限并采样整个子进程树 RSS，超限回收；保留原 CPU、文件描述符和进程树清理。 |
| 只有受控 transport 测试，没有真实浏览器验收入口 | CI `Browser Agent real MCP integration` 安装精确 runtime 与 Chromium，经真实隔离执行器验证跨步页面、任务隔离、审批消费、单次提交、读回失败和会话丢失。测试代码存在不等于该提交的 CI 已通过。 |
| Codex 的 CLI、验证或发布失败被文字结果标记完成 | 原同步、派发回退与流式调用保留阶段失败、部分输出和已启动事实；验证失败不提交，失败工作区保留供核对，持久工作区有改动或状态未知时停止。历史消息读取不再重放明确的失败回执；已接收任务不等于执行成功。 |

启用前按 [QUICK_START](docs/QUICK_START.md) 安装现有服务端依赖，并在 `FHD/` 中安装独立浏览器 runtime（Node 20 以上）：

```bash
npm --prefix scripts/autonomy/runtime_tools/browser_mcp_deps ci --ignore-scripts
cd scripts/autonomy/runtime_tools/browser_mcp_deps
npx --no-install playwright install --with-deps chromium
```

从 [mcp_browser.example.json](resources/config/mcp_browser.example.json) 创建本机私有配置，把 `args[0]` 改为安装后 `@playwright/mcp/cli.js` 的绝对路径，设置 `XCAGI_MCP_SERVERS_FILE` 指向该文件，再启动原后端。配置不存在或 `XCAGI_MCP_ENABLED=0` 时不启用。`--isolated` 不复用个人浏览器 profile；本地 `browser: true` 与 `session_mode: persistent` 才会启用观察回路，远端名称或注解不能自行开启。明确写出原任务目标和可读回的页面完成条件，初始规划只含 `mcp__browser.browser_navigate` 或 `browser_snapshot`。

浏览器动作仅开放导航、快照、点击、填写、选择、按键、等待、标签页、返回和截图；最终执行边界也检查相同策略。导航只接受不含凭据的 HTTP(S) 地址，禁止直接执行 JS、安装代码、上传本地文件和指定本地输出路径。非白名单动作、登录、验证码或模型不可用进入原澄清/等待流程；等待不会替用户完成登录。需要人工操作时必须在可见桌面配置同一浏览器实例，默认 headless 模式没有远程接管 UI。

`session_idle_seconds` 默认 300，`max_sessions` 默认 8（每服务最多 32），另有 worker 总量上限。浏览器虚拟地址配置为 `XCAGI_BROWSER_ADDRESS_MB`（默认 1.5 TiB，仅为 V8 地址预留，非物理内存配额）；`XCAGI_BROWSER_MEMORY_MB` 默认 4096 MiB，由生命周期监测器采样 RSS 并回收超限进程树，不等同于内核 cgroup 的无超调硬限制。`XCAGI_TOOL_CPU_SECONDS` 默认 60，长寿 worker 不为每步重置 CPU 额度。300 秒为调度期限，已开始的单次模型/工具调用仍使用原调用超时，期限后不再发起新动作。

Computer、原生浏览器、AIOPEN 与持久 MCP 已在本轮集成候选中适配原执行器和独立核验；固定来源见[流程 SSOT §9.3](docs/architecture/PROCESS_FLOW_SSOT.md#93-候选身份快照与整合约束)。两个直接浏览器共用目标、定位和快照政策，MCP 会话生命周期仍独立保留；源码接入不代表 main 合入、真实业务验收或发布。

| 剩余缺口 | 已有资源、候选组件与当前边界 |
|---|---|
| AIOPEN 内部 Agent 到宿主屏幕的可信桥接 | workflow router 已接入 [#3434](https://github.com/42433422/XCMAX/pull/3434) 的短效单动作桥，按原 actor / tenant / screen、审批及后续核验绑定请求，再访问持屏宿主 HTTP 入口。宿主 WebSocket 池不会自动进入工具子进程；多 worker 的部署和真实屏幕归属仍须验收。 |
| 按租户约束网络目标与页面隐私 | 两个直接浏览器已共用 origin 约束、字段脱敏和截图遮罩；这些页面隐私政策尚未接入本持久 MCP 回路。浏览器进程隔离和动作白名单不代替网络出口边界。 |
| 登录、SSO、验证码与人工接管 | 可复用 [Playwright authenticated state](https://playwright.dev/docs/auth) 和 [noVNC](https://github.com/novnc/noVNC)（主体 MPL-2.0）的可见会话接管；尚未接入账号凭据保险库或远程接管 UI，当前沿用澄清等待，默认 headless 不提供人工登录窗口。 |
| 跨宿主恢复浏览器 | 可评估 Playwright 远程连接及 [Steel Browser](https://github.com/steel-dev/steel-browser)（Apache-2.0）的会话设施；Steel 当前仍标 public beta，仅作候选。已有检查点只能恢复任务控制状态，原浏览器丢失后明确停止，不宣称网页状态已恢复。 |
| 授权上传、下载与持久制品 | 直接浏览器已接入 [Playwright download](https://playwright.dev/docs/downloads) 和 #3434 的制品桥，复用原文件归属、哈希与下载接口；持久 MCP 白名单仍不开放本地文件操作，完整上传下载场景须真实验收。 |
| Canvas 与桌面视觉定位 | [#3430](https://github.com/42433422/XCMAX/pull/3430) 的 PyAutoGUI 桌面适配已纳入候选，尚未接入本持久 MCP 回路；像素状态不证明后台业务完成。 |
| 超长页面、混合工具和多个浏览器 | 继续复用原 LangGraph 与 MCP 定位快照能力；当前每次观察最多 24,000 字符，入口仅接受单一浏览器服务的连续任务，不宣称整页覆盖，混合或多浏览器初始计划会被拒绝。 |
| 业务数据库、付款或外发结果核验 | 须复用对应业务服务的独立查询和实际交易回执；本回路终态仅证明指定页面文本已读回。 |
| 生产模型、客户站点和各平台交付 | 复用原模型池、客户测试环境与原发布流水线逐项验收；Linux fixture 不代替真实模型决策质量、客户 SSO、Windows/macOS 安装包或同 SHA 部署证据。 |
| Codex 的完整产品验收与任务凭据隔离 | 继续复用现有 CLI、工作区和 CI；本次验证了失败状态与禁止重放，默认验证仍是已配置命令或 Python 编译，未调用真实 Codex 账户完成产品验收。反馈修复链的 `waiting_credential_isolation` 仍须独立解决，不因普通 CLI 回执修复而解除。 |
| CI 宿主后续升级 | 浏览器专项暂固定为保持 Chromium 沙箱的 `ubuntu-22.04`，避免 24.04 缓存内 Chromium 的 user-namespace/AppArmor 不兼容；该镜像已进入弃用期，须在官方 [2027-04-17 退休](https://github.com/actions/runner-images/issues/14254)前迁移到验证过沙箱兼容的新宿主。 |
### Verification Engine：任务结果独立核验

入口为 [result_verification.py](app/application/agent_orchestrator/result_verification.py)、[verification_readback.py](app/application/agent_orchestrator/verification_readback.py) 和 [verification_recovery.py](app/application/agent_orchestrator/verification_recovery.py)，接入现有 `StepExecution`、AgentRun/ToolCall 账本和 LangGraph。宿主在执行前冻结账号、租户、Mod、任务/步骤/调用、attempt、参数摘要及注册工具契约；先保存原始执行回执，再独立读取事实。核验记录另存，不覆盖执行器原输出；模型或工具自报 `verified=true` 不构成证据。

`failed`、`inconclusive`、`pending` 阻止任务报告成功和自动重放。已完成步骤跳过前仍核对契约、原回执、步骤投影与核验摘要；已有成功回执不能被后续保存改写。重新核验沿用原权限和原调用，只更新读回观察，以原任务 CAS 防止并发覆盖；崩溃后先按权威队列租约收敛为 `unknown/needs_verification`，不因缺少核验结果重新出库、入账或发送。已验证产物从原回执幂等恢复下载投影；只有全部动作原本已完成或跳过时才可终结任务。

持久化任务的 dispatcher 默认分别观察目标核验、原工具核验、经营结果、子任务续跑及聊天交付；每类最多一个存活观察线程，前一类卡住或出错不阻塞其他类别与业务心跳。退避从扫描结束计时，停止后重启不复活旧扫描，仍存活的观察者不会被重复替换。诊断模块导入和扫描同在原诊断线程，导入等待不占住任务领取与心跳，旧导入完成后仍核对停止信号。租约和退避存于原 AgentRun，不建立新队列。后台核验同时检查原队列身份、状态、计数、时间及已释放租约，再与任务 CAS 一起保存观察。仅当全部原步骤已完成或跳过、核验通过、原会话仍有效且没有未结清副作用时，原重试事务才重新核对条件并安排原图完成收尾；不续期授权、不重做未完成步骤。`unknown` 队列和未结清副作用只能更新观察。客来来丢失发送回执时可按原请求 ID 精确读回送达证据，执行未知仍保留，不能据此自动重发或改成成功。

006 异常策略复用现有 [Tenacity 9.1.4](https://github.com/jd/tenacity)（Apache-2.0）、SQLAlchemy 原任务账本与既有 resilience。异常捕获不授予重试权限：SQLite 仅真实 BUSY/LOCKED 可自动退避；权限、结构、磁盘及程序缺陷停止重试。通用重试采用随机指数退避、服务端 Retry-After 和单层所有者；未经显式只读资格，只允许连接尚未建立的失败。RunRepair 自动识别宿主登记的低风险、只读且幂等操作，沿原回执、次数、费用、期限和权限重试；不要求额外 repair_overrides，显式策略仍优先。超过短时等待预算的 Retry-After 不提前执行。已注册写补偿沿原工具执行与独立业务核验，只读动作沿现有验证契约，保留原步骤/调用、历史与未知状态；补偿前以原父快照CAS保存失败结论，缺父记录、更新的失败原因或失权均停止派发，最外层失权清理也不回写或释放新执行者共享资源。执行尝试不等于补偿成功。熔断器限制半开探测并按代次拒绝旧调用回执重开新故障。原工具核验和经营结果读回在同一 dispatcher 内按原任务隔离，每类最多 2–4 个读回线程；卡住的原操作保留名额和 SQL 观察租约，不无限创建替代线程。诊断只报告稳定的任务/队列终态矛盾，不自动改写任何一方；公开观察指标只表明扫描健康，不代表业务恢复成功。原 WG11 验收器输出 006 恢复率与证据覆盖，8h/72h/30d 和 99.9% 目标仍要求当前制品的独立原始记录，生产独立采集链尚待接通。

任务详情展示核验状态、独立通过/仅契约检查步数和证据，并提供“重新核验结果”。接口为 `GET /api/agent/runs/{run_id}/verification` 和 `POST /api/agent/runs/{run_id}/verify`。`not_required` 仅用于宿主登记为 `result_semantics=control`、只读且输出契约通过、未声明待核验文件的控制动作；业务事实读取缺少独立适配时返回 `read_only_facts_unverified`，不能仅凭 Schema 放行。旧记录为 `not_verified`，混合新旧步骤不能省略未覆盖步骤后宣称整任务已核验。员工结果包检查只拦截显式失败和身份不符，不能代替此独立读回。

只读资格只接受宿主在 [原工具登记](config/risk_actions.registry.json) 显式登记的 `read_only=True`。核验适配以宿主 `verify_independent_result` 的实际分派为准，不再维护会随合并失效的第二份动作数量清单。旧 `query/list` 等动作若既无此标记也无独立适配器，即使执行及输出契约通过，仍会进入 `inconclusive` 并阻止完成；需逐动作审查实际实现，不能凭名称、低风险或幂等性放行。尚未补齐的范围包括部分报表汇总、库存流水、客户地址和账龄分析。Excel 读取、结构、查询与统计已按实际只读实现登记；自然语言查询只执行经过校验的有界 JSON 计划，与受限筛选表达式互斥，不再执行模型生成的任意代码。这里说明限定链路的实现与核验范围，不能据此认定全系统达到生产 L6。

| 核验范围 | 已接入的独立事实 | 尚未覆盖的条件 |
|---|---|---|
| `customers.create` | 原事务幂等回执、原参数摘要、租户、客户 ID/字段与当前版本 | 无可信原事务回执、对象已变化或读取权限不足时不放行 |
| `catalog_products_v1.append_price/correct_price` | 原操作、来源绑定和价格账本读回；要求当前状态吻合 | 历史修改成功但当前已变化仍待核对；不重新发布修改 |
| `reports.export` | 执行前冻结原租户/Mod 查询摘要，执行后用独立会话回读并逐单元格比对真实 XLSX；工作表、列、行数及原任务/调用均需一致，`order_no` 支持只交付原订单 | 来源变化或权限撤销时保持待核对；显式 `data` 只证明批准表格一致，不能冒充 SQL 对账或客户签收 |
| `excel_analysis.export`、五类文档生成员工 | 运行归属、文件哈希/字节数、格式与可读结构；显式表格输入可逐项对照 | 证据标记 `artifact_integrity`；不证明任意文档的业务语义或客户验收，已有生产者标识不得冲突 |
| `sales.execute_closed_loop` | 原批准客户、产品、币种、行金额、交付量、原幂等出库流水及后续库存变动链，与实际账簿和原会计凭证独立核对 | 凭据未知、历史收款缺少可验证会计归属或当前账簿不一致时不放行；账内收款不能代替银行原始到账凭据 |
| `sales.verify_closed_loop` | 复用原授权 SQL 和销售闭环核验，比较订单、库存、履约、发票、收款及交易指纹的完整返回对象 | 缺订单/财务读取权、账内变更或额外声明阻断；当前账内状态不证明原写入因果或银行实际到账 |
| `sales.confirm/cancel/deliver/invoice/payment/credit_note` | 执行前冻结原订单观察，执行后按原租户/Mod 读取订单状态、出库流水、收款分配及平衡分录；非原幂等键的新动作不能借用旧流水 | 需当前订单/账簿读取权限；缺失记录、并发歧义、金额/数量不符仍待核验；证明请求后置状态，不推断因果 |
| `enterprise_cognition.bind_goal/plan/evaluate` | 原目标哈希、原父子任务准入及冻结观察对应的 MemoryV2 记录 | 方案准入不等于业务完成，待审批子任务不可被核验终结；记忆仍按原确认、拒绝、纠正流程治理 |
| `employee.execute` 的已注册连续性计划 | 原 SQL 子 run、首次调用、计划摘要、员工权限门与工作区逐项绑定，再回读每个原工具回执 | 缺少父子关联、权限已撤销、参数或证据变化均不放行；重读与恢复不重派已完成动作 |
| 历史 clerk 准入与 `run_tools/child_return/chain` 收尾 | 只读原 JSON 任务与必需子任务、账号/租户/工作区、原计划和注册交接回执 | 仅用于历史核对，旧协议不再执行；准入不证明业务完成，未核对结果不能自动重放 |
| `purchase.create_order/update_order/approve_order/cancel_order/create_inbound` | 原租户和审批订单、价格/数量/供应商范围，以及收货、库存和应付关联按原事务与独立 SQL 读回核验；创建单号绑定原 run/step/tenant | 缺原订单、额度或归属不符时拒绝；受理与材料回执不能替代真实业务记录，结果未知时禁止重放 |
| `elt_import.execute` 的六类 SQL 目标 | 执行前冻结原预演、审批计划及来源摘要；执行后独立回读原行级账本及 `dynamic_table`、客户、产品、客户产品、采购单、发货记录的真实字段、归属与关联 | 同内容去重仍须核对真实目标；计划、来源、租户或数据不符时不放行。考勤、导出、知识库、Webhook 等其他目标尚无本适配器，保持待核验；未知执行不能因读回成功而重放 |
| `browser.observe/execute`、`computer_execute`、具备后置条件的 AIOPEN/MCP 写动作 | 原调用冻结断言；原制品/效果记录的实际观察与文件字节，或同一屏幕/浏览器代次的新只读观察 | 明确 DOM、像素、页面或文件范围及 `business_effect_verified=false`；历史记录不证明当前状态，缺条件、丢失会话或权限不足仍待核对 |
| `business_db.read/query/list` 的客户、产品、物料、发货记录及对应领域读取，`sales.query` | 原租户授权下的独立只读服务/SQL；完整返回对象、分页、计数与真实数据一致才通过 | 未观察的额外事实、虚构摘要、数据变化与越权均阻断；不通过重放工具执行器获得证明 |
| `excel_analysis.read/query/structure/statistics/aggregate` 的确定性参数路径 | 原授权文件快照、实际工作簿、来源哈希及完整返回对象；复用既有读取、筛选和计算端口 | 自然语言 question 或需要自动识别表头时保持待核验，不在核验器内再调用模型；计算一致不代表任意分析语义正确 |
| 宿主登记的纯目录控制动作 | 原输出契约检查，明确标为 `not_required`、`business_fact_verified=false` | 控制确认不能证明业务事实；其他只读动作缺独立适配仍阻断 |
| 其他销售/出库/会计、未覆盖的 ELT 目标及尚未接入适配器的外部动作 | 保留已有专用执行回执与门禁 | 尚未全部接通本引擎的可信原回执和独立适配器；未覆盖的副作用返回 `inconclusive` |
| 旧任务、legacy 管理端路径 | 保留历史原回执；员工台账的新 `verified` 为 false，旧值只作为 `legacy_result_valid` 展示 | 执行包检查明确标为 `execution_envelope`；无冻结契约不能补造独立通过，仍需逐入口迁移和真实业务验收 |

`kellai.send` 的原渠道回执完整保存在 `data.delivery_receipt`；受理与送达分开。独立核验只读取当前账号授权的原请求回执和原客户消息，并核对请求、渠道、收件人、内容与供应商消息 ID。仅 `delivered/read` 可通过，发送受理、投影缺失、读取范围不足和权限撤销保持待核验，不能自动重发；具体外部渠道回执仍取决于已配对客来来实例。

企业结果回流复用原 AgentRun 和 SQLAlchemy CAS。调度器在启动及周期检查中发现已完成但尚未记录的经营结果，在独立线程只读核验，按原观察和记忆键恢复 MemoryV2 候选及聊天投影。租约、退避与停止状态均在原任务元数据内，不建立第二个任务账本。权限过期停止读取；结果改善也不等于因果已证实，记忆候选仍遵循原审核、拒绝和更正流程。

复用现有成熟组件，产品侧仅补业务身份、证据适配和完成门禁；通用编排或评测库不掌握 XCMax 的原事务事实，不能直接替代这些适配。

全链路回归沿原审批工作台/队列、SQLAlchemy 会话、报告服务和下载路由执行：不同用户申请与审批，实际写入订单/库存/会计，按原订单导出并经认证 HTTP 下载，然后只读独立核对。`test_business_full_chain_acceptance.py` 还验证越权拒绝、重复审批、重启恢复、无关订单隔离和有效格式但错误金额的文件不能完成任务。此处使用合成输入，B31 仍要求客户原件与人工对账基线，缺失时为 BLOCKED。

审批恢复沿原 SQL 领取事务保存审批人与任务身份；领取前中断可从原审批重试，领取后结果未知则保留待核对并禁止重放。领取与拒绝、撤回使用原审批行的条件更新互斥，已领取的执行不能被并发决定或旧状态读取覆盖。配置审批节点的最后一步先完成原任务领取，再保存原节点决定与审计，避免外层写事务阻塞 SQLite 领取。完成后的审批详情仅允许依据原任务已完成的直接依赖输出展开冻结参数，仍核对完整计划，参数或依赖被改动不能冒充原批准任务。

配置节点和无节点的工作流被拒绝后，均取消原 AgentRun。现役审批仅支持串行流程（`serial`）且每节点通过人数为 `1`；会签、并行或多票配置在创建、更新及已保存审批执行前返回明确提示，保留原任务等待且不写业务，不会把一次同意当成多人会签完成。

收款与原幂等请求回读都先核对整组付款及退款凭证；额外凭证、缺失分录或余额不符时拒绝新增业务记录。发票核验同时检查当前有效发票及全部历史发票与贷项或原财务冲销的唯一配对、原客户、科目和借贷金额，两种冲销不能重复抵销同一原凭证。报表显式传入客户或仓库编号 `0` 仍按该范围查询，不扩大为全部业务数据。以上复用既有 SQLAlchemy 事务、凭证明细合同和参数解析器，无新增账本、依赖或通用执行引擎。

| 来源与固定版本 | 许可证 | 复用决策 |
|---|---|---|
| 现仓 LangGraph 1.2.10、checkpoint 4.3.0、SQLite 3.1.2 | MIT | 沿用持久化/恢复；遵循[至少一次执行与回执未知语义](https://docs.langchain.com/oss/python/langgraph/fault-tolerance)，本次不升级运行时 |
| [jsonschema 4.26.0](https://github.com/python-jsonschema/jsonschema)，版本见 [requirements.txt](requirements.txt) | [MIT](https://github.com/python-jsonschema/jsonschema/blob/main/COPYING) | 实际用于冻结输出契约和读回结构校验，禁止远程 schema 取数 |
| openpyxl 3.1.5、python-docx 1.2.0、python-pptx 1.0.2；pypdf 6.21.4；pandas 服务端 2.3.3/桌面 3.0.2 | 前三者 MIT；后两者 BSD-3-Clause | 沿用[服务端锁文件](ops/deploy/requirements-server-api.lock.txt)和[桌面锁文件](XCAGI/requirements.lock.txt)解析真实字节；[docx](https://github.com/python-openxml/python-docx/blob/master/LICENSE)、[pptx](https://github.com/scanny/python-pptx/blob/master/LICENSE)、[pypdf](https://github.com/py-pdf/pypdf/blob/main/LICENSE)、[pandas](https://github.com/pandas-dev/pandas/blob/main/LICENSE) 许可保留 |
| [Codex rust-v0.171.0](https://github.com/openai/codex/tree/ccf9be8cc458bd6b8336fe84d68d8893f2691a5e) | Apache-2.0 | 参考结构化执行事件和[确定性检查后只读评测](https://developers.openai.com/blog/eval-skills)，未复制执行器；`item.completed` 可包含失败，轮次完成不等于业务核验通过 |
| [Promptfoo 0.126.0 快照](https://github.com/promptfoo/promptfoo/tree/1b7e4e54ae5a35587babf705000c2a034eb5091f)、[Temporal Python 1.36.1 快照](https://github.com/temporalio/sdk-python/tree/5c925a41b36b34d9ce32d03f1d1f07faa35b348a) | MIT | 分别参考[确定性断言](https://www.promptfoo.dev/docs/configuration/expected-outputs/deterministic/)与[Activity 幂等恢复](https://docs.temporal.io/activity-definition)，不新增运行时依赖或第二套任务引擎 |

本轮针对成功包装掩盖失败、旧证据/身份漂移、读取故障、回执保存前后崩溃、重复核验、CAS 冲突和产物恢复增加回归。代码与本地测试通过只证明这些路径已实现；生产成熟度仍须同一主线 SHA 的 CI/安全扫描、实际部署身份、真实业务对账及长时故障恢复证据，不据此给 Codex 或 XCMax 虚构评分。

### 008：递归成果、分批核验与版本签收

当前候选在 008 冻结版本 `d23a2ba65c` 上合解已核对的 #3809 `ff31104ef7`，已纳入的主线基线是含 #3800 的 `322f1fab3a`。后续观测 main `fe4da30b7a` 仅新增四条治理路径，#3833 范围目录仍未进入该主线；#3809 已前进至 `9a92ff6c43`，包含有实质重叠的其他产品候选，未自动纳入。旧提交的测试结果不替代本组合验收，完整来源和未完成项见下方 48 项映射。

成果沿原 SQL Run/Step/Call 和 `child_results` 自动归并为 Pydantic `ResultManifest`，绑定原任务、执行代次、来源、版本及摘要。原 `receipt_snapshot` 一次 CAS 保存并发收集结果，别名与重复回执不重复计费；缺失、跨域、循环、旧版本及来源改变均保留为冲突。后代索引按固定顺序自底向上归并，模型通过原 Codex SDK 接收当前独立核验的叶子事实和授权文件引用，执行与恢复继续沿现有 LangGraph/PlanGraph、VerificationEngine、RunRepair 和补偿链。超过 16 KiB 的叶子事实保留 SQL 身份与摘要，不把省略正文冒充完整证据。

千级真实 SQL 回执场景已复现逐个子任务重复复制整份父调用账本的问题。读取现改为只读借用当前宿主 Run 快照，恢复检查只复制一次；每次原目标、授权、独立业务回读和最终 CAS 仍保留，不缓存核验结论或改变公共接口。`3c2ba782a0` 的真实 SQL 千个不同子任务、恢复成本和返回所有权保护已有实际通过记录；该轮原始文件在执行器重置后未完整恢复，保存状态与后续重新执行证据分别记录，不解释尚未查明原因的进程中断。

原 `verification_surface` 同时接纳已注册的 `browser_snapshot` 事实观察，在冻结配置、授权、会话和原 worker 代次内经原只读端口再次读取，完整比对正文、结构化内容和现有返回字段。缺失原 worker 不创建替代会话，额外 summary/facts 不随正文获得核验资格；只证明可见页面当前状态，不证明外部交易效果。

原 `goal_verifier` 每次最多核对 64 项，自动按冻结原文边界分批，合计支持至多 4,096 项；1,000 项来源在定向测试中分为 16 批。批次报告、模型请求身份和结算断点保存在原 SQL 核验任务，恢复复用已结算的有效批次。最后仍核对全部原目标、来源覆盖和跨批重复写入；源片段覆盖不等于隐含语义目标识别率，未分段的大目标、证据超出上下文、原预算不足或输入变化不能虚报完成。

`4b6951adbd` 的原 61 模块观测为 1,855 passed、1 个正控夹具失败及 18 个 SIGKILL 进程。`3c2ba782a0` 的 12 组观测为 77 passed、5 failed、1 组 SIGKILL 且缺 JUnit；五项失败分别定位到一处查询正控夹具和四处浏览器观察适配缺口，本增量修复这两个原因。两轮统计不能累加，重置后缺失的原始文件也不能重新伪造；后续验证绑定新冻结源码和实际 JUnit，缺少完整证据时保持未验收。

任务详情通过 `GET/POST /api/agent/tasks/{task_id}/delivery` 显式核对、签收或拒收具体成果版本，已读状态不替代签收。确认前重新读取全部后代业务事实和文件字节；在原 SQL 事务内核对任务当前尝试、成果版本及当前授权后保存决定。已完成任务的自主修复准入当前未接通；拒收仅按原交付版本保存问题和待修复标记，不创建或入队修复任务。本地 SQL 围栏不宣称跨外部系统的分布式原子性。

此增量只补产品身份、证据投影和事务围栏；通用组件继续使用[原服务端锁文件](ops/deploy/requirements-server-api.lock.txt)中的 Codex SDK/CLI 0.171.0（Apache-2.0）、Pydantic 2.13.5 / SQLAlchemy 2.0.52（MIT）、JSON Schema 4.26.0（MIT）及 OpenTelemetry（Apache-2.0），LangGraph 使用上表现有固定版本，不新增依赖、运行时、调度器或任务账本。[48 项实施与验收边界](docs/architecture/PROCESS_FLOW_SSOT.md#12-008结果汇总与独立核验)逐项记录候选工程证据；真实客户原件、供应商模型准确率、主线部署及 8h/72h/30d 运行证据须独立验收。

## 固定本地 Agent 执行器

聊天和员工从当前登录账号的既有模型设置读取运行路由，无需用户创建运行时 JSON 或资格文件。宿主先核验登录身份和原任务归属，再通过既有 `resolve-chat-default?runtime=codex` 取得同一模型的容量、实际上游身份及短期路由快照。账号令牌与路由令牌只保留在内存；私有目录与资格证据按平台、账号和精确路由隔离。恢复任务刷新原路由凭据，模型、容量或配置版本发生变化时保留原任务并提示恢复，不能改用新默认模型。

桌面安装包在刷新 Mod、恢复或迁移数据库前，复用原打包探针实际初始化固定 CLI；损坏、错版或启动失败不能进入 HTTP 就绪与升级确认，交由既有升级恢复流程处理。此检查不调用模型，也不产生模型资格。登录和工作区初始化、窗口恢复及模型设置变化只刷新验收状态，启动流程与设置页共用同一查询；缺少资格也不会因打开界面发起付费验收。首次主动执行任务前，或用户在设置页明确点击“运行验收”时，才按需进行真实模型验收。切账号、退出或模型设置变化立即清除旧投影，迟到结果不能覆盖新状态。

首次主动执行或明确验收时，固定 CLI/App Server 经本机 Responses/MCP 与所选模型交互，在隔离 SQLite 探针中执行并独立读回第一步，再强制压缩、关闭进程并恢复同一 thread；新进程先核对第一步原回执，再执行依赖它的第二步并独立读回。每步只能写一次，重复、越序、缺读回或审计截断均失败；两轮共用至多 12 次模型调用，每次输出至多 2048 tokens，均受原路由上限约束。资格按精确路由、实际源码 SHA 和平台隔离，摘要绑定原始证据，旧版本证据保留；缺失或变更的证据不能沿用 PASS。证据仍可独立核验的旧单步资格允许同一原路由升级一次。原子尝试记录在模型调用前落盘，已调用失败或进程中断须明确重试；只有明确停在模型调用前的组件预检失败可以自动重新检查。修复配置后可在现有模型设置重新验收，或使用 `xcagi-brain --timeout 600 runtime-check --retry`。缺登录、容量、上游身份或实际协议支持仍返回具体原因，不能生成虚假 PASS。

平台 `/v1/responses` 复用 [LiteLLM](https://github.com/BerriAI/litellm) `1.109.3`（MIT）的 Responses 适配与 [OpenAI Python SDK](https://github.com/openai/openai-python) `3.57.0`（Apache-2.0）、现有 LiteLLM 网关、加密路由快照及请求/钱包账本。协议与事件由成熟 SDK 处理；本地只增加账号隔离、原任务预算、独立验收及一次结算的控制。配置锁复用已锁定的 [filelock](https://github.com/tox-dev/filelock) `4.2.4`（Unlicense），出站连接复用 [HTTPX](https://github.com/encode/httpx) `0.28.1`（BSD-3-Clause）。平台仅在真实上游终态、精确用量和钱包结算均确认后释放终态；本机校验回执并记审计账，不再二次扣费。上游或结算状态未知时保留原请求键，禁止重新付费执行。

部署方仍可显式设置 `XCAGI_AGENT_RUNTIME_CONFIG` 使用原独立网关合同；无效显式配置不会改走账号默认路由。该 JSON 包含 `engine=codex`、两种 `surfaces`、绝对私有 `runtime_root`、根目录内的 `qualification_file` 及 `route`；路由明确独立 `base_url`、`model`、`response_model`、`provider_id`、`upstream_vendor`、`api_key_env`、容量和调用上限。请求不能选择凭据或引擎。Codex 使用短期模型/工具令牌及本地 MCP/Responses 代理，不继承个人 Codex 配置、ChatGPT 登录或额外插件；仅开启受控业务工具，禁止 shell、文件修改及托管搜索。既有开发超级员工的 CLI 调度保持原路径。

模型稳定性继续使用上述网关、原任务 SQL 账本和计费记录。退避复用 [Tenacity 9.1.4](https://github.com/jd/tenacity/tree/9.1.4)（Apache-2.0），传输分阶段限时复用 [HTTPX 0.28.1](https://github.com/encode/httpx/tree/0.28.1)（BSD-3-Clause）和现有 AnyIO；结构校验复用已锁定的 jsonschema 4.26.0 / referencing 0.37.0（MIT），不取回远程 Schema。保留现有异步模型准入层的原子半开探测、代际及流式资源所有权；同步 `CircuitBreaker.call()` 无法直接承接这些生命周期，未新建第二套执行器。请求、物理尝试、实际模型、供应商响应 ID、原任务 Trace 和已知用量在同一链路对齐；模型耗时为宿主观测，不能当作供应商内部推理计时。

| 模型等待与隔离配置 | 默认及范围 |
| --- | --- |
| `XCAGI_MODEL_REQUEST_TIMEOUT_SEC` | 单请求绝对预算 300 秒，范围 30–600 秒，受原任务截止时间限制；重试不重置。 |
| `XCAGI_MODEL_CONNECT_TIMEOUT_SEC` / `POOL_TIMEOUT_SEC` / `WRITE_TIMEOUT_SEC`（均以 `XCAGI_MODEL_` 开头） | 各 15 秒；每项不超过请求剩余预算。 |
| `XCAGI_MODEL_RESPONSE_TIMEOUT_SEC` | 等待响应头的上限，默认沿用单请求预算。 |
| `XCAGI_MODEL_INFERENCE_TIMEOUT_SEC` / `READ_TIMEOUT_SEC`（均以 `XCAGI_MODEL_` 开头） | 返回体/推理阶段总时限及读取空闲时限，默认沿用单请求预算；持续吐字节不能延长总时限。 |
| `XCAGI_MODEL_CLEANUP_TIMEOUT_SEC` | 传输清理共享 2 秒宽限；关闭卡死不能永久占用模型槽位。 |
| `XCAGI_MODEL_MAX_INFLIGHT_PER_MODEL` | 每个端点/模型默认 8 个并发，受现有全局上限（默认 32）约束；进程内控制，不冒充多 Worker 共享熔断。 |
| `XCAGI_MODEL_MAX_INFLIGHT_PER_ACTOR` | 同一可信账号跨模型默认最多 4 个并发；全局及当前路线容量大于 1 时至少给其他账号留 1 个槽位。无可信身份的请求共用匿名额度，自报账号字段不能换桶；容量为 1 时不声明并行公平。 |
| `XCAGI_STRUCTURED_OUTPUT_MAX_REPAIRS` | 最多 2 次格式修复；安全传输重试全程最多 2 次，共享结构化调用总截止时间。 |

显式部署配置可增设 `authorized_fallbacks` 数组（最多两个 `{ "route": { ... }, "qualification_file": "/原runtime_root内/独立资格.json" }`）。每个候选沿用完整 `ModelRoute` 字段及单路真实资格，容量不得低于主路由；缺资格不启动、不会自动购买探测。候选列表及顺序绑定原任务，恢复不能增删或换序。账号市场路由当前没有已签发的备用授权快照，仍保持单路；公开模型目录不会产生换模授权。上游 `failover_policy` 继续为 `disabled`，SDK 不自行重试/换模。只有明确未发出或 HTTP 429 拒绝、原尝试已零用量结算且没有输出时，宿主才在原三次物理尝试及截止时间内考虑下一候选；原文字、完整函数调用及结果不改变，原线程和任务不重建。包含加密推理、压缩、远程模板/文件引用或未验收模态的现场禁止跨路由传递；已选中的实际路由持久化，后续请求及恢复不把其历史发送回旧模型。组合切换的真实模型、压缩与重启验收尚需实际部署取证，单路资格不能替代这项生产证据。

读写超时、5xx、响应丢失、取消及结算不明不授权重发。带 `client_request_id` 的同步/流式聊天共用原请求账本，自带 Key 与不启用钱包的请求也保存原回执；未知状态有平台资金预留时保留原 hold，先核对原请求，再决定释放或结算。BYOK 只恢复已持久化的终态回执；未收到终态仍返回待核对，不能重新调用供应商。幂等键在任何待恢复扣款前核对账号、任务、模型和额度，SQLite 认领及迟到处理使用原写锁和尝试代际。旧客户端没有请求幂等键时不能声称跨请求恰好一次，供应商实际费用仍必须用原账单核对。

显式部署的首次资格或旧资格升级由部署方在运行主机执行 `xcagi-brain --json runtime-check --deployment`，使用该主机原有的 `XCAGI_AGENT_RUNTIME_CONFIG` 和其指定的密钥环境变量。该入口在本机复用同一资格探针、配置锁及尝试记录，可能产生模型费用；已有完整资格时只读复用，失败或中断后须修复配置并加 `--retry` 才再次取证。旧证据缺少宿主绑定或可核验摘要时不自动认定升级资格，部署方核对后使用 `--retry` 重新取证。`--deployment` 采用运行配置中的 `turn_timeout_seconds` 与原调用预算，`--timeout` 只影响 HTTP 命令。验收通过后重新读取原配置和新资格，配置漂移继续阻断；原任务按原编号恢复。账号模型设置与不带 `--deployment` 的 HTTP 命令仍只读检查共享部署资格，不能代替部署方写入，也不能沿用旧 PASS 补齐新检查。

Responses 多轮工具协议由固定 SDK 处理：LiteLLM 代理保留真实原生 Responses 流，直连兼容模型使用 LiteLLM 的成熟适配，并在原始 HTTP 响应边界核对实际模型、实际用量和单次请求。适配器自行补出的用量不能作为结算或资格证据；平台聊天接口健康也不代表工具、压缩和恢复验收已通过。已发布的厂商总窗口声明沿用既有模型目录并标明来源（例如 [MiMo V2.6 Flash](https://mimo.mi.com/models/en-US/mimo-v2.6-flash)）；输入上限、输出上限和总窗口保持独立，不能从别名或 max_tokens 猜测总容量。独立配置拒绝 OpenAI/ChatGPT/Azure OpenAI 地址和 OpenAI 上游声明，禁止重定向和通过 `previous_response_id` 借用其他任务的上游会话。任意代理域名本身不能证明上游独立，必须核对网关路由记录和实际出站拒绝证据。宿主出站传输仅允许已绑定的 Responses 地址，在建立连接前拒绝 OpenAI 地址、其他端点和非 POST 请求，并禁用环境代理与重定向；资格证据明确记录范围为 `host_model_egress`，不声称完成操作系统级防火墙隔离。`response_model` 是已验收的单个实际响应 ID，省略时等于请求 `model`；别名解析到快照时须由宿主显式绑定，不能由响应自行扩充允许列表。`gateway_kind=responses` 只发送标准 Responses 字段；明确验收为 `litellm` 时才由宿主下发 `num_retries=0`、`disable_fallbacks=true`，并检查原始 HTTP 两项 attempted-retries/fallbacks 头唯一且均为零。缺头、重复或非零保留未知用量，不结算为一次成功。通用 Responses 没有标准关闭换模参数，上游固定路由仍须实际资格证据；网关计数头是其协议声明，不能替代实际路由验收。

启用凭据采用 `xcmax.runtime-qualification.v1`，必须匹配 `ModelRoute.identity`、`codex_version=0.171.0`、`model_kind=real`，并带实际 `evidence_refs`。`checks` 中 `responses_stream`、`multi_turn_tools`、`openai_network_denied`、`business_receipt_verified`、`upstream_failover_disabled`、`response_model_identity`、`forced_compaction_restart_same_task_no_replay`、`multi_step_restart_continuation` 均需真实 PASS。除实际上游关闭故障转移与响应模型身份外，还须在同一固定非 OpenAI 路由和版本上强制压缩、重启执行器、恢复原任务，并用持久回执证明未重复执行及依赖步骤确实完成；不能从固定请求模型或合成测试推定这些证据；旧摘要或缺少新检查的资格文件不可沿用。缺凭据、模型/容量/版本变化、合成模型或缺证据均拒绝启动；不能手填 PASS 代替验收。所有新自然语言任务使用同一 Codex 入口，配置不提供第二执行器。已持久化的正式工作流与审批仍从原任务恢复。引用已有 ELT 预演的执行必须绑定该次预演的精确版本；缺失、过期或批量映射遗漏目标时拒绝写入。历史缺版本的未完成审批保持原参数并要求重新预演、重新审批，已完成回执仍只读恢复。

长期任务继续复用现有 SQLAlchemy 事务和 SQLite/PostgreSQL 唯一键：原子认领幂等键，竞争请求返回同一已提交任务，内容变化拒绝、原事务回滚不消耗键，未知写入不创建新任务。协调器取消时，即使撤销状态存储失败也会尝试中断原生进程；收尾保留原取消信号和 generation 隔离。请求回执提交确认丢失时读回精确原请求，未确认则返回待核对、不重放。模型连接、并发名额及计量收尾使用 Python 标准库 `AsyncExitStack` 和现有 AnyIO 取消屏蔽；存储或连接关闭失败仍释放资源，未知用量继续占用原预算。相关回归位于原 `test_codex_*`、`test_task_execution_repository.py` 与真实 PostgreSQL 事务 CI；真实 CLI 加合成模型的协议回归不等于真实模型验收，生产资格只能由实际路由运行生成。

宿主在首次执行前保存原始请求、约束、附件身份与内容摘要、当前授权范围，形成不可覆盖的 `runtime_goal_contract`；本阶段不生成完整计划或调用模型审计。个人记忆、MemoryV2 和已授权数据集通过原服务实际召回，作为只读上下文记录来源与检索回执；请求自报记忆不构成授权。补答作为持久事件累积，不能用最新一句话替换原目标。附件不完整时先补充信息，已有合同或业务效果不得重建。

Codex 在同一 thread 内发现能力、读取完整 JSON Schema 和 `schema_digest`，通过 `execute_action` 发起当前合法动作，再根据真实结果继续。每个写动作创建原 SQL 子任务并绑定精确参数、工具合同及独立审批；执行前和审批后都重核身份与合同。浏览器、AIOPEN 和 Excel 也走此链：共享原父任务的浏览器会话，写前封存可核对条件，写后独立读回；工作簿只接受原授权附件或同一父任务的受验证产物。公式已写入与数值已重新计算分别记录，不能把 openpyxl 写入当作完成重算。正式业务流程继续由 LangGraph 执行依赖与分支。

每轮动作结束后，宿主先读回 SQL/文件/页面事实，再经同一计费模型网关执行无工具的独立目标核验。核验将原请求、全部补答、约束与当前证据逐项对应，报告必须绑定原目标及当前证据摘要；自报成功不算证据。`source_catalogue` 从同一冻结合同派生，Schema、指令和宿主共用 `request`、`answer:`、`objective` 与 `history:序号:user`；历史用户要求仅承接仍有效的文字条件，助手成稿用于解释指代，历史工具文字不能授权或证明业务。文字与 JSON 修订以当前正文为交付，真实读写仍逐项绑定独立回执。

输出预算按目标与证据规模调整，受已验收路由容量限制。同一任务的非法 JSON、结构或来源绑定错误共用原有一次持久化修复额度；来源修复只允许修正目标 ID 和错误引文绑定，保留目标数量、顺序、判断、证据及全部缺口，已正确的来源不可改绑，不能重跑业务。修正请求发出前在原 SQL 作业保存首次判断及其摘要；进程重启后的已结算响应沿用同一限制，不能改判或追加第三次请求。原输入变化即停止，核验器版本更新不补充预算；模型拒绝、截断、工具请求、历史授权越界与无效业务回执不能当成来源修复。文档引文采用[原生块位置引文](https://platform.claude.com/docs/en/build-with-claude/citations)的来源块引用方式，复用 [jsonschema 4.26.0](https://github.com/python-jsonschema/jsonschema/tree/v4.26.0)（MIT）校验当前正文、回执和文档可选 ID，由宿主还原引文。完整且来源有效的 `needs_work` 报告才可将缺口交回同一 Codex thread，最多三轮执行—核验；未知写入、未决审批或计量不明优先暂停。全部报告通过才结束原父任务，只有动作回执或丢失最终回复不能代替完整目标核验。

模型请求和子任务统一记录在原任务调用与费用账本。Codex 推理、独立目标核验和当轮同步工具调用共享原任务累计活跃时限；等待审批不计入该时限，获批后由后台执行的业务子任务继续使用自身 ToolSpec 超时、ELT 文件 watchdog 和执行租约。每次物理模型请求先预留、后按真实 usage 结算；用量未知保留预留并禁止重放。Codex 网关仅对确定未发送的连接故障和明确 429 拒绝做有限退避，每次尝试独立记账；换模仅限上文显式授权且现场可迁移的备用路线。请求只接受官方 SDK 定义的 Responses 字段，不能携带调用者自定换模或重试参数；实际响应模型逐次核对并写入原台账。流式工具提议从出现起有界暂存，直到最终身份、usage、当前授权与剩余时限核验通过才交给 Codex，非流式结果使用相同放行边界。已知截断或失败且 usage 完整时按失败结算并保留原终态供有限恢复，不释放缓存的工具提议；缺 usage 才保留计费未知。宿主既有平台调用严格执行关闭故障转移的设置。Codex 默认累计活跃预算为 180 秒；模型重试、核验与恢复 thread 使用原剩余预算，不因新轮次重置。阶段、失败分类、原因、尝试和耗时进入原事件/模型账本，旧历史缺失值保持未知。

002 模型稳定性沿现有运行链接线：`FHD_MODEL_ROUTING_ENABLED` 默认开启，显式 `0` 仍关闭。新任务只从当前账号已授权、资格有效且容量兼容的路线选主备；企业显式选模和原任务冻结的路由顺序优先。首次资格与到期检查沿原锁及验收记录执行，已发送但费用未知的验收只回查原请求，不能再次付费探测。独立核验反馈仅从同账号、同租户、同 MOD 的原 SQL 已结算任务提取；同容量候选各至少 5 个有效样本才以任务通过比例打破顺序平局。它表示任务结果关联，不是因果模型评分，缺样本不记零分。

共享准入使用既有 redis-py 5.0.1（MIT）的 WATCH/MULTI、Redis 服务端时钟和原限流连接；并发槽及半开探针带持有者与代次，活动请求续租，退出停止。无法确认续租不报健康，无共享后端时保留原 fail-closed 配置。平台原请求只读对账绑定首次保存的端点、账号、路由和配置版本；迟到终态经 SQL CAS 保存，零 Token 也需要权威回执，不重放模型或业务动作，历史记录缺少身份时继续待核对。

结构化输出仅对当前账号目录明确声明的格式发送原生约束，Schema 和输出预算先计入上下文；仍由原 jsonschema 验证并最多两次格式修复。Token 预估统一使用既有 LangChain Core 与保守估算，实际计费仅认可上游 usage，不能称全模型精确 Token 化。显式编号/项目列表按核验目标分段，每段保留完整原任务、约束和证据，检查点逐项绑定原已结算独立核验响应；不扩大总预算，超量或单段超限在付费前阻断。SDK 原生 Tool Search 保持关闭，动态工具沿原授权目录。代码默认值、局部工程回归、正式 CI 与实际生产启用分别取证。

自然语言 Agent API 默认以 `202` 在原 SQL 队列持久受理。审批后原子任务完成，由后台 dispatcher 只为证据齐全的原父任务登记唯一续接请求，恢复原 thread 再核验；结果 GET 只读回执，不运行模型或业务。候选选择通过原父任务补答继续，普通“确认”不会授权写入。活动租约、未决副作用、撤权、取消和跨主体绑定阻止续接。

旧通用 Planner、整图 JSON 修复、执行前目标覆盖闸门、员工手写 agent loop、浏览器第二模型循环、模型改参修复及 `execute_plan` 接口已移除，不保留备用分支或兼容空壳。现有任务、工具目录、审批、费用、业务核验和正式 LangGraph 工作流各自保持唯一权威来源。

验证分层：固定 SDK/CLI 配合本地受控模型响应只证明协议、隔离和恢复契约；真实 SQL、审批、Excel/浏览器读回证明对应实现路径。原 222 轮与 Excel 16 题必须使用原题、原输入、同一模型/预算另行评测，不能用回归数量推导及格率。真实独立模型、Windows/macOS/Linux 完整安装、真实客户材料和部署同 SHA 验收分别保留证据。合入须以当前提交的完整 CI 与审查结果为准，代码集成不等于已部署或真实业务验收。

## 版本与发布约定

产品版本与工具链映射以 [VERSION.md](VERSION.md) 为准；仓根 [GitHub workflows](../.github/workflows/) 是执行入口，生成的子树副本不独立调度。发布流程见 [CI_SSOT](../docs/CI_SSOT.md)。

产品修复通过审查和必需检查后合入 `main`。交付包须来自明确的主线 SHA；包内身份、运行后台与业务验收记录必须一致。分支测试、demo 和历史包不证明新候选通过。

交付验收复用现有成熟组件：安装与更新沿用 `electron-builder 26.18.0`、`electron-updater 6.8.11`（[electron-builder](https://github.com/electron-userland/electron-builder)，MIT），安装后的 UI 与进程测量沿用 lockfile 固定的 [Playwright 1.65.1](https://github.com/microsoft/playwright/tree/v1.65.1)（Apache-2.0）。构建来源复用上文已固定的 GitHub artifact attestations、GitHub REST 与原 `verify_modstore_release_approval`，工作流检查复用 `measure_required_checks`，客户交付复用原 SQLAlchemy 工作流、Outbox、订单及制品读取器。通用组件负责构建、传输、签名、浏览器操作和事务；产品适配只核对发布 SHA、原始 run/attempt、制品摘要、原订单和客户目标，不新建证据账本或自行实现更新器。

正式报告按实际测量范围给结果：GitHub Windows runner 五模式记录只证明该 runner 的安装、业务和恢复；macOS 签名 DMG 的安装启动测量只证明该包能启动且身份一致。客户 Windows 10/11、真实 macOS OTA 恢复、客户原件对账和生产长期 SLO 各自需要原始证据，不能由这些局部成功推导通过。按 `release_sha` 查询客户价值时，服务端会回查已完成原工作流、同版实际安装及交付文件字节；普通历史汇总继续保留原口径。

| 验收 | 入口 |
|---|---|
| 同版双端发布原则 | [desktop_platform_parity_ssot](docs/desktop_platform_parity_ssot.md) |
| Windows 包、签名与实机门禁 | [WINDOWS_RELEASE_SSOT](docs/WINDOWS_RELEASE_SSOT.md) |
| Mac 双架构、签名公证与实机门禁 | [MACOS_RELEASE_SSOT](docs/MACOS_RELEASE_SSOT.md) |
| 客服工单与客户确认 | [CUSTOMER_TICKET_BUS_SSOT](docs/architecture/CUSTOMER_TICKET_BUS_SSOT.md) |

正式下载指针和 stable 更新通道只在既有发布门禁及真实客户闭环通过后推进。历史变更保留在 CHANGELOG，已外置文档的恢复位置见 [ARCHIVE_POINTER](../ARCHIVE_POINTER.md)。

## 🧠 Neuro-DDD 与代码落点（必读）

分层和运行入口见 [ARCHITECTURE](docs/ARCHITECTURE.md)、[TECH_STACK](docs/TECH_STACK.md) 与 [XCAGI 子树说明](XCAGI/README.md)。应用用例在 `app/application/`，业务规则在 `app/domain/`，数据库及外部能力在 `app/infrastructure/`；HTTP 路由经应用层调用。

桌面壳在 `desktop/`，共享前端在 `frontend/`。Mod 的编辑源、镜像及发布约束见作者指南；不要维护客户分叉宿主或重复编辑镜像。真实业务数据、密钥与大体积私有资源不提交源码。

## 参与开发

```bash
git clone https://github.com/42433422/XCMAX.git
cd XCMAX/FHD
```

依赖安装、启动和最小验证按快速开始与 [贡献指南](.github/CONTRIBUTING.md) 执行。修改前检查工作区及历史主线提交，保留其他人的改动；本地定向测试不能替代发布级实机验收。

## 对话上下文与技能的来源

记忆与检索优先复用以下固定组件。个人记忆表单参考 [Hermes Agent v0.23.2 的写入策略](https://github.com/NousResearch/hermes-agent/blob/v0.23.2/website/docs/user-guide/features/memory.md#controlling-memory-writes)（MIT），用户主动保存时复用 MemoryV2 的候选和确认接口。记忆写入遵循现有权限和来源校验。

| 能力 | 来源与版本 | 产品适配 |
|---|---|---|
| 长期记忆抽取、向量存储 | [Mem0](https://github.com/mem0ai/mem0) `mem0ai==2.2.1`，Apache-2.0 | 复用官方 additive extraction 和 SDK。本人明确陈述的个人记忆从已授权对话自动生效，企业及跨空间候选保留审核。写入体验参考 [Hermes Agent v0.23.2](https://github.com/NousResearch/hermes-agent/blob/v0.23.2/website/docs/user-guide/features/memory.md#controlling-memory-writes)（MIT）。召回按来源 ID 和版本回查 MemoryV2。 |
| 结构化候选、历史预算 | [LangChain Core](https://github.com/langchain-ai/langchain) `1.5.3`，MIT | 复用 PydanticOutputParser 与 trim_messages；移除规则自动确认为事实和不完整摘录摘要，完整消息按预算保留并报告实际丢弃范围。 |
| 关键词召回 | [BM25S](https://github.com/xhluca/bm25s) `0.3.16`，MIT | FHD 与 MODstore 共用成熟 BM25 计算；完整授权语料的关键词候选独立于 dense 候选，随后 RRF 融合。 |
| 多进程历史写入 | [filelock](https://github.com/tox-dev/py-filelock) `4.2.4`，MIT | 共享本地目录中的会话和轮次文件锁，保护跨进程读改写及执行归属；不提供跨节点锁或业务 ExactlyOnce。 |

用户业务记忆按 tenant/user/Mod 隔离，企业记忆按 tenant/Mod 隔离；跨企业复用仅接受显式确认的本人 `global_preference`。旧裸账号、缺少来源版本的索引和原始聊天仍保留供审计，但不自动转为可信事实。员工任务历史独立保留真实运行来源和成功/失败状态，不标记为已核实业务事实。撤销/更正先持久化权威状态，投影故障返回 `retry_required`，过期副本立即失去召回资格；后续召回按退避重放已生效记录和撤销记录。未配置模型时，只处理现有回退能识别的明确陈述；模型明确返回空结果时不使用规则补写。

`EmbeddingService` 为 mode/model/endpoint/revision 生成不含密钥的指纹。数据集指纹变化即重建，即使维度相同；Mem0 使用新指纹集合并从当前已确认记录重放。供应方更新同名模型权重时设置新的 `FHD_EMBEDDING_MODEL_REVISION` 并重启，该值只标识索引版本。自定义 embedder 应暴露 `embedding_fingerprint`，否则只能检查维度。hash 模式仍报告非语义；小语料回归和关系查询测试不代表真实模型、生产 pgvector 或大规模延迟验收。

上下文能力优先来自当前账号、凭据和实际选中路由的 `model_capabilities`，沿原模型目录与 `resolve-chat-default` 传至桌面；网关别名仍用于原计费路由，不替换为底层模型。总上下文、最大输入、最大输出分别计量；只预留一次本次输出、外置工具 Schema 和安全余量，真实容量之外不再固定折半或默认截为 32K。未知容量保留有来源的保守默认值；固定必需输入无法容纳时返回配置来源与分项预算，不截掉工具约束、当前输入或假报成功。`config/model_context_windows.json` 是离线兼容目录，继续保留 [LiteLLM 固定来源](https://github.com/BerriAI/litellm/blob/736b05716593347fa51b92afa9526a2397af312c/model_prices_and_context_window.json)（MIT）和 [MiMo 官方规格](https://mimo.mi.com/models/en-US/mimo-v2.6-flash)。

| 本次复用边界 | 固定来源与许可 | 运行位置 |
|---|---|---|
| 直接复用 | [LiteLLM](https://github.com/BerriAI/litellm) `1.109.3`，MIT | MODstore 原 Router、`get_model_info`/能力目录及部署 `model_info`；同凭据读取网关 `/model/info`，别名多部署采用共同已知的较小限制。 |
| 适配复用 | [OpenHands Condenser](https://github.com/OpenHands/software-agent-sdk/tree/885242b563b1d2695d6c7b3d4bfe642f1c8838a3/openhands-sdk/openhands/sdk/context)，MIT | `app/infrastructure/llm/_vendor/openhands_condenser` 保留安全消息边界和 Token 前缀搜索组件、许可证及来源清单；将 SDK 事件适配为现有消息，摘要继续使用原 LangChain provider/计量接口。SDK 要求 Python 3.12，宿主支持 3.11，因此只移植所需组件。 |
| 参考移植 | [Codex 上下文压缩](https://github.com/openai/codex/blob/1145028ae47e8119955323d38ce34122d418f951/codex-rs/core/src/compact.rs)，Apache-2.0 | 参考完整请求硬预算、独立摘要请求、压后复算及失败保留原文；保留原 AgentRun、审批、LangGraph 检查点和业务记忆。 |

文字与图片按本次操作选路，预算、摘要与最终请求共用同一份账号路由快照；兼容 OpenAI SDK 请求作用域，换号或改绑客户端后拒绝沿用旧预算。宿主模型调用的默认输出适配已选路由，显式值接受严格检查；独立 Codex 目标核验按当前请求与证据规模分配输出，并计入原任务预算。公开能力只含数值和模型身份，内部凭据快照不进入 HTTP 负载或预算日志。摘要是模型输入的派生视图，不能更新业务事实；固定系统与工具输入本身超限时明确停止。真实供应商、生产部署及桌面实机恢复需分别取得回执。

仓库技能以 [OpenHands Software Agent SDK 的 `SKILL.md` 解析格式](https://github.com/OpenHands/software-agent-sdk/blob/ae4fd87f9b86a9362943d29771192816877646a9/openhands-sdk/openhands/sdk/skills/skill.py)（参考提交 `ae4fd87f9b86a9362943d29771192816877646a9`，[MIT](https://github.com/OpenHands/software-agent-sdk/blob/ae4fd87f9b86a9362943d29771192816877646a9/LICENSE)）为协议参考；使用锁定的 [PyYAML 6.0.3](https://github.com/yaml/pyyaml/tree/6.0.3)（MIT）解析元数据。宿主仅适配 `name`、`description`、`triggers` 和 Markdown 正文，不引入另一套 Agent 运行时；仅命中的技能作为宿主指导进入原 Codex 任务，受服务端开关、路径和输入总量限制，不能用客户端 `active_skills` 冒充技能规则。此适配不宣称支持上游完整技能发现、资源调用或插件协议。

## 许可证与安全

账号许可记录保存本人的业务授权及原到期时间；现有 Session 只绑定同次核验所得的更窄凭据截止，普通会话续期和共享租户套餐变化不能延长它。Alembic `2026_11_24_trial_session` 只增加 nullable 截止字段，旧记录保持未知，不回填授权；旧试用会话须重新通过真实市场登录取得证据。桌面继续使用原启动迁移与备份互斥；非桌面既有数据库须先经原 Alembic 升级入口到 head，再启用新版 ORM。受限宿主的缺列校验和冻结补列清单保持，未执行部署数据库迁移不能视为已升级。

代码编辑提案复用现有 [SQLAlchemy 2.0.51](https://github.com/sqlalchemy/sqlalchemy)（MIT、`uv.lock`）宿主会话与条件更新，文件版本比较和写入复用 [filelock 4.2.4](https://github.com/tox-dev/py-filelock/tree/4.2.4)（MIT）。多个 worker 必须使用同一宿主数据库、工作区和应用数据目录。提案绑定真实账号、租户与规范化工作区；P2 授权、原文件 SHA 和路径复核仍必需，提交领取后才写文件，中断留下待核验状态，已消费提案不能重复应用。新增提案表沿既有启动建表和 Alembic 迁移管理，没有新增状态服务。

认证及全局限流共用既有 `LAN_TRUSTED_PROXIES` 地址/CIDR 配置与 `lan_ip.get_client_ip`。只有 socket peer 命中配置时才解析转发链，取从右向左遇到的首个不可信地址；直连或未配置代理时忽略转发头。仅配置实际代理网段，代理应规范追加客户端地址。原限额、Redis 分布式后端及不可用时的拒绝策略保持。

JSON 请求和签名 Webhook 保留原始字节及备注、代码、特殊字符的原意，身份、租户、类型、长度和业务约束仍由原入口校验。HTML 显示沿已有 Vue 文本插值、DOMPurify 和 Markdown 渲染器处理输出，不把转义后的展示文本写回输入数据。对应回归同时检查实际 HTTP 中间件栈、原始字节验签和真实前端渲染结果。

### 工具调用、权限与重试

公共工具和技能 API、模型工具桥、已登记 ERP 能力统一经过原 `AgentOrchestrator` / `AgentToolExecutor`，沿用风险动作目录、会话 RBAC、审批事务、LangGraph 检查点和工具回执。员工子工具从宿主显式接收可信身份；模型参数不能注入授权。MODstore 是独立服务，继续使用原员工执行器，通过既有结果契约遵守同样的未知结果禁重放规则。AIOPEN 的 API Key 配额、屏幕身份与主进程会话由原授权入口和 ToolDispatcher 执行；受控单动作适配复核原屏幕身份、审批参数和独立 UI 读回，ACK 不等于界面已改变。只有 Schema 而没有实际适配器的其他动作仍返回 not_started。

| 对应缺口 | 成熟来源及固定版本 | 本仓复用方式 |
|---|---|---|
| 路由、审批与扩大权限后的重试边界 | [OpenAI Codex](https://github.com/openai/codex/tree/1145028ae47e8119955323d38ce34122d418f951)，参考提交 `1145028ae47e8119955323d38ce34122d418f951`，Apache-2.0 | 对照上游 router / registry / orchestrator / approvals；本仓只补可信上下文、执行契约摘要和原审批回执的逐次核验，不复制 Rust 执行器或另建权限服务。 |
| 持久暂停与原任务恢复 | 已吸收 LangGraph 1.2.10、checkpoint 4.3.0、SQLite 3.1.2、Postgres 3.1.1+xcagi.1，MIT | 复用原图与检查点；审批、修复、恢复仍保留同一 run/step、计费与轨迹。[上游故障语义](https://docs.langchain.com/oss/python/langgraph/fault-tolerance)不承诺外部副作用恰好一次。 |
| 安全传输重试与共享截止时间 | [Tenacity](https://github.com/jd/tenacity/tree/aac059c906170ee7b6ce1aa086a226f3aded5c99)，运行时 `uv.lock` 固定 9.1.4，Apache-2.0 | 替换 MCP 手写重连；最多两次明确安全的传输尝试，共享绝对截止、原参数和 ContextVar，不在业务写外再包自动重试。 |
| MCP 输入输出与只读提示信任 | [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk/tree/77001c96f9507be0f4d009b83210a384a5e08bda)，本仓锁定 2.3.0，MIT | 继续用原 SDK / adapter；只有本地配置允许且远端声明只读的工具才进入安全读重试，远端注解不能授予写权限。 |
| 派发前持久化及并发请求互斥 | 现有 [filelock 4.2.4](https://github.com/tox-dev/filelock/tree/22f0776dd499690d71d2e6d2f95e1662a76db75d)（MIT）、SQLAlchemy 2.0.51（MIT，`uv.lock`）及 Python `os.replace` / `fsync` | 复用已有 outbox、文件锁、SQL 事务和声明账本；保留请求 ID、任务 ID、原发送范围及部分成功回执。 |

已核对的代码断点与处理位置如下；这是实现边界，不是线上验收或完整安全证明。

| 断点 | 处理后的行为 | 原组件 / 回归入口 |
|---|---|---|
| HTTP 未登记动作落入旧执行器，bridge 直接调 Planner | 先核对登录，再由同一动作目录建原生执行计划；未登记动作未执行 | `fastapi_routes/tools_execute.py`、`test_unified_tool_entry.py` |
| 插件异常后继续找其他实现；TypeError 后丢上下文再调用 | 调用前检查签名；选中的实现只调用一次，执行后异常保留未知结果 | `planner_native_tools.py`、`workflow_tools/dispatch.py` |
| 业务库 / 模板别名绕过原审批运行；旧 CRUD 用模型 confirm 代替授权 | 业务库和模板别名进入原能力运行；无 ToolSpec 的旧模型别名拒绝执行，原显式业务 API 保留 | `workflow_business_db.py`、`workflow_tools/adapters.py` |
| 工具生命周期只做参数校验就报告执行成功 | 无实际 adapter 的定义只返回 validated / not_started，不能作为业务完成证据 | `agent_tool_lifecycle.py`、原生命周期验收 |
| 员工调用丢失可信身份、显式白名单越过只读配置、宽泛路径匹配越出工作区 | 宿主上下文逐层传递；风险目录动态读取；只读和工作区边界持续核对 | `employee_runtime`、原 tool_scope / workspace_guard / Codex 入口回归 |
| 审批后租户、actor、Mod、员工权限或工具安全契约发生变化 | 审批摘要绑定执行范围及 ToolSpec；排队恢复和每次尝试重新核对，变化后重新审批 | `approval_grant.py`、`approval_transaction.py`、`test_approval_scope_binding.py` |
| 换登录会话只更新 Mod 证明，旧 actor 会话仍过期 | 同身份续期同时核验及更新两份服务端证明；身份、权限范围改变不能续用审批 | `session_renewal.py`、真实双会话路由回归 |
| 可信 mutation_policy / 批量预演摘要被清洗丢失，后台批量删除落入默认租户 | 仅从可信宿主保留策略与原预演摘要；受控批量动作恢复原租户，客户端同名字段继续剥离 | 原 guarded_batch_delete、真实零删除 / 批准删除回归 |
| 同键重放跨执行主体、Mod 或已撤销权限 | 旧键继续保留，授权范围不匹配拒绝读取旧回执；不换键重发旧未知写入 | 原工具声明、运行复用与统一任务恢复 |
| 已派发写返回 429/5xx、普通 false 或合法 schema 假成功后释放声明 | 执行可信 I/O 状态优先于 handler 自述；未知结果和账本一致，写声明不释放 | `tool_executor.py`、`tool_execution_deadline.py`、SQLite 实际副作用回归 |
| 修复入口遗漏未知状态、无限放大次数、ToolSpec 重试配置未消费 | 复用原结果分类器；正式图保留确定性的安全修复；模型纠正由同一 Codex 会话承担，未知效果不重放 | `run_repair.py`、`test_tool_idempotency.py` |
| MCP 每次重连重置超时、线程丢上下文、请求参数被修改 | 一份绝对预算；复制可信上下文及原参数；权限和配置错误不重试，写调用仅一次 | `infrastructure/mcp/client.py`、`test_mcp_tools.py` |
| Codex / 超级员工丢 ACK 后切换 webhook / CLI、多设备部分成功后整单重发 | 先保存发送意图；Para 配对服务按原 request key 与正文摘要持久登记，首次 ACK 丢失也只读精确查找原任务；旧服务不支持时保留待核对，未知和部分成功不自动重发 | `super_employee/dispatch.py`、`test_super_employee_dispatch_recovery.py`、配对服务 `taskDispatchRequests.ts` |
| 消息历史回填及 MODstore fallback / maintenance 消费端忽略 unknown | 沿用结果契约，保留原 task_id，未知、已接收及明确不可重试结果不再触发另一执行通道 | `super_employee/messages.py`、MODstore `employee_executor_policies.py` |
| AIOPEN 审计脱敏时丢掉未知结果标记 | 脱敏继续保留类型正确的 outcome、retryable 与核对状态，业务私密数据不进入轨迹 | `aiopen_route_support.py`、原 trace privacy 回归 |
| 红线变更执行失败仍发布 approved / rejected 成功事件 | 只在原变更事务返回真实成功后记录及发布对应事件 | MODstore `redline_approval_gate.py`、`test_autonomy_decision_audit.py` |
| 脚本代理及快速运行在超时、未知 SDK 或员工动作后再次执行；模型回答或摘要文件代替真实成功 | V1 / V2 / Vibe / 快速入口共用原沙箱结果核验与禁止重放分类；最终代码绑定真实执行与验收，消费端独立复核，诊断文件不能改写超时和失败；员工业务回执仅保留必要控制字段 | 原 `script_agent`、`workbench_script_agent_job.py`、`workbench_script_job.py` 与真实沙箱 / RPC 副作用回归 |

`ToolSpec.retry.max_attempts` 的正整数是同一步总调用上限，`1` 表示不重试；历史默认 `0` 保留原修复策略。它只能收窄次数，不能覆盖权限、未知结果和截止时间。模型请求重试、只读传输重试与业务步骤重放保持各自的原计数，不把三者套成嵌套通用重试。只读元数据仅在核实实际 handler 后加入原风险目录；低风险、idempotent、名字包含 query 均不能代替无副作用证明，已审计查询的空结果仍是有效完成。

MODstore `VIBE_AGENT_V2` 保持默认关闭。脚本循环沿用原 AgentLoop 和 judge，循环与快速入口共用 sandbox runner 和结果分类器；快速入口仍按原静态检查及沙箱产物契约验收，纯文件脚本可安全修复。`employee_run` 的 RPC 日志与业务回执分别核对，已接收、运行中或无法核对的业务结果保持未验证；已有员工动作不能因后续脚本验收失败而整段自动重放。这里没有增加任意供应商的独立回读适配器。

仍有明确边界：通用工具声明默认使用本机 SQLite，已有同机多进程与崩溃恢复测试，但不能代替多主机共享的事务账本；现有 SQL BusinessActionLedger 尚未覆盖所有外部工具。没有供应商独立查单接口的外部写保持待核对，不能由模型或成功布尔值补结。Para 配对修复基于 [原源码 2d9a15d](https://github.com/42433422/devfleet-private/tree/2d9a15d6b249ee3eab086a68e4f10c0e803adb19)，增加原请求持久登记和精确查询；XCMAX 与该服务须配对部署，旧实例没有此合同仍保持待核对，不能按标题或提示词相似度认领任务。尚未登记的旧别名和只有 Schema 的自定义工具须接入真实 adapter / ToolSpec 后才能执行；其他旧工具的只读元数据仍需逐项核实。超级员工服务沿用生产调用方的逐请求实例，文件锁保证同 user/request 的存储互斥，不承诺同一可变 service 实例跨身份并发使用。真实 PostgreSQL、多设备、操作系统沙箱和部署后的同 SHA 验证需对应环境证据；本地回归不能替代这些验收。这里复用 Codex 的授权边界设计，不声称已实现 Codex 全部沙箱、插件协议或任意供应商的恰好一次副作用。

原管理任务取消沿 Para 同一个 task/subtask/device/attempt 登记持久意图，经设备 WebSocket 中断实际 Codex 子进程，并通过原 outbox 回报进程停止证明；重连只重送同一停止意图。状态等待原回执，停止进程不撤销已经发生的业务效果，未知用量仍占用原预算。OpenCode 设备使用独立工具身份，仅在原生隔离、精确源码支持和当前预检均有效时派发；旧设备不能通过工具名称或桌面启动入口冒充原生隔离执行器。

正式工作流的参数澄清继续复用 [LangChain Core 1.5.3](https://github.com/langchain-ai/langchain/tree/01d8481ae3d457ec3751cbb0331ea3a4b720fa90/libs/core)（MIT）的有序消息窗口和 PydanticOutputParser，以及已吸收的 LangGraph 1.2.10。通用任务的补答改由 Codex request_input 和宿主持久答案事件承接。工具输入合同以 ToolSpec 为准，统一由 [python-jsonschema](https://github.com/python-jsonschema/jsonschema) `4.26.0`（官方 `format-nongpl` extra）与 [referencing](https://github.com/python-jsonschema/referencing) `0.37.0`（MIT）执行；核对本地引用、组合和格式约束，拒绝外部引用检索，超量批次不得静默截断。HTTP 入口仅在原请求包含字段时传递无默认值的可选参数；显式空值按具体合同校验，保留合法清空、零值与布尔值语义。规划仅延期已声明的前序引用和待补字段，解析后在实际派发前再次严格校验。MCP Python SDK `2.3.0` 的协商结果决定资源/提示词能力是否可见，发现分页不完整不发布目录；执行和续跑使用同一实时权限/资源目录，保留原结构化权限拒绝回执，并在契约归一化后复核审批风险与幂等属性。服务端安装沿用 `ops/deploy/requirements-langgraph-runtime.txt` 和原 bootstrap，正式发布仍须精确提交及制品验收。

任务图的依赖、条件分支和默认后继共用 [CPython graphlib](https://github.com/python/cpython/blob/v3.11.5/Lib/graphlib.py)（PSF-2.0，随项目既有 Python 3.11.5+ 运行时）校验和排序，保留同层声明顺序；LangGraph 与原 SQL 回执继续负责执行和恢复。Xiaox 宿主仅在原 SQL CAS 绑定增加产品控制约束：全部 MCP 操作每任务最多 1024 次；最多 32 条语义摘要识别连续 8 次、周期 1–4 的重复调用与相同结果。新的业务结果或原异步回执进展打断循环，重复轮询不算进展也不被误判为循环。触发后停止新规划、保留在途/审批等待/未知结果和原完成回执；重新授权不重置次数或已触发的停止原因。费用预算的各来源及别名取最小值，普通批准、澄清和恢复不能扩额，非法显式额度拒绝执行。以上是依附 Codex、LangGraph 和任务账本的产品约束，没有新增规划器或运行时；本地受控回归不能替代真实模型、生产并发和长周期验收。

层级分解由同一 Codex SDK/App Server `0.171.0`（Apache-2.0）自行决定是否拆分、如何细化和何时停止；原工具目录自动暴露 `task_plan_read`、`task_plan_revise`，不增加启用开关。严格协议继续使用 Pydantic `2.13.5`（MIT），依赖校验使用上述 graphlib 和现有 PlanGraph，执行继续使用 LangGraph、AgentToolExecutor 与 SQLAlchemy 原账本。新增代码只绑定本产品不可变原目标、父子身份、局部版本 CAS、适用权限和原业务回执：通用工作流组件不能替代这些业务约束，因此保留这一层适配，没有新增运行时、调度器或任务数据库。计划状态不等于业务完成；所有必要叶节点的原回执通过后，原 `goal_verifier` 仍独立验收完整目标。48 项实现、模型估计与真实验收边界见[流程 SSOT §11](docs/architecture/PROCESS_FLOW_SSOT.md#11-002-层级任务自主分解与统一内核衔接)。

会话连续性复用 [LangChain 1.3.14 SummarizationMiddleware](https://github.com/langchain-ai/langchain/tree/01d8481ae3d457ec3751cbb0331ea3a4b720fa90/libs/langchain_v1)（MIT）及上述 Core 1.5.3，宿主压缩入口覆盖普通及流式模型调用，预留输出和工具 schema，保存完整原文的已覆盖游标；摘要失败不伪造覆盖。跨进程文件互斥使用 [filelock 4.2.4](https://github.com/tox-dev/filelock/tree/4.2.4)（MIT，统一跨进程锁依赖版本）。SQLAlchemy 事务管理会话 revision、删除标记和整轮回执，JSON 只作为可重建投影；历史通过授权游标分页读取，保存失败仅重试原回执。

正式业务工作流使用 [LangGraph 原生检查点](https://docs.langchain.com/oss/python/langgraph/checkpointers)（核心 1.2.10、checkpoint 4.3.0、SQLite 3.1.2、Postgres 3.1.1+xcagi.1，MIT，源码与许可见 `packages/xcagi_langgraph_*`），在原 run 内恢复参数澄清、审批和安全步骤。通用自然语言任务恢复原 Codex thread，保存的原始目标与补答不变；新动作和已冻结工作流各自沿原权限与审批执行。运行快照 CAS 不代替执行租约，队列继续使用现有条件更新、租约及未决效果核对。DatasetRag 保留答案来源与查询范围；批量导入先读取已执行文件回执，只处理原授权范围中的未完成项。未知写入保留待核对。

统一执行入口与任务状态继续复用上述 LangGraph、SQLAlchemy 和现有 task/run/step、审批、轮次回执组件。`domain/task_lifecycle/machine.py` 定义状态类型与合法迁移，AgentRun 和执行队列的内存/SQL 保存入口共用该规则；兼容名称仅在原 adapters 中映射。规划就绪保留 queued，审批与补答先以原快照 CAS 入队，执行前再保存 running；同态队列回执不清租约。安全重启恢复与独立核验结算分别复核原检查点、租约或被冻结的回执，普通保存不能借这些例外重开 unknown。产品适配只约束原授权、身份与业务证据，不新增状态引擎或调度服务。复用与对照来源如下，具体缺口和未完成的验收见 [流程 SSOT §2.2](docs/architecture/PROCESS_FLOW_SSOT.md#22-统一执行入口与任务状态实现与证据边界)。

执行、审批、核验、交付分别读取原执行回执、审批证据、独立核验检查点和原消息提交回执；界面可同时呈现执行完成与核验未通过。四维投影及原会话交付摘要是本产品的身份绑定适配，现成工作流组件不能代替这些业务事实；继续使用上述固定版本的运行时和 SQL 事务，不引入通用状态机或另一执行器。交付失败仅恢复原消息，`delivered` 不代表已读或客户签收。

原生轮次仍由固定 Codex SDK/App Server `0.171.0`（Apache-2.0）执行。宿主的 `xiaox.lifecycle.v1` 只在原 Run JSON 与事件中保存 thread/turn/item 的身份、原生状态和回执摘要；原 SQL CAS 同时提交观察版本和历史，SDK 事件不决定业务成功。派发意图先落库，提前到达的 MCP 调用在观察到原生轮次后补齐关联；原始重复事件没有第二次状态写入或 SSE 发布，冲突终态不能覆盖已存事实。宿主反馈次数与原生 turn ID 分开，模型无进展与修复次数继续消耗原任务预算，不把最终 JSON 文本当作执行指令。没有完整终态的原生流保留最后观察事实，业务未知仍按原回执核对，不伪造终态；任意乱序补齐、真实供应商、四端和长时运行分别验收。56 项实现与验收索引见上述流程 SSOT §2.2。

| 缺口对应能力 | 固定来源与许可 | 本次使用方式 |
|---|---|---|
| 持久执行、原步骤恢复与审批中断 | 上述 LangGraph 1.2.10 / checkpoint 4.3.0，MIT | 使用仓库内已吸收实现，接通原 run；不把检查点解释为外部写入恰好一次。 |
| 并发准入、版本比较和原子回滚 | [SQLAlchemy 2.0.51](https://github.com/sqlalchemy/sqlalchemy)，MIT，`uv.lock` | 复用事务、唯一键和条件更新；owner/tenant/Mod 与原 task 身份是产品侧必须保留的适配。 |
| thread/turn/item 状态和只读恢复语义 | [OpenAI Codex](https://github.com/openai/codex/tree/1145028ae47e8119955323d38ce34122d418f951)，Apache-2.0，固定提交 `1145028ae47e8119955323d38ce34122d418f951` | 通用 Agent 直接运行固定 SDK/CLI 0.171.0；本表所列旧提交仅为其他消费者的语义对照。item 结束不等于业务目标完成。 |
| 外部副作用重试与未知结果边界 | [Temporal Python SDK 1.36.1](https://github.com/temporalio/sdk-python/tree/1.36.1)，MIT | 参考持久活动和幂等约束，继续使用现有执行队列；不引入 Temporal 服务或声称复用了其完整服务端能力。 |
| Web 流式解析和原回执展示 | [eventsource-parser 4.1.3](https://github.com/rexxars/eventsource-parser)，MIT，`frontend/package-lock.json` | 继续使用现有 SSE 组件；修正消费侧的受理、等待、未知和完成判断。 |
| Redis 回放与租约协议回归 | [fakeredis 2.41.0](https://github.com/cunla/fakeredis-py)，BSD-3-Clause，开发依赖固定 `fakeredis[lua]` | Lua extra 执行现有租约脚本；CI 必须安装，缺失时报错而非跳过。仅用于协议回归，不代替真实 Redis 服务的恢复验收。 |
| 手机离线队列和请求身份恢复 | [Drift 2.35.4](https://github.com/simolus3/drift)，MIT，`mobile-flutter-poc/pubspec.lock` | 复用现有 SQLite/outbox 及迁移机制保存原 turn；已发送任务只能读取原回执。 |

SQL 状态事实源的候选实现沿用 `uv.lock` 锁定的 SQLAlchemy 2.0.51（MIT），没有新增依赖。worker 内只查询实际绑定的执行队列，其他状态查询使用显式配置的 canonical queue，禁止扫描任意已实例化仓库；run、task 与 queue 必须使用当前同一 HOST SQL 绑定。同一 run 的快照 CAS 约束版本写入，task 执行字段从持久 run 派生，旧快照保存保留已落库的模型回执；任务列表、详情和状态流在独立只读事务内读取一致快照，缓存绑定实际读取的数据库，读取失败或快照失效拒绝发布结果。本地 scoped SQLite 验证与 PostgreSQL、正式 CI 的待核项分列于上述流程 SSOT；旧员工 JSON 的收敛及功能迁移继续由 A01 验收。

通用开源运行时不能替本仓决定授权主体、审批计划指纹、父子任务归属或业务写回凭证，因此这些校验保留在现有接缝中。缺少原回执时保留 `unknown`；本地测试不代表真实模型、移动端构建、生产 PostgreSQL 或已部署产品验收。

005 观察与反馈复用上表 Codex、LangGraph、SQLAlchemy 及既有 [OpenTelemetry Python 1.45.2](https://github.com/open-telemetry/opentelemetry-python)（Apache-2.0，版本见 `uv.lock`），不安装 Claude Agent SDK、Temporal 服务、LangSmith、DSPy 或 MLflow 作为并行执行/事实系统。统一 Observation 与 SQL 原回执的绑定属于产品授权和证据适配；消费租约、事务、唯一键、持久窗口均使用现有 SQLAlchemy 和原表。前端失效游标沿原 SSE/REST 组件自动恢复同一任务，工具观察故障不会重新执行业务。

持续学习沿用 NeuroBus、OnlineLearner 和仓库内 Retort Engine `0.4.0` 的现有职责；本候选把 JSONL 写入与旧独立学习守护循环收敛到原 SQL 账本和 dispatcher 恢复 tick。学习分区、原决策归因、原任务隔离和证据约束是通用学习库无法替产品决定的薄适配。候选模型不会覆盖活动模型；缺少原行为概率、独立结果或 Codex 与三类处理器策略之间的实际归因时不推广。Retort 原发布链保持，端到端学习接缝、真实张量训练及长周期效果不以单元测试替代。完整 48 项实现与未闭合边界见 [流程 SSOT §2.5](docs/architecture/PROCESS_FLOW_SSOT.md#25-005-观察与反馈稳定性原账本接线与验收边界)。

010 分解质量继续复用上述固定 Codex 0.171.0、LangGraph 1.2.10、SQLAlchemy 2.0.51、OpenTelemetry 1.45.2 与既有 NeuroBus、OnlineLearner、Retort 0.4.0；版本和许可沿原依赖记录，没有新增依赖。11维评价只是原任务账本的证据投影，计划语义、业务权限、独立签名与样本归属属于产品侧薄适配。原独立验收脚本使用 Python 标准库 math/Decimal（PSF-2.0）的精确配对计算，原 capability-trainer 继续使用已锁定 promptfoo 0.126.0；本轮未引入另一学习或评价服务。原goal_verifier在业务执行前冻结逐项义务并独立复核，原SDK仍负责决策分解；Retort宿主策略仅改经批准的UTF-8源码literal，每个在途任务保留原策略。缺少原SQL试验来源读取能力或真实SDK候选试验时BLOCKED，配置命令声明不能替代证据。逐项实现与尚未完成的模型优化、发布授权和真实长稳验收见[流程 SSOT §2.7](docs/architecture/PROCESS_FLOW_SSOT.md#27-010-分解质量与持续进化同源证据和候选边界2026-11-30)。

RP10 动态重新规划复用原 PyTorch/OnlineLearner 和 Retort Engine 0.4.0（仓库内原组件）及 GEPA 0.1.4（MIT）构建有界候选。真实 CPU 验证固定使用 PyTorch 2.13.0+cpu，满足已有 `torch>=2.13.0` 依赖，不引入另一训练服务；PyTorch 本体为 BSD-3-Clause，CPU 分发中的第三方许可沿 wheel 的 SPDX/NOTICE 保留。原三路路由与五类重规划 critic 用明确 purpose、特征和动作协议隔离；critic 只估计已观察局部结果，真实局部标签缺失则不训练。原 SQL 决策前快照、撤销血缘、根任务 pin 和业务授权是通用学习库不能替本产品决定的薄适配。局部验收条件随原修订冻结，观察在原验收结束事务保存并重读原模型、子回执及文件来源；同一学习消费者按原根任务划分训练与至少20个独立留出根，恢复保持准备批次身份，权重仅作为待批候选。Retort 只优化实际宿主的单一策略常量，审批、CI、发布及独立生产验收继续原流程。48项工程落点和未闭合条件见[流程 SSOT §2.8](docs/architecture/PROCESS_FLOW_SSOT.md#28-rp10-动态重新规划的学习与持续进化2026-11-30)。

企业认知继续复用上述 SQLAlchemy 2.0.51（MIT）的事务、提交事件、唯一键和条件更新，Pydantic 2.13.5（MIT）的共享接口契约，以及 LangGraph 1.2.10（MIT）的原任务审批执行；版本以既有锁文件为准，没有新增通用状态机、消息总线或记忆数据库。NeuroBus、strategic plan、持久目标与执行后核验、Business Harness 与 MemoryV2 都从现有入口接入。产品适配仅处理原业务 ID/权威来源、tenant/actor/Mod 权限、投影过期、目标与动作绑定和证据引用；通用组件无法决定这些本产品业务语义，因此保留这些适配。接口、实体清单与验收边界见[流程 SSOT §2.3](docs/architecture/PROCESS_FLOW_SSOT.md#23-企业认知权威状态--经营目标--原任务执行--指标证据)。
普通 Conversation API 与 Codex 入口共享授权 SQL 历史，当前输入按 `turn_id` 排除，不重复混入内存副本；缓存读取、每批摘要与最终模型调用前重核会话 revision，拒绝已撤回的旧快照。澄清保留原任务中的完整已接受问答，将其作为必须完整保留的原任务输入；窗口不足则停止本轮并保留原等待任务，不截掉早期范围，也不删除业务工具。行为对照 [Codex `1145028` 的 retained answers](https://github.com/openai/codex/blob/1145028ae47e8119955323d38ce34122d418f951/codex-rs/core/src/tools/handlers/request_user_input.rs)（Apache-2.0，其 Guardian 功能启用时独立持久化答案）；未移植 Rust 运行时。规划目录只省略与完整 JSON Schema `required` 完全相同的重复说明，保留本地引用、条件、嵌套约束及全部动作。

所有准入入口在原子发布前保存完整授权摘要；普通重复请求、并发败选及管理端原回执读取均重新核验当前权限，范围冲突的拒绝记录不能被发布为新任务。员工审批和执行共享当前工具调用身份，不能复用父调用的审批。会话续期、工具输出补充等可变上下文不解除已完成或未知写入的证据保护，规划换代仍要求原快照 CAS。正常等待审批与未知副作用分别保留状态，两者都不能重新派发；多设备回读只确认原请求、原服务和已知子任务，单个子任务完成不能消除整单未知。联合事务测试维护在 `FHD/.github/workflows/ci-cd.yml`，同步生成根工作流，PostgreSQL 专项成功是 `backend-test` 的必要条件。

任务投影缺失或滞后时，从当前授权 owner、tenant、Mod、session、revision 下的持久原任务回读；多个等待任务须绑定具体任务卡，读取失败不会转成新任务。暂停恢复与重试共用持久化 `SessionBook.effects` 核对，队列状态与恢复账本仅在执行租约 CAS 成功后共同提交。队列已停止而业务记录尚未同步时，API/SSE 保留待核对或失败，已完成业务回执不被改写。核验三轮后仍缺项的可重试任务保留聊天指针，用户新请求经原 SQL 入队接续；结果 GET 不自行重启循环。SQLite 和受控模型回归不替代真实模型、PostgreSQL 多 worker、各操作系统及长时运行验收。

对话撤回参考 [Temporal Saga v1.40.0](https://github.com/temporalio/sdk-java/blob/v1.40.0/temporal-sdk/src/main/java/io/temporal/workflow/Saga.java)（[Apache-2.0](https://github.com/temporalio/sdk-java/blob/v1.40.0/LICENSE)），复用现有 ELT 行级回滚和回执。服务端先核对写入归属及补偿范围，按倒序撤销，收齐回执后再按会话版本截断历史。

企业专属客服复用 [APScheduler 3.11.3](https://github.com/agronholm/apscheduler/tree/3.11.3)（MIT，版本见 `uv.lock`）触发 IM 待处理消息恢复，沿用现有数据库记录和 MODstore 账号授权。产品知识复用 BM25S 0.3.16（MIT）与现有引用组件，内置公开指南。扩展资料使用专用只读密钥 `XCAGI_ENTERPRISE_CS_KB_KEY` 及公开元数据过滤。

主动提醒的外发适配复用 [Apprise 1.13.1](https://github.com/caronc/apprise/tree/v1.13.1)（BSD-2-Clause，确切版本见 `uv.lock` 的可选 `proactive-push` 依赖），记录与渠道结果复用 SQLite 事务及既有跨进程锁。当前交付仅为服务和 `scripts/ops/publish_proactive_event.py`：必须指定租户；本地事件记录不等于站内通知已送达，业务事件生产、站内 UI 与真实渠道验收尚未完成。已成功渠道不重复投递，失败渠道可重试；进程中断留下的未知投递结果需人工核对，不能宣称外发恰好一次。

[Apache-2.0](LICENSE)；商业约定见 [COMMERCIAL_LICENSE](COMMERCIAL_LICENSE.md) 与 [LICENSING](docs/guides/LICENSING.md)。安全反馈和配置规则见 [SECURITY](SECURITY.md)。
