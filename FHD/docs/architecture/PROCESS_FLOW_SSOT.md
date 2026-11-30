# 业务流程与交付流程 SSOT（AGI 编排的流程唯一真相源）

> **本文件为 XCMAX「工作流程 + 交付流程」的唯一真相源（SSOT）**，供 AGI 编排（Agent Orchestrator / Workflow Engine / NeuroBus 事件驱动）消费。
> 本文件约束跨组件职责与迁移验收；账号授权、事件、版本和发布仍分别服从已登记领域的规范。实现现状以指定提交的源码与实际回执为证，文档不能覆盖运行事实。
> 最后更新：2026-11-30（本轮 §2.1–2.2 执行入口、状态、回执与恢复收敛）· 登记：[SSOT_INDEX.md](../SSOT_INDEX.md)（领域 `process-flow`）。§2.2 保留集成候选的执行入口与回执契约，§2.3 保留企业认知候选；其他业务域未重新验收。§9 的 2026-11-21 源码核查基线为 [main@171418352d24667a7123b6556c55bad445ef3440](https://github.com/42433422/XCMAX/commit/171418352d24667a7123b6556c55bad445ef3440)，当时的开放候选身份见 §9.3。

---

## 1. 目的与范围

本文档定义 XCMAX（FHD 企业桌面 ERP + AI 员工平台）的**业务工作流程**与**对外交付流程**，作为 AGI 主导编排时的流程基线。目标是让每一段业务链路上升为可触发的 `WorkflowDefinition`，并使 AGI 能回答三个问题：

1. **观察**：某张单据/某个业务对象当前处于哪个环节？
2. **决策**：下一步有哪些合法动作、各自风险等级、是否需要人签核？
3. **执行**：动作由谁触发（LLM 编排 / 事件驱动 / 人工），落库何张单据？

范围：**业务域状态、跨域编排、组件权威归属及迁移验收**。CI/CD 与合入顺序见 [CI_SSOT.md](../../../docs/CI_SSOT.md)，自治运营见 [autonomy.md](../../../docs/autonomy.md)。§9 的历史核查仅核对源码与规范，未执行真实业务或重跑候选 PR 的测试；§2.2–2.5 的候选实现与分支回归分列记录，不替代 main 合入或生产验收。

## 2. 基础设施盘点（基线可定位的实现）

| 组件 | 现状 | 代码位置 |
|------|------|---------|
| 工作流模型 | ✅ Definition / Run / RunStep 三表 + 状态机 | `../../app/db/models/workflow.py` |
| 审批流 | ✅ Flow / Node / Request / Record / Delegation（含委托） | `../../app/db/models/approval.py` |
| 领域事件总线 | ✅ NeuroBus 域事件（ocr.completed 等） | `../../app/neuro_bus/bus.py` |
| 风险门禁 | 服务端风险策略、硬边界与审批证据；不能简化成仅 low / medium | [AutonomyGuard](../../app/domain/autonomy/autonomy_guard.py)、[风险注册表](../../config/risk_actions.registry.json) |
| 单据状态机 | 各域保留独立生命周期，跨域投影按 §5 核对 | 各 `app/db/models/*.py` |

已有 [WorkflowDefinitionAppService](../../app/application/workflow_definition_app_service.py)、[库存事件处理器](../../app/neuro_bus/domains/inventory_domain_handlers.py)、[财务事件处理器](../../app/neuro_bus/domains/finance_domain_handlers.py) 和 [月报调度](../../app/application/monthly_report_scheduler.py)。定义、事件触发和任务执行属于不同层；可定位这些实现不等于任意业务流程已经贯通或已验收。

### 2.1 智能对话与业务工作流的唯一执行链

新聊天、语音/compat 聊天、员工对话与协作上下文、群聊模型回复、agent 型员工和自然语言 `/api/agent/runs` 共用 `agent_runtime.gateway` 与固定本地 Codex `0.171.0`。独立路由同时绑定已验收的请求别名、实际响应模型和网关协议；禁止故障转移与响应身份纳入资格，LiteLLM 路径逐次核对原始零重试/零换模计数，标准 Responses 不盲发非标准参数。新任务的配置或独立模型资格证缺失时明确阻断；已经持久化的计划、审批和澄清仍在原任务恢复。只读回复保留空工具范围；群聊子请求绑定已保存的原消息，不能以客户端字段扩权。

宿主首次保存原请求、约束、授权附件及来源摘要，不先生成完整计划。Codex `0.171.0` 是唯一通用模型工具循环：发现能力、取得完整 ToolSpec 与 `schema_digest`、执行当前动作、观察原回执、继续或纠正。原 SQL 任务和 AgentOrchestrator 为动作登记子任务，审批绑定原参数与工具合同；正式业务图继续由 LangGraph 处理依赖、分支和检查点。通用 Planner、整图修复、执行前覆盖审核、员工/浏览器第二模型循环与 `execute_plan` 均已移除。

A01 的外围入口只适配身份、输入和回执，不拥有独立重派循环。管理端员工只调用一次原适配器；开发 CLI 验收失败保留第一次输出与工作树，不自动再次执行。附件兼容入口只读取当前账号已授权工件的固定预览，文件语义与动作选择仍交同一 Runtime；新上传继续由原附件准入核对归属与内容摘要。

Codex、Claude、Cursor、Trae 的外部执行原语通过同一 `super_employee.execute` 注册动作进入固定计划，保留有效管理员会话、原凭据与工具范围，并由原核心审批参数；工厂能力不能替代审批。桌面队列绑定原 run/step/call、账号、设备和载荷摘要，领取时重新核验，桌面只执行该次已批准调用。手机原加密载荷保持密文，审批等待与原中继查询沿同一请求恢复。受理回执只表示排队；后到结果由原核验与恢复机制回读，不能重派或仅凭 ACK 把任务完成。外部工具完成回执的核验不等于代码、部署或业务产物已通过验收。

员工连续性的新任务将已注册动作映射为固定 `PlanGraph`，由 `AgentOrchestrator` 的原 SQL 记录、权限、审批与恢复处理；每次执行及恢复均重建员工原参数门。`.xcmax/employee_task_ledger.json` 仅保留历史读取和独立验真，不再保存新执行状态或运行 `tools/*.py`。旧 `split/handoff/chain/compress`、局部 `execute_limit` 和无法绑定原 SQL run 的恢复请求明确拒绝自动重放，不能把旧 JSON task_id 猜成新任务；原核心的员工协作 DAG 与注册交接仍使用原父子回执。历史协议退休的负控不计作其原业务能力继续运行的证据。

每轮动作结束后，独立业务核验先回读 SQL、文件或同会话页面事实；无工具的目标审计再核对原始请求、全部持久补答和当前证据。报告与原目标及证据摘要绑定，缺口返回同一 thread 继续，执行—核验最多三轮。审计按规模分配输出预算，格式错误或截断只重试一次，并受原任务剩余时限/模型调用数/费用控制。等待输入、审批、活动调用、未知效果或用量不明优先暂停；动作成功、模型结束或最终回复丢失都不自动完成原目标。

令牌、记忆召回、工作簿产物和浏览器会话绑定原父任务、主体、租户、Mod 与员工范围。记忆/历史只提供可追溯上下文，不能改变授权；补答累积进原账本而不覆盖目标。浏览器/AIOPEN 写动作必须具有原观察与后置条件，同会话只读回查才可验证；单动作子任务不能提前关闭父浏览器会话。Excel 读写、公式存储及数值重算采用各自真实证据，不推断未运行的计算。

确定未发送的连接故障与明确拒绝的限流可有限退避，未知写入与未知计量仅核对原回执。审批通过后，后台 dispatcher 从原子任务的确定回执登记一次父任务续接，恢复同一 thread；GET 只更新可读投影，不触发执行。正式工作流的确定性重试仍遵守原工具契约，补偿只按工具已声明的回滚能力执行。

保留的宿主公共模型入口按认证账户限 60 次/分钟、租户限 600 次/分钟（可用 `XCAGI_MODEL_CALLS_PER_MINUTE` 与 `XCAGI_TENANT_MODEL_CALLS_PER_MINUTE` 覆盖），进程并发上限默认 32，单账户/供应商连续 5 次瞬时失败后熔断 30 秒；工具入口按租户/动作限 120 次/分钟，单进程并发上限 32、单租户上限 16、单租户动作上限 8，连续 5 次瞬时故障后按租户动作熔断 30 秒。生产/预发布要求 Redis 分布式速率限流；Redis 不可用时限流门禁 fail-closed；并发闸门和熔断在每个应用进程内生效。固定 Codex 路径的模型预留、usage 结算、未知计量和Codex 跨轮累计活跃时限（不含审批等待及独立后台业务 worker；后者保留原工具超时与租约）服从 [运行时合同](../../README.md#固定本地-agent-执行器)，不借用旧入口的成功状态。

短期会话历史按用户、租户、Mod 与会话隔离；可召回个人记忆跨会话共享，但仍按用户、租户和 Mod 隔离。向量记忆最多保留 90 天/400 个片段，并在写入或召回时物理清理过期/超额片段，单次模型上下文最多 120 条、48,000 字符。凭据在记忆存储与模型上下文中脱敏；附件记忆只保留名称、类型和大小。线上业务查询不再由旧 slot 路由或直达处理器短路，没有已授权的动作契约时不执行。离线模式只开放原有受限本地业务处理，不提供普通离线大模型问答。代码、模型回复或 checkpoint 状态都不是业务成功证据；验收须以原始场景核对业务读回。

### 2.2 统一执行入口与任务状态：实现与证据边界

任务复用现有 `AgentTask → AgentRun → AgentStep`、LangGraph 检查点、SQLAlchemy 仓储、审批工作台和聊天轮次回执。`create_unified_task` 与注册能力共用 `publish_task_run`；旧 `start_run_from_plan` 也先原子登记原 run，再由唯一创建者执行。相同键和内容读取原回执，参数、动作或授权范围改变则拒绝复用。显式续接仍可生成下一 attempt，子任务不能抢占父任务的活动 run。具体开源版本、许可和参考协议见 [README](../../README.md#许可证与安全)。

聊天兼容入口在现有 `planner_compat.runtime` 完成同一轮执行和跟踪；共享 SQL 快照归 `worker_repository`，审批到期事务归 SQL 队列仓储，内存与 SQL 共用队列模型投影，调用回执归 `trace_payloads`。归并后删除原五个模块，不保留同名兼容层；事务顺序、原调用身份与超时后已准入任务的读回语义保持。

状态类型与迁移规则归 `domain/task_lifecycle/machine.py`，AgentRun 与执行队列的内存/SQL 仓储都在持久化前校验。兼容词 `planning/retrying` 映射为当前 running 阶段，`waiting_user/completed` 映射为 `waiting_approval/succeeded`；业务子步骤与核验状态保持各自含义。已规划但未执行的任务保持 queued，审批、澄清和暂停恢复以原快照 CAS 保存合法等待或 queued，再由原执行入口保存 running。`waiting_approval/waiting_input/waiting_auth/paused/blocked` 保留等待原因；`unknown` 无须附带额外 metadata 也禁止普通保存重开。`succeeded/completed/failed/timed_out/cancelled/rejected` 的迟到写入不能改写已确认状态；安全失败续跑、过期执行检查点恢复及独立业务回执结算分别使用原验证事务，不是普通保存的放行开关。

任务详情和摘要以 `run_state_dimensions` 从同一 SQL 账本证据投影四类独立状态；生命周期 `status` 保留调度和控制语义。Run JSON 保存四维读模型，Task 的 `metadata.state_dimensions` 支持列表/SSE；反序列化始终按原证据重建，不接受外部自报状态。对话和工具结果信封将四维放入独立 `state_dimensions` 对象，避免混入原业务结果分类；子任务的此派生视图不参与原执行证据摘要。

| 维度 | 权威事实与边界 |
|---|---|
| `execution_status` | 原工具回执、子任务事实及实际执行阶段；完成表示执行器已产出结果，不等于业务核验通过。未知效果继续保持 `unknown`，核验超时不抹去已完成执行。 |
| `approval_status` | 原等待步骤、审批凭据、参数摘要与拒绝/过期记录；补充输入、授权等待或等待子任务不自动成为 `pending`。展示已批准不替代执行时重新校验权限与原审批。 |
| `verification_status` | 已绑定原调用的独立核验报告和目标核验检查点；`failed`、`inconclusive`、`pending`、`blocked` 分开表示未通过、无有效结论、可恢复等待和门禁阻断。 |
| `delivery_status` | `ready` 只表示可交付；原会话消息提交后，按 user/tenant/Mod/session/revision/turn/run 与冻结结果摘要保存 message IDs 才记 `delivered`。此状态不代表已读或客户签收。 |

核验与交付更新复用现有 CAS，普通迟到保存不能删除已提交的其他阶段证据。消息已提交但交付账本 ACK 丢失时，只读核对原消息摘要并补回交付回执；失败重试不重跑模型或业务工具。验证入口为 `test_run_state_dimensions.py`、`test_state_dimension_consumers.py`、`test_xiaox_chat_delivery.py` 及任务展示回归；代码验证、正式 CI、主干合入与生产实证分别记录。

异常分类与恢复动作由 `domain/task_lifecycle/failure_protocol.py` 在上述回执语义上统一判定：`failure_kind` 记录原因，`recovery_action` 记录下一步，`retryable/outcome/reconciliation_required` 保留兼容投影。工具异常、步骤边界、受控修复、补偿和模型诊断消费同一判定；程序错误不获得重试许可，已派发且效果未知时优先核对原回执。只读性来自宿主 ToolSpec 与本次调用范围，不能由模型或返回体自报；模型调用另须保留原计量回执与预算约束。

补偿按受信工具注册表逆序处理，沿原权限、预算、步骤身份和独立核验执行。未开始、等待审批、已尝试但未核验及确认成功分别保留；只有核验通过才写入 `compensated_node_ids`。恢复读取原补偿步骤，未知效果不再派发，历史结果随原 run 持久化。补偿成功不改变原任务失败结论，已撤销的前置步骤不能沿旧计划恢复或重试，后续工作须基于当前业务状态新建任务；目标缺口修补继续使用原 Xiaox 核验反馈，不能把核验失败解释为撤销所有已确认业务效果。专项入口为 `test_failure_protocol.py`、`test_step_execution_errors.py`、`test_compensation.py`、`test_readonly_tool_retry.py` 与原模型网关回归；生产长时、真实模型及客户端验收分别取证。

本次以代码和可重复回归核对以下缺口；这是入口与状态的审计范围，不是全仓业务域成熟度评分。

下表 A03 行记录 SQL 持久化事实源的候选代码与本地 scoped SQLite 验证入口；PostgreSQL 与正式 CI 待核。沿用 `uv.lock` 锁定的 SQLAlchemy 2.0.51（MIT），没有新增依赖或第二套状态仓库。

| 缺口 | 当前实现 | 验证入口 |
|---|---|---|
| 任意已实例化仓库可用同一 run_id 覆盖权威审批状态 | A03 候选代码：`locate_task_execution` 在 worker 内只查 dispatcher 实际绑定的 queue，其他场景查询 `get_task_execution_repository()` 的 canonical queue；测试显式绑定，不按存活仓库或 pytest 环境改变查询语义；缺行或 SQL 故障不回退其他数据库 | 本地 scoped SQLite：`test_task_execution_authority.py`，含重开数据库、真实 worker 作用域、同键异库与读错拒绝；PostgreSQL/正式 CI 待核 |
| run/task 与 queue 分属不同数据库仍认领任务 | A03 候选代码：复用现有 HOST SQL 绑定，在 dispatcher 初始化与认领前核对运行、任务投影和队列同源；拒绝异库及 SQL/内存混接 | 本地 scoped SQLite：`test_worker_repository.py`；PostgreSQL/正式 CI 待核 |
| 跨 run 的快照 CAS 或 task 保存另写执行事实 | A03 候选代码：CAS 的原、新 run_id 必须相同；task 执行字段从持久 run 派生，核对任务身份与版本，已读操作仅修改受控展示字段 | 本地 scoped SQLite：`test_agent_task_admission.py`；PostgreSQL/正式 CI 待核 |
| 列表、详情与状态流拼接不同提交版本 | A03 候选代码：task/run/queue/控制命令使用同一独立只读 SQL 快照；SQLite 显式事务并启用 query_only，PostgreSQL 使用 REPEATABLE READ READ ONLY；既有回执补写先完成，读取失败或快照失效拒绝发布结果；SSE 缓存键与实际快照使用同一固定数据库绑定，切库不能污染另一数据库的缓存 | 本地 scoped SQLite：`test_agent_state_snapshot.py`、`test_agent_task_scope_queries.py`、任务路由回归；PostgreSQL/正式 CI 待核 |
| 旧 run 快照覆盖已落库的模型调用回执与费用摘要 | A03 候选代码：在原 run 写锁及身份边界内合并同一调用的回执，拒绝冲突，重复观测不重复计量；调用量、已记账量与已有输出摘要从保存的回执派生，累计费用保留已计子任务成本 | 本地 scoped SQLite：`test_agent_model_receipt_persistence.py`，两个独立 engine 读写同一文件；模型与子任务预算回归；正式 CI 待核 |
| 同一 task 的并发创建和旧 plan 先查后写导致重复执行 | 现有 SQL 事务原子登记 task/run；败选者只读；失败整体回滚 | `test_agent_task_admission.py`：独立 session、真实副作用计数、普通/续接/子任务 |
| 迟到保存抢占 active_run 或复活终态 | task 投影检查 attempt/run/version；持久补答与原任务续接须通过原快照 CAS，普通迟到保存不能替换新代或终态 | 同上及 `test_codex_goal_lifecycle.py`，内存与独立 SQLite 仓储 |
| 失效 worker 写入副作用账本、过期租约把未知写入重试 | 认领、状态及副作用登记使用同一 owner/版本条件；未知写结果保留 `unknown` | `test_task_execution_repository.py`、`test_native_task_recovery.py` |
| AgentRun 绕过状态图、业务投影改写终态、CAS 更换原 run/task 身份 | 保存及业务结果投影后核对共享迁移，保留已绑定任务；CAS 拒绝不落候选事件、输出或 task 投影；重试、重启与回执投影须复核原证据 | `test_agent_run_state_machine.py`、`test_agent_resume_state_machine.py`、`test_stale_run_reconciler.py`、`test_xiaox_control.py` |
| 重复状态清空执行租约、重复失败再次入队或审批期限被延长 | 规范化别名后同态幂等返回；原 owner、attempt 和期限仍须有效，状态历史及副作用不变 | `test_task_execution_repository.py`、`test_task_dispatcher.py` |
| paused/blocked/input 被压成失败或审批，接受回执被当完成 | 共用 `domain/task_lifecycle` 归一化与嵌套回执判定，等待态没有 finished_at | `test_task_dispatcher.py`、`test_task_lifecycle_acceptance.py` |
| 注册能力绕开统一登记，重复模型调用创建新 run | 复用统一发布和可信 turn/call 身份；只有原子赢家调用原执行器 | `test_registered_capabilities.py` |
| 员工写审批只有提示文本，没有可恢复原 run | 从现有工具契约准备计划，登记原 run 并绑定审批；不同 call 使用不同审批身份，旧审批先只读核验；gate 回执进入同一结果管道 | `test_employee_runtime_write_approval.py`、`test_codex_employee_entry.py` |
| 审批通过后 queued/unknown 被误报取消或新建审批 | 读取原 plan/run/审批；等待和待核对保持原身份 | `test_approval_persistence.py`、`test_approval_workspace_components.py` |
| 执行回执保存失败后提前清理 pending plan | 完成回执持久化后再清理；恢复读取原 run，不重执行 | `test_workflow_plan_store.py`、`test_chat_component_boundaries.py` |
| 模型继续解释待审批/未知结果，并记作员工成功或失败 | 未完成回执立即退出工具循环；指标单列 pending，账本不填完成时间 | `test_codex_employee_entry.py`、`test_employee_runtime_metrics.py` |
| 扩展调用异常或内部 TypeError 后回退再次执行 | 调用前识别签名；已调用异常返回待核对，只有明确未注册才选下一适配器 | `test_workflow_tool_components.py` |
| 手机员工及 LAN 超级员工没有持久 turn，断线后可能重新调用 | 复用聊天轮次准入、保存和结算；相同 turn 返回原回执；服务端绑定实际工具与执行上下文，断线继续保存原调用结果 | `test_mobile_component_boundaries.py`、`test_mobile_super_employee_receipts.py` |
| 普通回复/员工历史不能恢复，SQL 历史范围混用 | 保存只读 turn 回执；带 run 的记录读取原运行并复核 owner/tenant/Mod/conversation/revision | `test_conversation_turn_receipts.py`、`test_conversation_lifecycle.py` |
| Web 暂存任务重复创建、JSON/SSE 断线错标失败 | 复用原 task/run；断线只查原 turn；未知和等待保留原因 | `useCanonicalChatTaskBridge.test.ts`、聊天编排回归 |
| 手机 EOF、自动切服、离线 outbox 导致第二次 POST | 持久 turn/请求键；已发送记录只查原服务器；未完成气泡按自身身份核对 | `mobile_turn_receipt_test.dart`、`offline_store_test.dart` |
| Codex 中继首次响应丢失、超时重排、认领败选仍派发、晚回执覆盖终态 | 原表按授权 owner/relay/客户端请求键唯一准入并支持只读查询；CAS 认领；超时 unknown 不重放；运行中取消等待原回执；密文过期仍保留带键任务的最小身份与状态 | `test_mobile_relay_queue_components.py`、中继 HTTP 回归 |
| 父子回执使用过时快照或跨 owner/Mod 绑定 | 绑定核对完整授权范围；读取已绑定原 child 的当前回执，丢失或越界显示 unknown | `test_employee_handoff_durability.py`、任务路由投影回归 |
| 管理端员工独立 POST 缺少请求身份，重试建立新审计 run | 新请求键接入同一 `publish_task_run`；仅赢家调用原员工执行器，同键冲突拒绝，查询按原键只读回执；Web 保留原键恢复 | `test_admin_employee_admission.py`、管理端员工 Web 回归 |
| 超级员工的已受理回执长期停在 queued，消息列表读取隐含补回复执行 | 精确读取原 turn，并按原 owner/request/task 读取原派工结果；普通消息查询也不再启动 CLI 补回复，只允许静态展示重建和原派工结果查询 | `test_mobile_super_employee_receipts.py`、超级员工组件回归 |

#### 001 ReAct 轮次协议：56 项实现与验收索引

此索引记录本集成候选的职责和可执行验证入口，**不将分支实现、既往 PR 报告或测试文件存在记为主线/生产验收 PASS**。运行证据须绑定最终源码提交、JUnit 和 CI；以下测试文件以 `FHD/tests/` 为根，缩写按文件名检索。原 SDK 负责动态执行循环，LangGraph 负责固定业务图与原生检查点，SQL 原账本负责授权、预算、业务及轮次事实。

| 编号 | 契约与落点 | 验证入口 / 证据限制 |
|---|---|---|
| 001.01 | 原 run/thread/turn/item 与已批准 call 关联；不以反馈 attempt 代替 turn | `test_xiaox_lifecycle.py`：提前 MCP 回调、原调用指纹 |
| 001.02 | 派发意图、原生开始/完成与宿主核验反馈分开 | 同上及 `test_xiaox_runtime_lifecycle.py` |
| 001.03 | 任务沿 `task_lifecycle.machine`；SDK 保留原生状态，适配不改业务枚举 | `test_agent_run_state_machine.py` |
| 001.04 | 原保存/CAS 校验任务转换；跨模块导入在原租约下先持久化 running 再写业务，原事件归约拒绝终态回拨 | `test_agent_state_transition_audit.py`、`test_cross_module_execution_contracts.py`、生命周期专项 |
| 001.05 | 执行/审批/核验/交付从原证据分别投影 | `test_run_state_dimensions.py`、`test_state_dimension_consumers.py` |
| 001.06 | 错误原因与恢复动作沿 `failure_protocol`，核验/预算失败不冒充执行失败 | `test_failure_protocol.py`、`test_xiaox_runtime_completion.py` |
| 001.07 | 缺终态保留最后观察；未知业务/费用不重放 | `test_xiaox_runtime_completion.py`、原回执恢复专项 |
| 001.08 | 退役聊天、Planner 和入口循环；兼容别名只在原适配器归一 | 架构守卫、`test_task_lifecycle_acceptance.py` |
| 001.09 | 固定 SDK 创建/恢复原 thread，原范围文件与 SQL 绑定一致 | `test_xiaox_transport_contract.py`、`test_xiaox_binding.py` |
| 001.10 | 原生 turn ID、授权 generation、宿主 attempt 各自保存 | `test_xiaox_lifecycle.py` |
| 001.11 | Item 身份/类型固定，完整回执摘要冲突拒绝，迟到 started 不回拨 | 同上及 runtime 生命周期专项 |
| 001.12 | 固定 SDK typed notifications，所有已声明身份均先验证 | `test_xiaox_transport_contract.py` |
| 001.13 | MCP 完成只关联已存在且指纹相符的原 call；不授予权限 | `test_xiaox_lifecycle.py`、`test_xiaox_binding.py` |
| 001.14 | 生命周期自然键去重，同一次 SQL CAS 写投影和事件 | 重开仓、并发 writer、重复事件专项 |
| 001.15 | 可观察迟到开始保持终态；相同身份不同终态拒绝 | 任意网络乱序后的正文补齐尚不能由该测试证明；首个 turn/completed 结束流 |
| 001.16 | 删除 final-answer JSON 的宿主执行分支，工具交给原 SDK/MCP | `test_xiaox_runtime_compensation.py`，不增加第二循环 |
| 001.17 | 固定业务图复用原生 StateGraph | `test_workflow_state_schema.py` |
| 001.18 | 节点只返回原冻结计划及结果契约 | `test_workflow_state_update.py`、跨模块合同 |
| 001.19 | 条件分支复用 add_conditional_edges 和原计划校验 | 工作流状态/检查点专项 |
| 001.20 | 审批等待保留原 SQL 状态与图检查点 | `test_workflow_checkpoint.py`；未冒称调用原生 interrupt() |
| 001.21 | 恢复用原图 `stream(None)` 与原 run 回执 | `test_workflow_checkpoint_db.py`；未冒称调用 Command(resume) |
| 001.22 | 使用现有 SQLite/PostgreSQL Saver | `test_checkpoint_bridge.py`；两数据库分别取证 |
| 001.23 | 原生 pending nodes 恢复，成功节点由原回执保留 | 工作流检查点与核验恢复专项 |
| 001.24 | 入口仅授权/参数/结果适配；图与 SDK 各自拥有执行职责 | A01 架构守卫、连续任务/超级员工专项 |
| 001.25 | 生命周期留在原 run JSON，不新增状态表 | `test_xiaox_lifecycle.py`：重开仓读回 |
| 001.26 | 原 run.events 保留版本、前后状态、原生回执摘要 | 同一事务状态/事件回滚专项 |
| 001.27 | 复用完整快照 CAS、generation 和原队列租约 | `test_agent_task_admission.py`、生命周期竞争专项 |
| 001.28 | 任务事务仍为权威；图/队列/交付接缝按原回执对账 | `test_cross_module_recovery_faults.py`，不承诺跨系统单事务 |
| 001.29 | 原 checkpoint key 绑定租户、用户、run、冻结计划 | `test_checkpoint_bridge.py` |
| 001.30 | 模型/工具回执共用 `xcagi.call-receipt.v1` 原记录投影 | 模型回执持久化及统一调用回执专项 |
| 001.31 | 先登记派发身份，未知/审批等待及旧 generation 不派新调用 | `test_xiaox_lifecycle.py`、原调用/worker 专项 |
| 001.32 | 原 SQL 为权威；历史 JSON 只读核对，不自动重放迁移 | `test_continuity_canonical.py`；客户旧数据迁移须实证 |
| 001.33 | 模型中断只查询原 request 和结算，保留原预算 | 原模型网关/运行恢复专项；真实供应商待验 |
| 001.34 | 工具中断读取原 child/call 回执，禁止盲目重试 | `test_native_task_recovery_receipts.py` |
| 001.35 | 原队列租约、检查点与未决副作用恢复 | `test_agent_worker_fault_injection.py`；8h/72h/30d 单独验收 |
| 001.36 | 审批过期、拒绝和迟到竞争沿原快照事务 | 审批/工作区恢复专项 |
| 001.37 | 独立核验续跑保留原候选、已结算回执与业务产物；崩溃恢复的两条合法状态边同事务保存 | `test_goal_verification_recovery.py`：第二写后异常整笔回滚、claim 后未决副作用；不整体导入 #3737 的 Excel/UI 改动 |
| 001.38 | 模型、工具、核验、活跃时长和修复消耗原持久预算；纯额度规则统一在领域 `task_lifecycle.budget` | `test_goal_verification_budget.py`、`test_task_cost_budget.py`、runtime 恢复/进展专项 |
| 001.39 | 当前主体、原 generation、控制、会话及 API Key 在原锁下复核，核验已提交不授予继续发布权限 | `test_xiaox_verification_finalization_controls.py`、binding 并发/撤权专项；原已确认回执保留 |
| 001.40 | 工具循环检测复用原观察；模型无进展比较原目标、事实和候选 | runtime 补偿/进展专项；无工具的正常文字答复不据此判失败 |
| 001.41 | 智能对话沿唯一 gateway 和原 Run 四维投影 | 聊天、状态维度及轮次交付专项 |
| 001.42 | 员工和新连续任务沿原 SQL 执行链 | `test_continuity_canonical.py`、员工执行专项 |
| 001.43 | 超级员工与 relay 返回原 Run 四维事实，外部自报不能覆盖 | `test_super_employee_canonical.py`、relay 专项 |
| 001.44 | 原 SQL Task 标识租户/主体/员工/job，UTC 计划时间冻结为 Run；审批队列同事务发布 | `test_employee_runtime_scheduler.py`、`test_employee_cron_trusted_context.py`：重开、并发、真实副作用；未登记新 slot 的离线补发仍沿既有策略 |
| 001.45 | 父子各保留状态，委派父任务 running 与子任务 queued 不混淆 | `test_admin_employee_admission.py`、父子交接专项 |
| 001.46 | SQL 生命周期先提交再发布 SSE；任务流使用同一只读快照 | `test_xiaox_runtime_lifecycle.py`、`test_agent_state_snapshot.py` |
| 001.47 | 四端消费同一投影契约 | **BLOCKED：需同一已合入 SHA 的四端真机证据** |
| 001.48 | 薄入口不再自行推断业务成功，旧状态定义由原 adapters 归一 | 架构守卫及五类消费者负控 |
| 001.49 | 共享任务转换矩阵与原生生命周期矩阵分别验证 | `test_agent_state_fault_properties.py`、生命周期专项 |
| 001.50 | 相同事件重放不写第二条历史、不重复 SSE/副作用 | 生命周期 SQL/runtime/transport 专项 |
| 001.51 | 迟到 started、冲突身份/正文和终态组合均有负控 | 同上；不将有限矩阵扩大为任意乱序恢复保证 |
| 001.52 | 实际进程中断沿原 worker/SDK 退出专项验证 | `test_agent_worker_fault_injection.py`、transport 子进程专项 |
| 001.53 | SQL flush 后失败、CAS 败选均整体回滚状态与历史 | 生命周期 SQL 专项；PostgreSQL 未配置时保持 skipped/BLOCKED |
| 001.54 | 本地网络/协议故障不重派原模型和工具 | transport/模型网关专项；真实供应商覆盖待验 |
| 001.55 | 同一原请求并发、跨租户/主体/Mod 和旧授权均拒绝错误关联 | SQL 竞争、admin 原子任务与原作用域专项 |
| 001.56 | 原 WG10 J10 使用真实模型与原业务回执 | **BLOCKED：缺当前候选的真实模型路由及同版验收回执** |


定时入口在换轮前核对原 run、queue、task 与 SessionBook.effects。SQLite 使用 `BEGIN IMMEDIATE`，PostgreSQL 原行锁均使用 `NOWAIT`，争用时整笔回滚，不进入已有审批/worker 的阻塞锁序。队列身份不符、队列缺失、未停止租约、步骤 unknown 或未决副作用都保留原任务；纯读取不派发，合法原终态才允许后续已到期轮次。本次本地数据库证据为 SQLite，PostgreSQL 并发与未登记时刻的离线补发不可据此记作通过。

剩余边界必须继续公开：

- 本候选已接入 A01 的新员工/连续任务/超级员工入口及原 SQL 周期任务；客户历史 JSON 和缺少可信身份的旧定时配置只保留核对，不自动派发或虚构租户。实际客户数据的迁移验收仍须逐份取证。
- 普通聊天、手机员工和新 LAN 超级员工请求可按原 turn 查询；新中继请求可按原 relay 与客户端请求键查询。旧客户端未携带稳定键、旧 outbox 未保存原身份、或历史回执已按旧策略删除时，不能凭空找回或自动重建任务；只能停止重发并保留待核对。
- 管理端员工执行必须提供稳定请求键；缺键拒绝为未开始，不再直接调用员工运行器。注册能力及管理端同步路径的原子准入不冒充后台 SQL 队列租约；`_execute_with_durable_lease` 的 metadata 也不是分布式锁。
- Web 管理端不再自动切换到缺少原键回读契约的 market 或旧 Mod HTTP 执行口；新本机入口不可用时明确阻断。已有员工执行器和 Mod 组件仍由新本机入口调用，部署须保持前后端同版。
- 通用 unknown 状态仍需要原工具/执行端的确定回执或人工核对。没有业务供应方的幂等接口和读回凭证，LangGraph 检查点、数据库事务及客户端去重不能证明外部副作用恰好一次。
- Codex 的 thread/turn/item 协议是本次状态对照来源；本仓既有超级员工与中继适配不因此自动获得完整 app-server 协议、所有模型能力或生产成熟度。
- 本地 SQLite/内存并发和 Web 定向测试属于代码、自动测试证据。真实 PostgreSQL、多进程长时间故障演练、项目固定 Flutter 工具链、真实模型/设备及部署同版验收须分别取得证据；未执行项不能记作通过。合入、部署和运行身份以 PR/CI/发布回执为准。

### 2.3 企业认知：权威状态 → 经营目标 → 原任务执行 → 指标证据

本节记录企业认知第二阶段的**候选实现与验收契约**。认知层读取原业务权威源，只维护派生状态、事件游标和目标绑定；业务动作仍由 §2.2 的统一任务链执行。本轮来源为 [PR #3449 的固定提交](https://github.com/42433422/XCMAX/commit/f71246900c1b7141b40c7ba61c654d0b4211d6d7)，沿用已纳入候选的 #3441 原子任务准入。来源祖先、分支代码和本地测试均不代表已合入 `main`、已部署或已通过真实客户验收；合入与运行身份须按最终 PR / CI / 发布证据确认。

#### 企业实体清单与权威来源

以下路径以 `FHD/` 为根。统一引用保留 `entity_type + entity_id`，缓存和访问再绑定 `tenant_id + actor_id + mod_id`；显示编号、员工名称和对话标题均不替代原主键。目录由 `app/domain/enterprise_cognition/catalog.py` 提供，不给原业务对象重新编号。

| 实体类型 | 原唯一 ID 与权威来源 | 可读范围与权限 | 状态含义 |
|---|---|---|---|
| `order` | `sales_orders.id`；`app/db/models/sales.py::SalesOrder`，明细为 `SalesOrderItem` | 本企业；`tool.sales.query` | 保留 `state`、`invoice_status`、`payment_state` 与原履约派生；`order_no` 为业务显示编号，旧 `status` 不替代正交状态 |
| `customer` | `customers.id`；`app/db/models/customer.py::Customer` | 本企业；`customer.view` | 销售订单 `customer_id` 对应的客户；不把购买单位 `PurchaseUnit` 的同号记录当成该客户 |
| `employee` | `ai_employee_profiles.employee_id`；`app/db/models/ai_employee.py::AiEmployeeProfile` | owner 为当前主体，owner 用户属于本企业；`employee.list`；有活动 Mod 时校验其 `mod_id` | AI 员工身份与归属，不把全局 `duty_roster` 编制名单当成当前账号已获授权的员工 |
| `task` | `agent_tasks` 的原组合键 `(tenant_id, user_id, task_id)`；`app/db/models/agent.py::AgentTaskRecord` | 当前主体、本企业；带 active run 时复核该 run 的原主体、租户和 Mod 绑定 | `task_id` 为稳定任务身份，`active_run_id` 为执行尝试；无运行绑定的旧任务仅在宿主范围读取 |
| `fund` | `financial_transactions.id`；`app/db/models/finance.py::FinancialTransaction` | 本企业；`tool.finance.ledger_query` | 一条财务流水的金额、币种和状态；不是银行余额、钱包余额或可支配资金 |

`app/infrastructure/enterprise_cognition_sources.py` 只执行原模型的查询。主体、企业和 Mod 来自服务端认证上下文，不接受模型或 HTTP 参数替换；命中缓存仍重新检查当前 RBAC 和记录归属。缺少资金读取权限时拒绝查询，不能借用写权限或报表导出权限放行。

#### 企业事件订阅与只读状态投影

订阅清单位于原 `config/neuro_bus_events.yaml::enterprise_subscriptions`，由 `app/application/enterprise_cognition/projection.py` 读取；`app/neuro_bus/register_runtime.py` 在真实 NeuroBus 启动路径注册。当前订阅 `enterprise.entity_changed`，以及有完整企业 / Mod 身份的 `order.status_changed`、`order.item_updated`、`customer.updated`、`customer.deactivated`。事件 payload 中的金额、状态或原因均不作为事实写入投影。

原目录中的部分领域事件只有定义，且 `application.customer.changed` 实际指向购买单位，不能直接借其名称证明客户事件已经接通。因此 `app/infrastructure/enterprise_cognition_events.py` 以现有 SQLAlchemy session 事件观察上述五类模型及销售订单明细：仅在外层事务提交后向原 NeuroBus 发布企业、Mod、类型、原 ID 和源表；嵌套事务不提前发布，回滚丢弃对应待发身份。事件失败保留日志，不能把已提交业务改报为失败。观察器不改原业务字段，也不执行任务。

`app/application/enterprise_cognition/projection.py` 将事件转为投影失效标记，再查询权威来源。`EnterpriseStateProjection` 存一张供调用方只读的当前状态视图；`EnterpriseEventCursor` 保存该引用的事件进度和最后事件 ID。两者均在 `app/db/models/enterprise_cognition.py`，并通过现有 ORM bootstrap 与 `alembic/versions/2026_11_21_enterprise_cognition.py` 建表；不迁移原业务数据。

| 投影规则 | 契约 |
|---|---|
| 新鲜度 | 当前目录 TTL 为 30 秒。事件使缓存失效；过期或 `force_refresh=true` 必须回权威系统。读不到权威源、找不到可见记录或存储失败时返回 `freshness=unknown`、空 `state` 与原因，不把旧快照当作当前事实 |
| 证据字段 | `source`、`source_version`、`version_kind`、`source_last_changed`、UTC `observed_at / expires_at`、`last_event_id` 和 `evidence`。证据包含原表、原行 ID、租户、主体、Mod、观测时间和内容哈希 |
| 版本含义 | `source_version=sha256:…` 是读回内容的指纹，不冒充业务数据库的并发版本。订单指纹覆盖子明细及单位，不能只依赖父订单 `updated_at` 判断明细是否变化 |
| 数量与金额 | 金额保留币种并以十进制字符串传递；只有明细单位相同时才聚合数量并给出 `quantity_unit`。不同单位、缺失度量或非有限数字不参加经营指标比较 |
| 重复与乱序 | 事件只负责失效；重复 / 迟到事件不得用旧 payload 覆盖新状态。缓存按租户、主体、Mod 和原实体隔离；读取任务时还检查原运行的 Mod 授权 |
| 覆盖边界 | 无原 ID 的查询仅列当前主体可见的最近有限条，HTTP 默认 10 条、最多 20 条，并返回范围及 `has_more`。它不声称已经扫描全企业。原系统的 bulk SQL、外部写入或 NeuroBus 未启用时不能保证即时通知，依赖 TTL 或强制回查 |

派生状态、事件游标和目标绑定统一保存于宿主库（Host），按上述完整范围隔离。订单、客户、财务流水仍通过原动态 SessionLocal 查询当前授权 Mod 的业务库；员工与原任务从宿主权威库读取，任务额外核对 active run 的 Mod。已有客户 Mod 业务库不需要新增认知表。领域目录、数值/单位规则和证据校验保持纯函数，存储、模型、审批与记忆编排位于应用层。

#### 七步接线与验收证据入口

下表中的认知模块文件均位于 `app/application/enterprise_cognition/`；通用执行与目标核验复用 `app/application/agent_runtime/`，战略读取复用 `app/application/autonomy/`。测试名是核验入口，实际运行范围与结果须另附回执。

| 步骤 | 当前接线 | 核验入口与仍需证明的事实 |
|---|---|---|
| 1. 实体清单 | `catalog.py` → 原五类 ORM 模型 | `tests/test_application/test_enterprise_projection.py`：原 ID、权限、owner / tenant / Mod 范围 |
| 2. 只读事件订阅 | 原 `neuro_bus_events.yaml` → `infrastructure/enterprise_cognition_events.py` → 原 NeuroBus → `projection.py::register_enterprise_subscriptions` | 同上：真实总线消费、仅提交后发布、嵌套回滚、重复 / 乱序、发布失败；bulk SQL 边界单列 |
| 3. 状态投影 | `infrastructure/enterprise_cognition_sources.py` → `projection.py` → 两张派生表 | 同上：五类详情 / 列表、缓存权限重验、TTL、子明细指纹、故障时 `unknown`，原业务数据不因查询而改变 |
| 4. 经营目标 | `domain/enterprise_cognition/goal_contract.py` 与 `application/enterprise_cognition/goals.py` 绑定原实体、指标、单位、方向、目标值及可选期限；只读引用 `autonomy/strategic_plan_app_service.latest_plan` 的精确内容指纹和条目 | `tests/test_application/test_enterprise_goals.py`：租户 / 主体 / Mod 隔离、单位可比、策略来源校验；目标变更用新 ID，旧绑定不覆盖。研发战略条目不自动成为企业经营事实 |
| 5. 规划与任务 | `execution.py` 将原 goal、order、task/request 身份交给唯一 Codex 入口；原 `AgentOrchestrator` 原子准入实际业务子动作 | `tests/test_application/test_enterprise_execution.py`：完整目标覆盖、当前工具权限、规划前后实体版本、稳定请求键、原任务回读、审批前无副作用。首批业务写动作仅接与同一 `order_id` 绑定的原 `sales` 生命周期动作；其他实体的写动作仍需各自审核过的选择器契约 |
| 6. 指标与记忆 | `outcomes.py` 只接受原父目标核验终态及对应动作回执，强制回查同一权威实体，冻结前后观测；单动作子任务不得提前结算整体目标；`memory.py` 复用 MemoryV2 追加带证据的经历候选 | `tests/test_application/test_enterprise_outcomes.py`：原任务 / 审批 / 动作绑定、同来源同单位、观测窗口、重复评估、未知回执与记忆失败恢复。观察到变化不证明因果，保留 `attribution=unproven`；记忆候选沿原确认治理，不覆盖原始事实 |
| 7. 同一订单场景 | 同一实体引用串联状态、目标、计划、审批、原任务、工具回执、指标观测和记忆证据 | 组合验收须保留原订单 ID、目标 ID、请求键、task / run / node ID、审批凭证及前后源版本；代码测试、真实模型、真实客户数据、发布身份分别记录，未取得证据的层级不能记为通过 |

该候选的只读回答明确区分：已观察到的未履约数量、用户目标是否达到、用户目标期限是否错过，以及仍未知的订单承诺交期和延期原因。**当前 `SalesOrder` 没有权威交期字段，用户目标的 `deadline` 不是订单的承诺交期。** 因此不得仅凭未交数量或目标过期给出“订单已延期若干天”或断言原因。完整订单延期验收还需要可追溯的原承诺交期和原因证据；不能用固定样例或模型解释补成事实。

组合回归以真实 SQLite 核对同一订单的原 `sales.confirm → sales.deliver`、逐步审批、库存流水与原回执，包含重复规划、审批、评估和记忆失败恢复的反例。MemoryV2 候选保持原审核，归因保持 `unproven`；双库同 ID、Mod 库无派生表和真实 NeuroBus 提交失效分别核对。来源候选的历史测试计数不计作本次合解后的通过记录；最终统一树回归、真实模型、PostgreSQL、客户延期原因和部署同版验收仍分别取得证据。

#### 小C入口与审批归属

HTTP 入口为 `POST /api/enterprise/cognition`，请求体为 `{"action": "…", "params": {…}}`。动作包括 `catalog`（实体目录）、`query`（当前状态）、`goals`（原目标绑定）、`bind_goal`（保存目标元数据）、`plan`（生成并登记待审批原任务）、`evaluate`（按原 run 回查结果）。HTTP 入口复用 `app/fastapi_routes/domains/agent/task_routes.py`，编排位于 `app/application/enterprise_cognition/service.py`，参数契约在 `app/domain/enterprise_cognition/contracts.py`。模型工具名为 `enterprise_cognition`，从现有工具注册 / 派发链调用 `app/application/tools/enterprise_cognition.py`，与 HTTP 共用同一应用服务。

`plan` 接收 `goal_id / request_id / message`，不接受 `approved=true`、审批人或替换主体；相同请求读取原任务，不创建另一条执行链。审批、拒绝、继续、取消和回执查询继续使用原 agent / 审批工作台路由（`app/fastapi_routes/domains/agent/agent_routes.py`）；认知层不自批、不直接调用业务执行器。任务终态由原 `app/application/agent_orchestrator/task_dispatcher.py` 调用结果观测；`evaluate` 提供同一回执的显式核对入口。任何外层 `success=true` 都不能替代投影 `freshness`、任务状态和独立观测结论。


### 2.4 能力契约与调用方迁移（T03–T12）

本节记录集成候选的代码边界；不把分支回归视为主干、发布或真实业务联调通过。

唯一权威能力是 `ToolActionSpecV2`。内置动作只在现有 `risk_actions.registry.json` 定义，外部 MCP 只经现有注册器装载；身份重复即拒绝，供应方移除的动作不保留旧授权。Workflow、模型工具、AIOPEN 与小 C 都从 `capability_catalog.py` 投影这份契约。OpenAPI 的 HTTP 路径只作非执行资源说明，不能成为第二套能力或任意 URL 执行通道。

| 项目 | 集成实现 | 重点回归 |
|---|---|---|
| T03 权威目录 | 删除重复参数表与商品能力注册；保留原 MCP 动作名、完整 schema 与版本 | `test_tool_spec_v2.py`、`test_capability_catalog.py`、MCP 注册回归 |
| T04 小 C 真实发现 | 重新核对有效账号、租户、Mod、员工工具授权、API Key scope 和实际员工包；管理端复用现有可信上下文桥接 | `test_capability_catalog.py`、`test_xiaoc_admin_context.py`，MODstore butler/context 回归 |
| T05 统一执行 | 小 C、REST、MCP、Codex 工具桥和员工调用进入注册能力及现有 AgentTask/AgentRun 执行链 | `test_unified_tool_entry.py`、`test_tools_execute_agent_route.py`、`test_aiopen_operation_call.py` |
| T06 权限、审批与幂等 | 真实会话密封绑定；同一契约权限、原任务键与审批摘要；审批后重查凭据、连接与 schema；不接受模型自报身份/批准 | `test_approval_scope_binding.py`、`test_tool_receipt_permissions.py`、AIOPEN 真实会话回归 |
| T07 稳定状态与回执 | 原 task/run/step/approval/request 标识贯穿执行与核验；不同等待原因保留；未知结果禁止自动重放 | §2.2 回归及 `test_verification_recovery.py` |
| T08 现有企业状态 | `business_db.read`、`tasks.query` 与实际员工目录读取现有仓储；按权限裁剪实体；不另建企业状态表 | `test_task_query_capability.py`、真实 SQLite 归属与撤权回归 |
| T09 外部适配 | MCP/Para 沿用共享契约；客来来绑定当前用户/租户/授权范围，固定本机传输，原 run/step 派生供应方请求 ID；OpenClaw 使用受审批能力 | `test_kellai_tools.py`、`test_kellai_binding.py`、共享执行与 OpenClaw 回归 |
| T10 核验与反馈 | 分派前冻结契约；保存不可变回执摘要；独立业务读回；只有已持久化且同源的核验结果可回写原会话记忆 | `test_result_verification_engine.py`、`test_verification_integrity.py`、`test_verified_result_feedback.py` |
| T11 旧调用迁移 | 桌面公共请求层、手机既有 turn、管理端 SSE/员工请求、Planner Mod、业务 REST 和外部 SDK 使用稳定原请求；业务路由只做格式与可信上下文适配 | 桌面请求层、手机回执、MODstore 前端和业务路由真实会话回归 |
| T12 删除重复实现 | 删除旧 tools executor/context、tools_payload 执行族、员工重复目录、任意 HTTP gateway、AIOPEN 独立审批、Qclaw/OpenClaw 直达执行、旧 skills/Workflow 业务别名、随包 Mod 私有处理器及前端令牌解锁重发与任意 URL 执行回退；旧导入实现退役，使用现有 ELT 契约 | 活跃调用扫描、已迁移入口回归、preflight 与 CI |

审批前不能执行业务写入。旧全局业务表的限制直接进入契约 `data_scope=legacy_global` 和共用权限门禁，管理员身份也不能让企业租户越界；已实现严格归属的客户删除、发货记录等沿用其现有租户仓储。工具目录不公开账号不可执行的旧全局能力，产品发现与执行共用套餐及权限检查。SQL 工具按当前可信租户进入严格归属范围；旧数据迁移开关不能使无租户行可读、可改或可删。模板上传与自动保存先按真实身份暂存内容及摘要，经同一上传能力审批后读取绑定字节；文件改变不能复用原批准。

桌面任务卡缺少有效能力契约时明确未开始，不向任意 URL 发起执行；已有原 run 的历史卡仍可只读核对原回执。旧 `requires_token` 保留为等待授权，解锁事件不能重发任务或充当审批。Excel 的读取、结构、查询和统计明确只读；查询从自然语言 `question` 或有界 `query_expression` 二选一。自然语言沿当前账号模型授权生成受 schema 校验的 JSON 筛选、转换与聚合计划，执行仍使用现有安全筛选器；不接受 Python、函数调用、文件或网络操作。旧私有自然语言转任意 Pandas 代码入口继续退役。

表格感知采用 `tabular-facts-v1` 原件事实协议：`domain/tabular_facts` 保存合同，`application/tabular_workbook` 绑定快照与预算，`infrastructure/excel` 和 `document_parsing` 复用 openpyxl、OOXML、Docling 及各格式原生库。Excel/CSV/Word/PPT/PDF 员工通过现有 SDK 读取，Office、Agent 附件、本地文件和 RAG 沿既有路由消费，旧 `ParsedDataset` 与 `workbook.json` 保留兼容投影。全部工作表目录、实际单元格及未知对象均保留来源和能力状态；空字符串、零、False、原生空白与缺失分开。原始事实不能被主表筛选或模型推断覆盖，ELT 结构候选与 AI-first 业务映射继续归原应用层。

紧凑结构索引只提供有界导航；原生单元格分页及范围回读通过原 Excel 只读能力，每次重新检查账号、租户、原件 SHA256 和当前访问范围。超预算、预览截断、未解释对象、缺 OCR/Docling 后端分别明确 partial/blocked/unsupported，不能把分类计数当识别准确率。Office 压缩包在解析器分配对象前检查成员、解压/合并预算与 XML 实体；不执行文档中的宏、外链、脚本、DDE 或指令。公式原文、缓存存在/缺失和缓存有效性未知分别记录，实际重算须独立执行取证。权限、任务、交付及独立核验沿原链路，不新增运行时或第二事实库。

格式支持与固定组件来源见 [README](../../README.md#通用表格事实与读取支持)。原生结构回归和稀疏性能测量证明限定代码路径；XLSB/ODS/Parquet/Arrow、客户原件、中文 OCR 标注集、原考试重算/下载/父子回执及正式部署仍须对应证据。本实现及合入不能自动勾成这些业务验收通过。

核验读取原始调用与当前真实业务对象，`success=true`、模型文本、HTTP 200 和供应方已受理都不能单独证明写入完成。凭据/连接变化、证据不匹配、丢失回执、尚有未核对副作用或其他 worker 持有租约时不能推进原任务。历史写入缺少核验契约时保留原回执及未知状态，后续安全读取成功也不能使整体任务完成。已回答的澄清步骤须有同一 run 的宿主回答事件才能认作控制转换；单独的答案字段不能绕过核验。回写小 C 的记忆必须绑定已持久化终态、原会话、原回执摘要及核验报告，重复核验不重复写入。

尚未取得的证据与能力边界：

- 当前源码没有找到可复用的真实企业地图数据源；系统能力地图不作为企业数据地图交付。
- 员工自建工具的生命周期表仅有定义、版本与参数校验，没有执行实现绑定；管理定义仍可查询并明确 `executable=false`，不会添加进模型可执行目录或把校验记录标为执行中。
- 太阳鸟 Mod 的客户、产品旧 SQLite 写入没有现成的统一归属契约；未经授权的独立写入入口停止提供执行能力，保留其原数据，不能静默改写为宿主的另一套业务库。
- 无租户的平台账号不能借用其他企业的审批存储。现有审批表与快照要求真实租户，缺少该范围的业务写入明确拒绝为未开始；不会创建假租户、绕开隔离或另建审批引擎。
- 客来来配套 [供应方 PR #2](https://github.com/42433422/kellai/pull/2) 已合入供应方主干，本集成保留后续修复版本的 gitlink `d680714fae8917f692e261c67856e5d266cafb05`。本地供应方部署及真实渠道发送/送达尚未验收；历史无账号绑定须重新配对，默认范围仍只读。
- 通用 MCP 适配不等于所有浏览器或 Para 特性已验收。只有已安装、已授权且有实际实现的动作可发现；没有独立核验器的写入不会因执行器自报成功而完成。
- 本地自动回归不能代替同提交 CI、受保护主干审查、正式部署和真实账号/设备/供应方联调。T12 的交付关闭仍须这些回执，不能仅凭删除清单宣布完成。

### 2.5 005 观察与反馈稳定性：原账本接线与验收边界

本候选以 `main@60b470e9e3aa8bc9ececc62542c6311c11a49a9e` 为源码审计基线，保留 005.01–005.48 编号；集成时同步 `main@cb57065b9e0aa06790349cafcfce654af724c24e`（含 `0ba64d6d` 的统一任务状态规则、`05302f61` 的原始网关回执修复及跨模块故障契约矩阵），观察保存继续遵循原状态机与执行租约。下表区分候选实现、沿用原有机制和未闭合条件；它不表示已合入、已部署或达到 960 分。源代码、同版范围回归、真实模型、PostgreSQL 与 8h/72h/30d 生产证据分别验收。

通用行动仍由原 Codex SDK 决策，正式业务图仍由原 LangGraph 执行。工具执行先保存原冻结回执与 `observation_recovery_pending`，再做独立核验和观察投影。观察失败仅保留补采标记；现有 dispatcher 的恢复 tick 从同一个 SQL run 读回并 CAS 确认，不调用业务工具、不另建任务。`Observation` 只表达来源、证据、时效及身份，不能授予权限或决定业务成功。用户补答引用原任务的原事件，原始目标和已完成步骤保留。

观察事件保存在原 `AgentRun.events`，文件来源证据与学习反馈复用原 `NeuroEventLog`；它们不是第二套任务状态。run 事件顺序在原仓储锁内确定，重复来源幂等，迟到核验追加新观察。失效或断裂游标通过 REST 409 / SSE `stream.resync_required` 明示，Web 读取同一授权 run 快照再订阅；历史事件不当作新业务事件重放。TTL 过期只降低当前事实可用性，重读同一旧回执不会刷新事实时间。

外部来源复用既有 `auto_sync_scheduler` 单一来源 worker；dispatcher 负责自动启动、恢复和读取健康，不在子任务/核验恢复线程执行网络读取或 embedding。原 SQL 来源授权必须绑定真实受控导入、原会话、租户和权限，内联文本 metadata 不能给自己授权；更新保留原租户并在写入前复核来源版本、会话/权限、停止标记和消费租约。默认新鲜度为 24h，显式关闭保持有效，失败按原 SQL 退避。网络的 per-read 超时与合作预算不是整个来源计算的硬墙钟保证；活 worker 停滞必须如实报告，不能盲目创建第二个消费者。

学习数据复用原 `NeuroEventLog`、`TaskLifecycleIdempotency`、`TaskLifecycleRecord`。样本来自原 SQL 已提交结果及冻结验证证据；未知效果不生成成功或失败标签。来源 ACK、样本去重、窗口、消费租约和评估进度均持久化。JSONL 仅作有界历史迁移输入，不再是反馈权威账本。`OnlineLearner` 训练隔离候选，按原任务划分训练/留出/新影子样本；缺少真实决策归因或原行为概率时不推广。Retort 原有发布、实验和审批链继续保留，当前三类处理器路由与通用 Codex 任务之间缺少原始决策接缝时明确阻断，不借结果倒填行动，也不启动第二 Agent 循环。端到端策略生效及 Retort 归因闭环仍须实际接缝证据。

| 编号 | 施工任务 | 候选状态 | 具体实现或剩余边界 |
|---|---|---|---|
| 005.01 | 统一观察数据结构 | 部分 | 工具、用户与本机文件共用 `xcagi.observation.v1`；其他专用环境/模型生产者仍须逐入口迁移核对。 |
| 005.02 | 统一观察事件身份 | 已接入 | 原 run/task/turn/step/call 与来源身份、摘要绑定；同来源改内容拒绝，环境事件不伪造任务。 |
| 005.03 | 统一观察来源 | 部分 | 模型/工具/环境/用户来源有统一字段；已有所有生产者的自动标识尚未逐项验收。 |
| 005.04 | 统一观察时间与顺序 | 已接入 | SQL 保存顺序与来源时间分开；迟到事件追加，重复和顺序缺口明确检测。 |
| 005.05 | 区分事实、推断、未知 | 已接入 | 模型断言保持 inference；缺原证据的 fact 降为 unknown；用户答复事实不等于业务效果。 |
| 005.06 | 统一观察可信度 | 已接入 | 可信级别来自原事件、冻结回执及独立核验；Schema 核对不冒充独立业务核验。 |
| 005.07 | 统一原始证据引用 | 已接入 | 原事件/回执/文件摘要及原 SQL 身份可回查，跨任务和被篡改引用拒绝。 |
| 005.08 | 统一观察有效期 | 部分 | TTL 识别并降 unknown；企业投影与已授权来源沿既有刷新机制，全来源自动重新采集尚未闭合。 |
| 005.09 | 自动观察工具结果 | 已接入 | 原 step 执行器统一钩子，包含成功、未知和等待；观察故障不触发工具重放。 |
| 005.10 | 自动观察数据库变化 | 部分 | 现有 SQLAlchemy 业务模型提交后记录创建/更新/删除摘要；bulk SQL/外部写入仍依赖权威读回。 |
| 005.11 | 自动观察文件变化 | 已接入 | 只发现本桌面已授权且设备绑定匹配的目录，复用增量索引与 SQL 原件摘要；空/外机绑定保持阻断。 |
| 005.12 | 自动观察网页状态 | 保留原有 | 沿用同会话浏览器观察、原操作回执与只读后置核验；本次不替代真实浏览器验收。 |
| 005.13 | 自动观察桌面环境 | 保留原有 | 沿用现有授权桌面能力及原回执；未取得同版真实操作系统证据。 |
| 005.14 | 自动观察子 Agent | 保留原有 | 原父子任务、SQL 回执、等待与终态投影继续使用，不另设子 Agent 状态源。 |
| 005.15 | 自动观察企业状态 | 已接入 | 现有企业投影订阅按总线实例幂等注册，事件仅触发权威读取，不应用生产者自报业务值。 |
| 005.16 | 自动感知外部变化 | 部分 | 已登记事件优先；已授权数据源沿原同步入口轮询，任意未接入供应方不视为自动发现。 |
| 005.17 | 统一观察持久化 | 已接入 | 原 run 事件与 SQL 来源日志，不新增任务事实表。 |
| 005.18 | 执行与观察一致性 | 已接入 | 先提交执行回执和 pending，再观察；回执补采失败保留待处理，不重复业务。 |
| 005.19 | 观察失败自动补采 | 部分 | 原冻结回执自动重建观察；历史无契约、供应方无独立读回凭证时明确待核对。 |
| 005.20 | 观察事件幂等去重 | 已接入 | 来源 ID/内容摘要和原 SQL CAS 去重，重复观察不推进业务状态。 |
| 005.21 | 观察断点恢复 | 已接入 | 原 pending、持久序号、来源 ACK 和消费窗口在重启后继续。 |
| 005.22 | 失效游标处理 | 已接入 | 缺游标/缺事件/乱序显式 resync；Web 同任务快照恢复，不提交新执行。 |
| 005.23 | 重复观察与循环检测 | 保留原有 | 原无进展检测继续区分合法等待、回执进展和重复动作。 |
| 005.24 | 观察结果独立对账 | 保留并收敛 | 只接受原冻结合同下的独立报告；未知不能由输出布尔值转成功。 |
| 005.25 | 工具结果自动反馈模型 | 保留并收敛 | 原 SDK call/turn 回执自动带结构化反馈；不改原保存回执身份。 |
| 005.26 | 工具异常结构化反馈 | 已接入 | 原错误、结果状态、原因与允许恢复动作随原 call 返回；等待、未知、确定未执行分别处理。 |
| 005.27 | 异步任务自动反馈 | 保留原有 | 原 dispatcher 根据原子任务确定回执唤醒同一父任务。 |
| 005.28 | 独立核验自动反馈 | 保留并收敛 | 原核验缺口进入同一 SDK/工作流合法修正，观察自身无成功决定权。 |
| 005.29 | 用户纠错自动反馈 | 已接入 | 工作流澄清和 Codex request_input 同时更新原事件与观察；不复制敏感答案到反馈投影。 |
| 005.30 | 自动修正执行计划 | 保留并收敛 | 原 SDK 使用新事实处理剩余目标，原 LangGraph 保留已完成步骤；未另写规划器。 |
| 005.31 | 自动切换工具 | 部分 | 确认无副作用的失败允许原 SDK 重新发现能力，每次重核权限/审批；真实模型选中替代工具待验收。 |
| 005.32 | 自动恢复原任务 | 保留并收敛 | 原 thread/run、审批、快照 CAS 和冻结回执继续生效，未知写入禁止恢复为重发。 |
| 005.33 | 统一学习反馈账本 | 已接入 | 新反馈写现有 SQL；历史 JSONL 有界迁移、原子游标、截断/轮换处理，不伪造旧证据。 |
| 005.34 | 自动生成学习样本 | 部分 | 已提交的成功、确定失败与纠错有原证据记录；没有真实选路归因的记录不可作为路由标签。 |
| 005.35 | 自动关联决策与结果 | 部分 | 原 SQL 决策、特征、动作、模型/工具/策略版本严格匹配；通用 Codex 缺 processor 决策时 BLOCKED。 |
| 005.36 | 自动计算反馈奖励 | 保留并收敛 | 真实业务结果优先；未知不计正负；离线评估不把未选动作推断为成功。 |
| 005.37 | 自动补全学习特征 | 已接入 | 复用 `build_routing_features`，要求 16 个有限数值；合格训练采用原决策时特征。 |
| 005.38 | 学习窗口持久化 | 已接入 | 按 owner/tenant/Mod 分区，在原控制记录保存窗口、版本、游标、租约及评估进度。 |
| 005.39 | 自动触发策略学习 | 部分 | 原恢复 tick 默认消费，空窗口/早 ACK 已修；缺归因或合格独立样本明确 blocked，不能称训练已发生。 |
| 005.40 | 学习效果验证与回滚 | 部分 | 独立任务留出、新影子评价与退化撤回沿原 SQL 状态；当前没有绑定 NN 权重的权威发布批准入口，评价通过仍保持 shadow/BLOCKED，不能自动增加流量。真实张量训练、批准晋级与 Retort 发布闭环待同版证据。 |
| 005.41 | 自动发现观察数据源 | 部分 | 原授权能力目录、企业订阅和本机授权目录自动发现；未登记供应方不自动取得权限。 |
| 005.42 | 自动注册观察处理器 | 已接入 | 每个总线实例幂等注册，重启/重建/目录变化自动核对与补注册。 |
| 005.43 | 自动配置反馈消费者 | 已接入 | 原恢复 tick 有界消费，SQL 租约、退避、去重与缺来源原因可读；无第二后台学习循环。 |
| 005.44 | 自动激活反馈系统 | 已接入 | 启动即接既有 dispatcher；学习不依赖可选 memory/RAG 开关，显式禁用仍保留。 |
| 005.45 | 自动检测反馈积压 | 已接入 | 原健康检查和 OTel 记录 pending/backlog、错误、停滞、缺归因和不可用消费者。 |
| 005.46 | 自动恢复消费进度 | 已接入 | SQL 原窗口、原回执、原文件事件及独立评估 ACK 恢复；失败不清空待处理记录。 |
| 005.47 | 全链路故障注入 | 部分 | 范围回归注入 SQL 回滚、重复消费者、断流、迟到、观察失败和消费崩溃；真实多服务网络/PG 待验收。 |
| 005.48 | 长期生产验收 | 待证 | 8h、72h、30d 必须是同版真实运行及原始回执；本候选没有这些证据。 |

范围测试入口为 `test_observation_contract`、`test_observation_automation`、`test_step_receipt_persistence`、原仓储/流授权、企业投影、本机文件、Xiaox 工具/完成/澄清、`test_verified_result_feedback`、`test_learning_sql_recovery` 及原 Neuro 学习/路由模块；Web 覆盖事件消费、会话恢复及 Agent API。范围回归通过数及缺失可选依赖以同提交 PR 记录为准，不相加重叠轮次。未知、缺原始证据、缺决策归因与缺部署身份均保留，不能以模拟评价或目录注册替代真实生产效果。

### 2.6 005 / 006 / 009 跨组组合合同（2026-11-30）

本次是沿 #3809 的审阅候选，未合入或关闭任何来源 PR，也未部署。初读 main `6c3ab14903fe52d2f63c265352b3d6ca2a8e36dc`、#3809 `611953099402890817d6831f595841f9ba6da7de`，组合 #3819 `d0bbf79565b5cc6b541542f02c3d79f150467682`、#3820 `b6fddb2dcf9269d2ba927772d0bd26b21a6ee13b`、#3815 `ae4a70fcc89c4e16eb5cbf0689e8244b8a92920a`。本地按 006 → 005 → 009 顺序合解，分别出现 10、4、10 个文件冲突，共 17 个不同文件；计数属于该固定顺序。发布前 #3809 推进到 `654e06268910c11e99ea452c68bc1a5a942418be`，本候选完整保留其五个生产文件和对话合同审计；同步仅有 CHANGELOG 与维护行数两个治理文件冲突，没有生产代码冲突。最终以此新 HEAD 为比较基线，新增六个直接受影响的对话测试文件进入同进程联合范围。

| 重叠函数 / 入口 | 来源合同 | 组合规则与回归入口 |
|---|---|---|
| `AgentTaskDispatcher._recover_outcomes / _recover_feedback / snapshot` | 006 每类一个扫描者及有界原回执读回；005 反馈启动与健康；009 遥测维护 | 反馈和遥测注册到同一有界观察器 map；健康读取 feedback 类，诊断保持独立。三类互相阻塞、重复 tick、停止代次和重启检查见 `test_observation_automation`、`test_task_dispatcher`。 |
| `XiaoxBindingStore.record_runtime_event / trace_observation.record_sdk_event` | #3809 唯一原生归约与 SQL CAS；009 事件完整性 | 正式执行仍只走原 reducer；009 识别 `xiaox.lifecycle.v1`，不另写原生事实。原生重放、冲突、计划观察及迟到检查见 `test_loop_observation`、`test_xiaox_runtime_completion`。 |
| `record_runtime_progress` / 原 `store.update` | 009 进展读回；#3809 原授权与 generation | 读取回执后在原更新入口再次核对授权；撤权、终态与旧代次不能追加进展或复活任务。保留修前失败的负控。 |
| `run_sql_repository._save_in_session / record_state_transition / sequence_run_events` | 005 持久游标；009 观察序号；#3809 不可变原回执 | 在同一锁与事务内归并后顺序化；SQLite 关闭重开、迟到保存、双序号一致、原生前缀不变与重复零写入见 `test_native_lifecycle_and_feedback_share_sql_order_after_stale_save_and_restart`。 |
| `AgentRun.add_event / stamp_event / reconcile_appended_events` | 009 循环元数据；#3809 原经营结果冻结原件 | 循环元数据使用保留键 `_loop_observation`，不得覆盖业务 `observation`；旧协议 envelope 只读识别，已提交前缀不迁移。真实 SQL 重开及 memory ACK 丢失负控证明同一冻结原件可恢复；不重复写 memory 或重做工具。 |
| `neuro_learning._record_committed_run / learning_consumer` | 005 原 SQL 决策与窗口；009 独立轨迹读回 | 普通工具保留原独立回执，原生父任务另从原目标和子回执重算 `grade_trace`；缓存 PASS、自报 SLA/reward、缺决策归因不产生合格正样本。原 SQL 消费者唯一，旧 daemon 只保留单次代理。 |
| `OnlineLearner / policy_nn.load_active_policy / get_policy / _advance_candidate` | 005 SQL 候选、留出、影子；009 深复制、候选 BLOCKED、内容哈希 | 训练不改活动权重；每次读取缓存重核显式 `PASS`、完整 SHA-256 及实际字节，旧格式缺验收字段、版本 override 和调用方自带 release 快照不授予许可。评价不能代替批准；无 NN 权威批准时保持 shadow/BLOCKED，现有无批准清单不会补写成已批准。见 `test_learning_sql_recovery`、`test_online_learner`。 |
| `maintain_trace_delivery / diagnostic_reproduction` | 009 原身份补传与只读诊断；006 恢复隔离 | 补传前重核授权，失败保留原持久队列；诊断只重算分类，不读回业务后再执行工具。真实本地 HTTP、重新打开存储、撤权及无副作用负控见 `test_trace_delivery`、`test_agent_diagnostic_evidence`。 |
| `run_compensations / execute_authorized_compensation / RunRepair` | #3809 原效应、预算、独立核验和未知阻断；006 原步骤身份、租约/CAS及退避 | 同一原步骤与补偿回执绑定；独立核验恢复只读原结果并保存回原 SQL，已验真扫描不重复出报告或追加历史，每次仍重查权限。失去原执行权不落旧结果；未知或待审批补偿阻止更早的新补偿。自动只读重试沿现有错误分类和持久预算，禁止扩大重放资格。 |
| K08 / K09 原验收校验 | 006 缺原件不得算零损失；009 故障和采样窗口 | 同时满足全局 soak 窗口与该任务生命周期；采样区间取实测并集，抖动不填充覆盖。范围单测不替代 K01–K10 的真实签名证据。 |

本表记录源码组合合同，不授予生产或策略发布许可。定向回归只计本次实际执行的唯一节点，精确结果绑定候选 PR 的最终源码树；PostgreSQL、真实张量训练、外部采集器、真实模型、四端设备与 8h/72h/30d 未执行部分统一标记 **UNVERIFIED**。#3809 既有受信范围目录缺失及人工架构审阅要求继续保留，不通过修改目录信任或降低检查门槛解决。

### 2.7 010 分解质量与持续进化：同源证据和候选边界（2026-11-30）

本轮承接组合候选 `#3824@b1da54622d7d72f161661e794cc3f31c6be32f8e`，在隔离评审分支合解受信主干 `6c0e5720fe44bf3094290227d4d2e54ccc67cb6f`。2026-11-30后续回读时#3824已并入#3809，#3809仍未进入main；最新回读main为`c97818cf35a35f6f9c19f8931cfe06eb0889fe32`，本候选尚未完成与该后续主干的重新整合验收。下表记录实现与验收的不同边界；**不是48项生产通过清单，也不把分支测试、模型观察或原件校验器等同真实能力提升**。主序列、独立架构审阅和同SHA部署门继续生效。

- `run_trace_quality` 仍是原SQL投影，冻结11维100分及四类否决；规则集摘要可跨任务比较，原请求、owner/tenant/Mod、task/root/parent与计划评估摘要逐任务绑定。缺证维度保持BLOCKED，`score=null`，已确认分值不重新归一化，也不作为学习奖励。
- PlanGraph原接管与执行前预检自动记录计划快照、修订和实时工具目录摘要；原SDK只保存公开计划，不保存解释/私有推理，不把文字状态当业务事实。原SQL保持冻结合同和历史前缀，重复通知幂等，迟到旧快照不能删除新证据；诊断异常标BLOCKED而不回滚已核实业务终态。
- 原SDK补偿与无进展反馈接收有界事实诊断；权限、审批、预算、未知写入与原回执仍由原执行链决定。结构重复只是待核查候选，图可达性只是传播范围，不宣称因果证明。
- 原goal_verifier在首个SDK轮次和业务调用前，通过原模型网关进行工具关闭的义务提取与独立完整性复核；两次请求消耗原执行预算，保留最终核验额度。冻结依据是原model_requests、LLMCall、实际用量/费用、响应字节摘要及原事件顺序，最终review不能自选分母。语义结果仍为INFERENCE，不能伪装FACT或靠高分抵消否决。原队列恢复先消费已结算响应，未知用量、预算不足、权限变化和旧任务事后补签均拒绝。
- 原PlanGraph只读幂等任务在“回执已保存、独立读回尚未保存”时退出，沿既有stale恢复停为needs_verification，原观察器完成只读核验后，原retry_and_enqueue复核source、当前Task尝试、queue lease、权限和剩余预算，仅继续未开始步骤。未知副作用或写任务不沿此路径重放。原回执投影先核对旧历史、唯一事件ID、序号和紧邻前驱，再只规范化尚未发布的新尾ID及内部引用，修复双追加事件重建时随机ID导致的错误拒绝；链关系与业务字段不可抹掉。
- 宿主DECOMPOSITION_POLICY只包含提示词与粒度/深度/依赖并行/派工恢复建议；每个任务保存其摘要及完整developer instructions。新源码只影响新任务，原任务重启保留旧策略。候选仅可改批准的单一UTF-8 literal，不能改变其他可执行AST或通过编码声明改变实际加载内容。CommandTrial原无网络/无凭据隔离保留；未具备原SQL reader和真实SDK试验时不生成可批准候选。
- 原NeuroBus/SQL消费者重读原目标和业务回执，投影脱敏结构事实及失败经验；召回逐次复核owner/tenant/Mod、原source字节、规则版本、时效及当前工具。业务适用性、数据、权限和预算仍须本轮重新检查。普通PlanGraph缺少runtime_goal_contract时只有结构事实；原生SDK计划经验不虚构PlanGraph依赖。窗口、留出、影子和监测逐次重读原事件及任务源，缺少原逐项义务、独立核验或任何否决证据时禁止成功经验与正奖励。
- 原OnlineLearner拒绝缺失/非法行为概率和非有限奖励，隔离候选归档实际基线、训练参数和数据身份；留出与后续影子使用同一冻结基线。它当前学习的是已有三类认知路由，**尚未形成通用分解深度/依赖/派工参数的完整训练发布接口**，不能以其存在代替010.33—35。
- 原独立验收入口增加 `--profile decomposition-evolution`：冻结实验及完整考试清单、训练/验证/最终留出隔离、逐任务配对与统计检验、四类否决、影子无副作用、分级授权、回滚身份和原K07/K08/K09证据。校验报告不授予策略发布权限。Retort新增宿主分解策略源码候选适配，仍走原实验、批准、源码PR与交付核对；其批准不能冒充宿主NN策略授权。缺少固定原SQL来源读取能力、owner/tenant或候选专属真实SDK实验时明确BLOCKED，配置命令的stdout及摘要声明不能证明实测。

| 编号 | 已接入或复用的实际落点 | 尚未闭合的边界 |
|---|---|---|
| 010.01 | 原grade_trace增加统一decomposition_quality投影 | 全入口生产制品待核对 |
| 010.02 | 11维权重固定合计100，缺证不分摊 | 各语义维度的独立测量不足 |
| 010.03 | 原goal_verifier执行前提取并独立复核逐项义务、原文、验收条件与稳定ID，原SQL冻结 | 语义完整性保持INFERENCE；完整业务专属评分仍待接通 |
| 010.04 | 原task/root/parent、scope、计划修订、事件摘要 | 跨端同SHA真实链路待验 |
| 010.05 | FACT/INFERENCE/UNKNOWN、独立否决及BLOCKED | 重复回执本身不能证明真实重复副作用 |
| 010.06 | 原SQL持久化、冻结合同、历史前缀和重开验证 | 生产PostgreSQL多worker待验 |
| 010.07 | 原请求义务独立复核并冻结，拒绝最终review只列已完成子集 | 候选计划逐项语义覆盖预测仍未完整接通 |
| 010.08 | 记录节点数、结构和重复候选 | 粒度适宜性、过度递归仍需独立语义评价 |
| 010.09 | 原PlanGraph图校验和当前图摘要重验 | 隐含/虚假业务依赖仍须模型与独立事实 |
| 010.10 | 原实时授权目录、ToolSpec、参数与原审批门 | 真实外部员工/数据/资源可用性待验 |
| 010.11 | 原预算门、实际费用及模型消耗事实 | 任务专属成本/风险预测模型未完成 |
| 010.12 | 原SDK决策与独立配对评估接口 | 执行前多候选计划生成/选择/修订尚未接通，离线配对校验不能代替 |
| 010.13 | 原PlanGraph快照、SDK公开计划、修订事件 | 只有摘要的历史任务不补造原计划 |
| 010.14 | 已核验目标/回执的实际推进投影 | 无回执或不完整目标不能计进展 |
| 010.15 | 原工具重复计数与重复写回执诊断 | 不能把相同参数直接判成无用任务 |
| 010.16 | 实测任务时段、工作量、按声明数据依赖计算的路径和峰值并发 | 条件边、资源约束及外部等待未全建模；最优效率未知 |
| 010.17 | 原模型用量/耗时/费用与工具调用计数 | 原记录零值不证明免费或已结算；工具成本未计量不判成本效率通过 |
| 010.18 | 质量事实进入原补偿/无进展SDK反馈 | 不新增循环；实际模型重新分解效果待验 |
| 010.19 | 原GoalContract固定义务分母，最终goal_verifier逐项绑定原证据；缺项、改类型及遗漏均拒绝 | 真实业务逐目标原件与完整性准确率待实测 |
| 010.20 | 目标—回执贡献映射 | 边际贡献的反事实结论仍未证明 |
| 010.21 | 执行/核验失败位置、模型与授权诊断 | 复杂语义根因正确率未实测 |
| 010.22 | 原依赖图可达下游与根候选，长链有界遍历 | 可达性不等同真实因果关系 |
| 010.23 | 独立冻结配对实验输入与核验入口 | 未执行隔离替代计划实验，BLOCKED |
| 010.24 | 原诊断报告含质量、证据、失败位置及未知项 | 无原件结论不升级为确定归因 |
| 010.25 | 冻结义务、完整覆盖、原独立业务回执及四类否决共同准入，每次重读源 | 旧任务缺执行前义务不追认；真实成功经验效果待实证 |
| 010.26 | 已确认失败保留错误条件和原结果 | 多层失败与修正效果样本待实证 |
| 010.27 | 有效PlanGraph保存声明的依赖结构 | 无原GoalContract不认定有效成功模式；文字计划不补造依赖，无通用优化器 |
| 010.28 | 经验保存节点/边与执行事实 | 递归粒度参数的自动调优待接通 |
| 010.29 | 原SQL去重、脱敏scope、90天召回有效期、源重验 | 原始业务审计记录不因经验过期删除 |
| 010.30 | 原SDK有界自动召回，当前工具和原source复查 | 业务语义/数据/预算适用性须本轮验证；超时/容量满保持BLOCKED，原执行继续 |
| 010.31 | 原路由决策、真实概率、独立结果、冻结实验绑定 | Codex通用分解策略的行为概率不可倒推 |
| 010.32 | 原Retort增加host_decomposition_policy候选及源码单literal审阅，原trainer发现宿主考试 | 固定原SQL reader与授权SDK隔离业务trial producer尚未接通，实测优化BLOCKED |
| 010.33 | 原策略bundle包含粒度/层级建议，冻结到每个原SDK任务 | 建议不是已训练参数；缺真实候选专属试验，自动调优效果待验 |
| 010.34 | 关键路径事实、依赖并行建议及原Retort隔离候选契约 | 未完成真实配对训练与关键路径收益验证 |
| 010.35 | 既有三路路由候选、派工恢复建议与原只读核验续跑事实 | 不等同通用派工/恢复策略已训练或已发布 |
| 010.36 | 原OnlineLearner深复制训练，实际基线/参数/数据冻结 | 本地缺真实PyTorch，张量训练未验证 |
| 010.37 | 原独立门冻结模型/提示/工具/配置/评分/考试身份 | 需真实签名实验原件 |
| 010.38 | 根任务与输入摘要跨三分区隔离 | 需真实独立留出集，至少100项 |
| 010.39 | 逐样本重算、精确配对检验和质量/费用/耗时不退化 | 未取得真实对照结果 |
| 010.40 | 原影子评估及零业务调用/副作用原件校验 | 真实隔离运行原件待验 |
| 010.41 | 分级推广证据绑定scope/候选/冻结实验/授权；宿主提示只经原源码批准链 | 既有NN缺发布授权适配；真实灰度证据缺失，保持BLOCKED |
| 010.42 | 原监测回滚与上一稳定策略、在途/账本身份校验 | 真实部署回滚演练待验 |
| 010.43 | 原失败生成考试链、按路径自动发现、完整清单冻结 | 真实分解失败考试原件待验 |
| 010.44 | 既有能力回归、冻结清单不可漏失败项 | 关键业务全量清单与实际回归待验 |
| 010.45 | 原100项未知任务×3轮准入，绑定本次候选 | 未实际完成100项未知任务考试 |
| 010.46 | 原8h/72h/30d K07/K08/K09准入与实验身份绑定 | 未取得真实经过时间及独立原件，BLOCKED |
| 010.47 | 独立逐样本质量/时间/费用和业务成功比较 | 当前准入只比较工程指标与成功率；独立客户收益KPI尚未建模和实测 |
| 010.48 | 原验收器输出010.37—48逐项结果与阻塞原因 | 任何缺件保持BLOCKED，不签发全项成功 |

范围回归保留在原质量、SQL学习、运行入口/补偿、图执行、终态持久化、独立验收与trainer测试文件；受控SDK夹具与真实SQLite仅证明工程合同。真实模型、真实Torch、部署身份、签名业务原件、长周期和收益实验分别验收。

前一候选`c8cdd1b1e046d2c02cd56e83677a96441930b97d`的远程Performance Smoke在进程退出恢复场景失败2项（同批519通过）；本次已沿原恢复链修复，旧6项远程成功不代表新提交CI。本轮按原始目标、共享SDK夹具、SQL学习、恢复、验收及其消费者选择93个FHD模块；完整运行成功65个，按JUnit节点去重为1966 passed / 69 skipped。69项跳过为61项PostgreSQL、4项PyTorch、4项真实浏览器。其余28模块未取得完整成功回执，不能计为通过；其中真实工作簿重算明确报告LibreOffice退出137，结果保持BLOCKED。同一时间窗观测到系统OOM计数上升，未将所有终止直接归因为OOM；一次磁盘写满也导致日志不完整。回执投影的两个定向原场景通过，26项原回执投影模块通过，纯回复暂停恢复与固定原目标安全负控各单例通过；这些不与上述模块计数重复相加。各次运行记录源码摘要，最后回执投影变更另作定向复验，未宣称全仓、覆盖率或全部受影响范围通过。

原Retort/capability-trainer最终12模块263项为258 passed / 4 skipped / 1 failed；3项缺固定promptfoo CLI、1项缺真实PostgreSQL。唯一失败在原真实客户业务重放中，当前宿主隔离不满足原要求，返回training_replay_sandbox_unavailable，后续保持training_candidate_not_improved（HTTP 409）；没有调低分数或改成跳过。缺失的测试依赖仅按仓库既有growthbook/ortools固定版本补入隔离目录，没有修改项目依赖。Ruff、事件目录189项派生一致、workflow镜像和diff检查通过；结构门仍为187个大文件超过186及application/domain=746/372，未提高阈值。最终发布SHA、提交后preflight和新CI回执见PR #3832；源码增长登记只是精确blob评审请求。真实模型、真实Torch、生产PostgreSQL、部署身份、签名业务原件、100项未知考试、8h/72h/30d及客户收益仍须独立验收。

以下调用读取独立采集器原件，缺件正常返回非零和BLOCKED；不得自行生成生产签名来通过门禁：

```bash
python scripts/dev/autonomy_operating_gate.py --profile decomposition-evolution \
  --source-sha <已部署的完整main-SHA> --evidence-dir <独立采集器原件目录> \
  --report <验收报告路径>
```


### 2.8 RP10 动态重新规划的学习与持续进化（2026-11-30）

本工作组延续上面的分解、观察与恢复组合，复用 #3832、#3824 和 #3809 的原执行内核。重新规划仍由原 Codex SDK 选择，`task_plan_revise` 在原 SQL CAS 中提交，PlanGraph/LangGraph、原授权、审批、预算和业务回执保持权威。以下是 **48 项工程落点及仍需完成的验收**，不是“48 项已经生产通过”。

本轮新增的产品适配只处理原任务身份、决策前状态、真实回执归属、跨版本恢复与候选治理。算法计算沿原 PyTorch MLP/OnlineLearner，反思搜索沿 Retort Engine 0.4.0 / GEPA 0.1.4，持久化和恢复沿现有 SQLAlchemy / NeuroBus / dispatcher，不另建运行时、调度器、学习数据库或发布审批器。

| 项目 | 工程候选实际实现 | 尚未证明或必须保留的边界 |
|---|---|---|
| RP10.A1 基线与复用图 | 合解 #3832 `aec7149d` 的原义务冻结与恢复更新，保留 #3809 `5a351ab9` 和 main `322f1fab`；职责沿原应用、领域、SQL 与 Retort 接缝 | 候选依赖尚未全部合入 main；来源 PR 的旧测试不代替本候选 |
| RP10.A2 经验统一身份 | 原 run/root/task/user/tenant/授权 Mod、decision、版本、事件位置与摘要一并冻结 | 只接受当前原 SQL 身份，不接受调用者声明另一个根任务 |
| RP10.A3 决策前状态 | `domain/task_lifecycle/replanning.py` 在原修订 CAS 中保存旧计划、原调用、预算、耗时、16维结构特征和规则 | 历史缺失快照不在终态补造；源码/提示来源未知仍未知 |
| RP10.A4 实际动作与行为概率 | 冻结实际 direct/serial/parallel/rolling/defer 选择；预估单列为 MODEL_ASSERTION | 原生模型未提供真实抽样概率，μ 保持 None；置信度不充当 μ |
| RP10.A5 迟到与独立反馈 | 原终态扫描按 source payload/version 重读，同一决策迟到 unknown 替换旧可训练标签 | 用户声称成功和自评仅是 assertion；独立局部归因缺失不补奖 |
| RP10.A6 持久窗口和恢复 | 原 NeuroEventLog、TaskLifecycleRecord、唯一键、ACK、租约与 checkpoint 复用 | SQLite 重开与并发负控已执行；生产 PostgreSQL 多进程另验 |
| RP10.B1 有效性与原目标核验 | 沿原 hierarchy/PlanGraph 和 `grade_trace` 重算，不信任缓存的 success | 原执行前义务已独立冻结并按当前源重校；缺原义务、回执或独立结果不得正奖励，语义仍为推断 |
| RP10.B2 全程和增量代价 | 根任务总账、首次修订前代价及互不重叠的修订区间分别记录 | 成本区间两端都须有已冻结结算证据；缺测量、负差和未结算成本/时长为 None；不把迟到账单移算为某次修订的因果收益 |
| RP10.B3 原因证据 | 宿主失败事件引用与模型原因/收益预估分开 | 观察到失败不证明某次重新规划导致失败 |
| RP10.B4 多次修订归因 | 原修订CAS冻结原义务ID、验收条件及局部范围；原验收结束CAS保存独立观察，回查模型结算、子回执与文件原件 | 已接线；新增SQL负控及同候选运行验证待原CI。旧回执不重计，根成功与模型自评不能证明局部策略优越性 |
| RP10.B5 未知、撤销、拒绝 | unknown、未核验、撤回和业务失败分别保留；失败奖励只能为零，用户 assertion 不制造奖励 | 未知结果不能从统计分母消失；撤销不等于已从模型权重遗忘 |
| RP10.B6 冻结奖励与否决 | 原决策保存 reward contract、评价规则、授权和策略摘要；原硬约束继续否决 | 冻结规则不能替代真实业务专属评价或授权 |
| RP10.C1 可信经验与反例 | 同源 `replanning_experience` 重读原决策事件、原终态和独立结果 | 仅有失败状态但无独立结果的记录不成为已证实反例 |
| RP10.C2 规划器实际召回 | `task_plan_read/task_plan_revise` 返回经现权核对的结构经验和已批准 critic 建议 | 经验只是建议；模型仍通过原工具决策，不能获得执行权 |
| RP10.C3 隔离与当前权限 | user/tenant/授权 Mod 分区，按当前可见动作过滤，并在交付建议前复核 | 不把 None 权限集合解释为全权限；跨域、陈旧或篡改来源拒绝 |
| RP10.C4 冲突和可信度 | 同条件不同已观察结果显式列冲突；事实与关联预测分开 | 有限窗口内无冲突不代表普遍适用；不宣称因果最优 |
| RP10.C5 版本和新鲜度 | 原模型/配置/规则/特征协议、来源摘要和90日窗口绑定 | 旧策略及旧能力契约需重新核对，不因缓存存在继续生效 |
| RP10.C6 撤销与血缘 | 同一 SQL tombstone 使窗口、留出、监测、候选和缓存引用立即失效 | 模型撤下后需受控重训/再验收；删除样本不自动抹去权重影响 |
| RP10.D1 有界策略动作 | 同一 MLP 按 purpose 区分三路认知路由和五种原生重规划策略 | 计划结构、授权及预算仍由原宿主校验，不由神经网络放宽 |
| RP10.D2 真实宿主调用 | 原 `task_plan_read` 读取正式批准、purpose匹配的 critic；原 SDK 保留选择权 | 没有批准版本则无建议；不能把五类策略冒充三类 processor |
| RP10.D3 学习目标与负例 | 路由采用有真实 μ 的有界 IPS 目标；原生 critic 采用已执行动作的独立局部结果 BCE | critic 只估计观察关联；缺局部标签不训练，不从全局上下文补造 |
| RP10.D4 候选隔离 | 深拷贝原基线；冻结模型规格、数据、算法、Torch及实际 baseline artifact；全程数值检查 | 候选不覆盖活动模型；缺正式权重/批准不把随机模型当基线 |
| RP10.D5 幂等训练和保存 | 原SQL同一租约、offset和控制记录分派OnlineLearner(replanning)；计算前冻结批次、正式基线与训练/留出原件；重启保留原批次 | 已接线；至少20个独立留出根，训练后再次复核。基线撤销终止旧批次，正式批准的新基线仅在下轮准备；不写active。新增真Tensor整链待原CI |
| RP10.D6 真实 Tensor 验证 | 合解前候选实际PyTorch 2.13.0+cpu验证训练、梯度、负例、保存/重载、五策略推理与撤销；新增D5接入原合同矩阵C04 | 旧数值回归不代替新增SQL/Tensor整链；原CI安装锁定版本CPU wheel，缺失/跳过保持BLOCKED；真实收益实验另验 |
| RP10.E1 有依据的反思 | Retort 宿主协议只引用当前原 SQL 来源；优化前后均重读防撤销竞态 | 模型解释或根结果上下文不自动成为正确局部标签 |
| RP10.E2 可优化范围 | 唯一 `REPLANNING_STRATEGY_PROMPT` 被真实 `goal_instructions` 消费；候选只可替换该常量 | 权限、目标核验、工具合同和执行逻辑不能随候选改动 |
| RP10.E3 有界候选搜索 | 原 GEPA/CommandTrial 复用，固定容器、检查命令和提议器；时间与调用数有界 | 未配置受信协议、密钥或真实测量时明确 BLOCKED |
| RP10.E4 契约兼容 | 原 Retort 验执行时比对 source/target commit 与 AST，仅允许目标常量变更 | 源码补丁必须继续原审批、CI 和发布流程 |
| RP10.E5 完整候选血缘 | 冻结原输入、根/模板分组、模型/工具/Schema、裁判、源版本、训练/留出与加密原件 | 评价材料不能由候选替换；来源撤回后候选失效 |
| RP10.E6 自动接线 | 原 `run_learning_tick` 调一次 Retort 候选 tick，同 SQL lease/checkpoint 保存待审补丁 | 崩溃后未知尝试等待核对，不自动重跑；候选生成不等于已发布 |
| RP10.F1 数据划分 | 原优化协议校验 root/template/scope/time 分组，训练、开发、holdout 隔离 | 语义模板分组须由受信数据协议冻结，不能让模型自证无泄漏 |
| RP10.F2 隔离重放 | 原 CommandTrial digest-pinned 容器与固定独立检查复用 | 未提供实际隔离镜像时容器测试跳过；不得重复真实业务写入 |
| RP10.F3 反事实估计 | 原 IPS 报告真实支持、匹配、权重、ESS 与保守改进界；非有限输出拒绝 | 无 μ、无动作覆盖或 ESS 不足即不可估计；没有补造 DR 结果 |
| RP10.F4 独立评价 | 复用原 `autonomy_operating_gate --profile replanning-evolution` 和固定外部检查 | 真实业务语义裁判的校准原件仍待提供 |
| RP10.F5 同条件对照 | 原冻结基线/候选同试卷、预算、模型、工具和裁判，不能换条件后报提升 | 真实企业同版本对照未执行，受控 fixture 不替代业务实验 |
| RP10.F6 预登记阈值 | 既有验收门核对样本、阈值、不确定性及子组退化，缺考试保留 BLOCKED | 原件不足不降低门槛，不将点估计直接作为晋级批准 |
| RP10.G1 候选生命周期 | 原 candidate/shadow/rejected/active/rollback 状态继续，撤回状态不因残留 PASS 被加载 | 候选 SQL 指针没有发布授权，正式 NN 权威发布接缝仍待治理确认 |
| RP10.G2 影子执行 | 影子只作独立评价和建议，不能派发实际业务或生成未观察动作奖励 | shadow 分数不充当部署收益 |
| RP10.G3 根任务灰度 | 现有路由从随机重抽改为原 SQL root 的稳定 cohort 与首次 release pin | 跨进程/子任务继续原根身份；原生 prompt仍走受审源码发布 |
| RP10.G4 在途版本冻结 | 原准入冻结提示及来源，SDK首轮保留原来源；原 SQL 保存完整提示字节及 critic 版本或缺席，后续部署不热换 | 旧线程缺本地提示原件时沿原 SDK 恢复且不覆盖指令，不补造旧版本证据 |
| RP10.G5 回归监测 | 原有效样本窗口每 tick 重读；未知/失效和撤销留在分母/状态，漂移限制继续 | 生产漂移率、旧能力回归和真实告警效果待长周期数据 |
| RP10.G6 原子回滚 | 原 checkpoint 原子换 policy pointer/epoch；当前许可与权重/血缘即时复核 | 不改历史任务 pin、原预算、已完成操作或未知副作用 |
| RP10.H1 自动发现与恢复 | 沿原 dispatcher→learning tick，候选协议读原 `MODSTORE_RETORT_RSI_PROTOCOL` | 配置和真实部署须由既有发布流程落地，接口存在不等于服务已启用 |
| RP10.H2 资源预算 | 复用原有界读取名额、学习窗口/批次、SQL lease与Retort时间/调用限额 | 没有资源或预算时停止建议/候选；Retort预算约束worker与清理，原同步SQL沿宿主超时，不能宣称整个tick硬5秒；不重置业务预算 |
| RP10.H3 漂移与旧能力 | 撤销、source change、旧版本、坏权重/数值、缺支持与子组回归均有负控 | 真实线上漂移告警和跨业务旧能力保持仍待数据 |
| RP10.H4 范围和故障测试 | 只执行修改及受影响的 SQL、原生运行、NN、Retort和验收脚本范围；真实 Tensor 已运行 | 不执行全仓测试；PG/镜像缺失项及进程中断单列，不计通过；新增 CI 范围目录须由受信 base 独立审阅，本分支不能自行授权缩小检查 |
| RP10.H5 同版本真实业务 | 同源采集、受信协议、独立验收和原发布入口已保留明确接缝 | 缺正式部署/独立采集器/企业试卷，尚未完成真实业务闭环 |
| RP10.H6 长期验收与交付 | 复用原8h/72h/30d证据门，分别记录代码验证、架构审查、main/制品与生产原件 | 当前不宣称48项全验收；不能以本地测试替代 elapsed time 或生产签名 |

候选证据按本轮最终提交和实际测试原件核对；中途 OOM/磁盘不足的进程、上一版本结果及不同范围重叠节点不累计。真实 PostgreSQL、独立容器、真实语义/业务样本、发布批准与长周期原件不足时保持未验收。

```bash
python scripts/dev/autonomy_operating_gate.py --profile replanning-evolution \
  --source-sha <已部署的完整main-SHA> --evidence-dir <独立采集器原件目录> \
  --report <验收报告路径>
```

#### 本次合解与新增代码的验证

本次纳入目标分支 aec7149dd87a2af850a2d34f25e9c8a23434d186 的原逐项目标义务与独立验收链。B4/D5 已补原修订合同、原验收CAS观察、同SQL来源重读及原消费者分派；它们没有独立的运行时、账本或批准器。新增负控覆盖未完成验收、原模型/子回执/文件撤回、历史响应身份、重复反馈、正式基线撤销和计算后重启。

执行器多次重置，重建代码从逐blob备份校验恢复；新增实现目前以AST及定向静态检查为证，真实SQL/Tensor结果须由本候选原CI回执补齐。原跨模块合同和故障矩阵新增C04，保留已有全部用例及缺失、跳过、失败拒收规则。候选侧范围目录只提出映射，仍不能替代可信目标分支的范围审核。下表旧候选结果不折算为本次合解或新增B4/D5通过。

#### 合解前已发布候选的验证

以下记录属于已发布候选 `b922562def9ab106f994834740e9261ae174cb42` 及其注明的受测范围，不能代替重建后的验收。原主范围行为验证基于本地 `87144fd28db4788669eddd300315c66efe4a00a5`，同步 main `322f1fab3a83d6f1309c237bfd794a2535f64590`。后续 CI 修复包括 Retort 等价字典迭代、导入排序和缺冻结协议时明确失败；Ruff 0.17.6 整包检查/格式及原持久工作流31 passed / 2 skipped 已复验。原核验在观察器前保存、SQLite有界BUSY初始化、学习/记忆来源身份核对分别采用下表新增原场景证据。最终远端发布以 PR 的完整 tree/blob 核对，不把本地 SHA 冒称远端提交。采用的 #3809 源版本为 `5a351ab9e7d26f6024c0593dd4e17fd06e688b5a`；该来源 PR 后续 A02 集成版本不在本轮冻结范围内。

| 合解前定向范围 | 实际结果与边界 |
|---|---|
| 原生 hierarchy、SDK执行/恢复/协议、质量、循环停止、核验预算、ELT执行别名、canonical员工9模块 | 272 passed，零失败/跳过；串行独立进程，前后受测Python摘要一致 |
| 新重规划原SQL和迟到模型/子任务结算 | 16 passed / 6 skipped；6项为未配置真实PostgreSQL |
| 真实 PyTorch 2.13.0+cpu 模型两模块 | 118 passed / 0 skipped；实际训练、梯度、候选隔离、保存/重载、推理和撤销 |
| 当前原生经验及来源身份 | 无Torch全模块13 passed / 3 skipped，另真实Torch IPS/ESS单例1 passed；合计14个去重通过，余2项为未配置真实PostgreSQL |
| 共用两个名额的同步/异步经验读取 | 2 passed；超时保留物理占位，迟到结果不发布 |
| 原学习SQL回收/ACK/窗口/发布负控 | 原核心49 passed，另真实Torch与SQL候选隔离1 passed；新增6项来源身份负控按职责移到上一行经验模块，原断言AST未变且复验通过，不重复累计 |
| 原核验恢复入口与真实业务恢复两个单例 | 各1 passed；恢复后原模型请求与原业务调用仍各1次 |
| 原验收门、router、宿主Retort适配三模块 | 119 passed，使用本检出的6个vendored LangGraph包 |
| 原Retort持久工作流/GEPA/真实子进程 | 31 passed / 2 skipped；缺固定Docker镜像和PostgreSQL配置 |
| MODstore原Retort管理和发布 | 38 passed / 1 skipped；缺PostgreSQL配置 |
| 受信测试范围目录原验证 | 79 passed；原base-only信任规则保留 |
| 原SQLite检查点及并发恢复 | 25 passed；真实BUSY释放/持续占锁、非BUSY不重试、原等待预算恢复，以及受保护连接不做DDL |
| 原native子进程退出、startup和补采观察 | 桌面/服务×观察器/下一动作共4个参数各独立1 passed；原执行字段和ToolCall不变、业务各1次；同SQL观察追加须原证据绑定且幂等 |
| 原runtime pipeline与已核验结果反馈 | 63 passed / 0 skipped；hooks开启时缺原root、caller补root或改身份均不写成功记忆；原业务快照不变 |

命令保持显式模块范围、`--no-cov -q -o 'addopts=--tb=short -p no:xdist --import-mode=importlib'`；未跑全仓测试，未声称完整覆盖率门通过。FHD、Retort及MODstore复验使用本检出的6个vendored LangGraph包；MODstore仅在命令行过滤共享环境AnyIO 4.16与旧Starlette的已知BlockingPortal弃用警告，未改CI或warning配置。

资源不足的137/SIGKILL运行不计通过。此前受限的 `test_torch_candidate_never_mutates_live_weights` 最终使用真实Torch在独立进程完成1 passed（10.03秒），原SQL与活动权重保持不变；不借用独立模型118项代替它。共享reader和进程恢复结果按各自原定向日志核对，不累计过程重跑。SQLite、受控fixture和候选patch不代替真实业务或生产验收。

恢复断言区分不可改写的原执行回执与同SQL事件的追加观察投影：全部非观察字段和原ToolCall继续精确相等，只允许原观察ACK清除；补采须保留旧前缀、原身份/证据摘要/事件序号，重复补采为零，原完成状态、业务各一次和恢复次数断言保留。经验正例在首次revision前按原入场/CAS冻结task_context；真实gateway本来就先入场再建立binding，缺身份负控不做修补。

原结构门实际为186个超过40KB的Python文件（上限186）、application/domain=748/374（上限2.0），零错误/告警；source governance通过。核验恢复和独立进化实验校验按原职责抽取，未提高门槛；增长登记绑定相对#3832的11组精确base/head blob，只是独立架构评审请求。新CI路径映射仍须进入受信base，不能靠源分支自行授权减少检查。

## 3. 工作流程（企业内部业务）

| 流程 | 现有业务拥有方 | 编排必须核对的结果 |
|---|---|---|
| 采购与入库 | [PurchaseOrder / PurchaseInbound](../../app/db/models/purchase.py)、库存事件处理器 | 原审批、入库单与库存读回，不用 OCR 完成事件替代入库 |
| 发运与打印 | [ShipmentRecord](../../app/db/models/shipment.py) | 原单据、解析结果和实际打印回执分别核对 |
| 服务请求 | [ServiceRequest](../../app/db/models/service_request.py) | 原请求的处理/解决/关闭事实，不用聊天结束代替解决 |
| 财务与月报 | 财务事件处理器、月报调度 | 原业务凭证、统计范围和产物，调度成功不代替报表正确 |
| 审批 | [ApprovalFlow / Request / Record / Delegation](../../app/db/models/approval.py) | 当前有权审批人的决定、原计划和后续执行回执，批准不等于执行完成 |

## 4. 交付流程（对外交付）

| 交付环节 | 基线源码证据 | 本轮结论 |
|---|---|---|
| 客户与销售订单 | [SalesOrder / SalesOrderItem](../../app/db/models/sales.py) 关联客户、订单与明细 | 已有模型，撤销旧版“无销售订单模块”判断 |
| 订单到履约/开票/收款 | [SalesAppService.execute_closed_loop](../../app/application/sales_app_service.py) 在事务中组合既有领域服务 | 已有执行入口；本轮未运行原聊天、审批、出库、会计与导出全链，不能记为验收通过 |
| 发货与客户确认 | 发货单、各交付系统的原业务记录 | 发货、文件下载、渠道送达与客户签收/确认是不同事实；没有原主体、原对象和独立回执时保持待核验 |

后续补齐的是原订单、批准计划、实际履约和客户确认之间的可追溯关联；应先核对现有领域服务，不能再新建一套订单域或依据字段存在宣称交付完成。§2.3 的认知接线、原任务回执与前后指标不自动证明真实客户签收、约定交期或完整对外交付闭环，仍须原场景证据。

## 5. 统一单据生命周期规范（AGI 编排契约）

统一跨域读取与结果解释，保留领域状态的含义。销售订单已有商业 `state`、`invoice_status`、`payment_state` 和按明细数量派生的履约维度；旧线性 `status` 是兼容读取，不能覆盖这些正交维度。
跨域投影应携带原对象 ID、所属账号/租户、来源、版本/观测时间和核验状态；过期或来源不可读时回查原系统并保留未知。任务控制态、审批决定和业务完成态分别读取，不把所有业务表迁成同一套 `pending/completed` 枚举。

## 6. 流程自动化与 AGI 编排就绪度矩阵

| 范围 | 已定位的源码与候选证据 | 后续验收证据 |
|---|---|---|
| 采购、发运、服务、财务 | §3 的模型/处理器/调度源码可定位 | 同账号原始输入、批准、业务写入与独立读回；源码定位不代表全链通过 |
| 销售与客户交付 | §4 的订单模型和事务执行入口可定位；§2.3 另列只读提交观察与原任务审批的候选回归 | 原计划确认后不中途换计划；履约/会计/导出/原承诺交期/客户确认逐项回读；候选 SQLite 证据不代替完整交付验收 |
| 跨入口统一 | §9 的来源关系与具体静态缺口 | 同一集成提交的原子准入、恢复、权限、核验及各客户端回归；开放 PR 不计为 main 已完成 |

## 7. 断点与行动项（按依赖落地）

1. P0：先收敛 §9 的能力合同、准入身份、审批消费、幂等与状态投影，迁移仍独立派发的旧入口。
2. P1：再整合浏览器候选、模型容量、上下文、业务核验与观测；逐入口核对，不用公共入口的单测替代其他消费者。
3. P1/P2：各业务域和外部执行器按原领域身份接回执与反馈；沿现有销售订单、履约与交付回执补齐原承诺交期和客户确认。采购、发运、服务、财务的 WorkflowDefinition 与事件触发复用原权限、审批和执行链，观察、决策、执行、记录与学习均按 §6 核对原始场景；不新建订单权威源或在本文另定风险策略。合入顺序由原仓库流程决定，本表是技术依赖，不能代替排队批准。

## 8. 维护约定

- 业务域/状态机变更同步 §3–§6；组件归属或调用方迁移同步 §9，更新精确提交、替代路径、剩余边界和验收结果。
- 本文档为纯文档 SSOT，沿用 [SSOT_INDEX.md](../SSOT_INDEX.md) 的 `docs-ssot` 登记；未新增机器检查器，不虚构 enabled 领域。登记 lint 通过只证明文档一致，不证明业务通过。
- 来源、权限、事件、价格、发布配置仍在各原领域维护；这里只记录跨域关系，不复制其配置值。新增兼容入口须指向现有实现；退出旧路径须给出删除或纯转发证据。

## 9. 组件权威来源、迁移与验收

### 9.1 判定口径与共同边界

以下是 **14 项统一性核查范围，不是已证实的 14 套重复实现**。状态列保留 2026-11-21 指定基线的源码核查结论，不冒充当前集成提交的验收结果；集成候选契约见 §2.2–2.4，关闭证据按 §9.4 更新。“已定位”仅表示当时已读源码；“候选”指当时未合入的 PR；“待核验”表示证据不足，不等同于缺失。实现、分支回归、main 合入、同 SHA 发布和真实业务验收分别记录，不相互替代。

- 按职责确定决策拥有方。宿主沿用 AgentOrchestrator；MODstore、Para、Kellai 保留各自领域记录，通过适配器关联原请求/任务/回执，不强制跨进程共用一张表或直接调用宿主实例。
- 请求键、task、run、step/call、attempt、外部任务 ID、会话/轮次和 trace 分别表达不同身份。保留其映射及账号/租户/Mod/工作区范围；trace 仅作观测，不作为幂等键或任务主键。
- 风险源、完整 ToolSpec 合同、模型目录和权限过滤视图分层维护。审批依现有注册策略、硬边界、当前权限与原批准内容决定；不得用模型参数、远端 readOnlyHint 或新入口扩权，也不在纯文档中改写现有风险策略。
- 原子准入、执行队列租约和副作用账本分别解决创建、worker 归属和执行结果核对。未知写入保留原身份，先查询原回执；对端没有精确请求键查询且 task ID 丢失时保留人工核对，不换键、换 CLI、换通道或重放脚本。不承诺跨系统 exactly-once。
- `accepted`、HTTP 200、SSE EOF、审批通过、CLI 文字、页面变化和产物生成均不能单独宣告业务完成。公共分类、领域独立读回和 Business Harness 汇总分层复用；记忆引用证据与来源，不覆盖原事实。
- `FHD/mods/ → FHD/XCAGI/mods/` 和源 workflow → 根 `.github/workflows/` 已有生成关系，不计作独立实现。市场包目录、员工花名册、运行时工具目录与官网能力证据职责不同；统一关联，不合成一张万能目录。

### 9.2 组件清单与迁移责任

下表记录原始 `171418352d…` 核查快照；其中“main”均指该快照，不是当前分支的实时状态。“收敛动作”是待落实和验证的要求；不因写入本文就变成已实现。链接指向基线已有文件，候选新增浏览器文件另用固定提交链接。后续已纳入集成的来源见 §9.3，发布与业务结果仍须独立回读。

| 项 / 优先级 | 现有职责与源码依据 | 调用方及收敛动作 | 原始核查发现 / 后续来源 |
|---|---|---|---|
| U01 执行准入 / P0 | [unified_task](../../app/application/agent_orchestrator/unified_task.py)、[task_plan](../../app/application/agent_orchestrator/task_plan.py) 和 [Orchestrator](../../app/application/agent_orchestrator/orchestrator.py) 共用执行核心 | 聊天、任务 API、公共 tools/skills、管理端员工、Mod/SDK、移动 relay 共享稳定请求键和原子准入；旧入口只做鉴权/参数适配 | 已定位不同准入路径；[tools_execute](../../app/fastapi_routes/tools_execute.py) 未登记路径仍可转 archive；#3440/#3441 候选 |
| U02 状态与回执 / P0 | [AgentTask](../../app/application/agent_orchestrator/task_models.py) 是跨运行投影；[AgentRun/Step/Call](../../app/application/agent_orchestrator/run_models.py)、[任务队列](../../app/application/agent_orchestrator/task_execution_models.py)、员工账本各有事实粒度 | 按原 task/run/attempt 综合运行、队列控制和业务回执；迟到快照不覆盖新代次；不能只信聊天或只忽略队列故障 | 已定位分层；#3441/#3433 候选；等待态具体问题见 U14 |
| U03 权限与审批 / P0 | [AutonomyGuard](../../app/domain/autonomy/autonomy_guard.py)、[审批持久化](../../app/application/workflow/approval_persistence.py)、[执行 grant](../../app/application/agent_orchestrator/approval_grant.py) | 公共工具、员工子工具、排队/恢复绑定当前主体、范围、完整计划和工具合同；保留业务审批、运行 grant、当前权限检查各自职责 | [员工写审批](../../app/application/employee_runtime/write_approval.py) 已复用原策略，并非另一审批引擎；#3440/#3441 扩充绑定候选 |
| U04 能力定义与发现 / P0 | [风险表](../../config/risk_actions.registry.json) → [执行 registry](../../app/services/tools_execution/registry.py) 合并 MCP → [ToolSpec](../../app/application/agent_orchestrator/tool_spec.py) 组合 schema/合同；[注册能力](../../app/application/tools/registered_capabilities.py) 提供模型视图 | 小 C、Planner、MCP、REST 与员工按实际权限发现能力；[旧 workflow 目录](../../app/application/tools/workflow.py) 的别名/手工描述绑定规范动作，缺 handler 的 schema 不冒充可执行能力 | 主链派生已存在；动态扩展、完整输入输出合同及旧别名消费仍需对齐，#3440/#3443 候选 |
| U05 幂等与恢复 / P0 | [执行租约](../../app/application/agent_orchestrator/execution_lease.py)、[安全续接](../../app/application/agent_orchestrator/run_lifecycle.py)、[队列仓储](../../app/application/agent_orchestrator/task_execution_sql_repository.py) | 工具、远端派工、自维护和脚本入口共用原请求与结果语义；区分未派发、明确失败、未知副作用；metadata 不冒充分布式互斥 | 已有机制，跨消费者闭环待验；#3437/#3440/#3441 候选 |
| U06 浏览器与桌面 / P1 | main 已有 AIOPEN 持屏和 MCP 入口；[#3430 直接执行器](https://github.com/42433422/XCMAX/blob/8a165d72c5e8620e2243d28dbf9ceacfd6dd9563/FHD/app/desktop_automation/computer_browser.py) 与 [#3434 直接执行器](https://github.com/42433422/XCMAX/blob/a224a9a92ed970bd2cb8a42cca6399756a61d088/FHD/app/infrastructure/browser/runtime.py) 均管理 context/origin/locator/核验 | 直接 Playwright 候选需选定共同运行时/政策实现，并明确保留、适配或退休范围；OS 桌面、持屏页面、MCP 传输和 Agent 动态决策保留分层 | 两个直接候选已确认职责重叠，文件尚不在 main；#3439 的会话持有/决策循环不能当重复引擎删除 |
| U07 模型路由与容量 / P1 | [账号选路](../../app/application/market_llm/routing.py)、[容量目录](../../app/infrastructure/llm/model_context_windows.py) 与原 MODstore LiteLLM | 各操作按实际选中模型取容量；同次请求的预算和发送共用一次选路，文字不盖掉视觉；摘要使用独立输入/输出预算，不带 Planner 工具合同 | main 静态目录仍有折半/32K 上限；#3443 候选贯穿容量；路由预算一致性待验 |
| U08 对话与任务上下文 / P1 | [ContextWindowManager](../../app/application/agent_orchestrator/context_window_manager.py)、[workflow_session](../../app/application/ai_chat/workflow_session.py)、[会话仓储](../../app/application/task_conversation_store.py) | 历史/摘要只提供输入投影；已接受澄清、审批、任务代次和业务记忆保留原持久权威，恢复核对 revision 与范围 | 压缩组件已存在；#3433/#3443 职责交叉须同版本验收 |
| U09 结果核验与反馈 / P1 | [公共结果分类](../../app/domain/task_lifecycle/results.py) 已被 [员工 verifier](../../app/application/employee_runtime/result_verifier.py) 复用；[Business Harness](../../app/application/agent_orchestrator/business_harness.py) 汇总身份与业务证据 | 首次执行、超时、重启和账本回读消费一致分类；各业务验证器读取原对象，反馈记忆附证据，不能再建平行成功判定 | 已有共用核心；#3437/#3441/#3398 为消费者补齐候选 |
| U10 Trace、错误、耗时 / P1 | [HTTP Trace](../../app/middleware/neuro_http_trace.py)、[NeuroBus tracer](../../app/neuro_bus/tracer.py)、[模型遥测](../../app/infrastructure/llm/genai_telemetry.py) | HTTP/流/工具 attempt/模型/前端保留父子关联和各层 span，使用真实持续时间；观测故障不重发业务、不覆盖原错误 | 多 span 属正常分层；#3438 传播与终态计时候选 |
| U11 定时与自治调度 / P1 | [CI 调度规范](../../../docs/CI_SSOT.md)、[自治手册](../../../docs/autonomy.md)、[员工 scheduler](../../app/application/employee_runtime/scheduler.py) 及 MODstore 原调度 | 同一业务 job 明确唯一触发拥有方、稳定任务身份和恢复查询；多种调度器存在不等于重复触发，逐 job 核对 | #3396/#3398/#3437 候选；未完成全部 job 运行审计，不宣称已消除重复调度 |
| U12 客来来与数据接入 / P2 | [Kellai 绑定应用层](../../app/application/kellai_binding_app_service.py)、原客户草稿/跟进和 [ELT](../../app/application/elt/) | 宿主与 Kellai 关联原连接、授权和 request_id；配对不等于发送授权，accepted/送达/已读分别回执；ELT 保留源文件和预演确认 | #3435 及配套 Kellai #2 候选；不另造模型池或客户事实库，未据候选声明真实送达 |
| U13 市场资源目录 / P2 | [Mod 商店门面](../../app/application/mod_store_catalog_app.py)、[员工花名册](../../config/duty_roster.json) 和各原领域目录 | 模块/员工分类共用原包身份、授权、安装与完整分页；商品包、员工身份、工具动作和公开能力证据不互相替代 | #3415 为界面/目录消费候选；未证明需要合并底层存储 |
| U14 前端状态投影 / P1 | [planned_workflow_dispatch](../../app/application/ai_chat/planned_workflow_dispatch.py)、[agentRunExecution](../../frontend/src/utils/agentRunExecution.ts) 与各客户端读回 | 聊天、任务页、审批页、移动端以原运行/队列/回执投影，回调或流结束不独立完成任务 | main 静态发现等待态用 `setdefault`，不能覆盖已有 completed；#3446 修复叠在 #3441，本轮未执行该反例 |

### 9.3 候选身份快照与整合约束

2026-11-21 原始 API 核查时，下列 PR 均 open、未合入。表中 head 是来源快照，不是实时 PR 状态或测试通过声明；候选变化须重读代码差异及该提交检查。正文中的旧 SHA、测试总数和 mergeable 标志不代替合入或发布证据。

| PR | 核查 head | 接入关系 |
|---|---|---|
| [#3440](https://github.com/42433422/XCMAX/pull/3440) | `8440f9a32ceb95e2d578d1fe80e66355986bf027` | 工具入口、授权范围与安全重试；与 #3441 共改员工/工具入口，须语义整合 |
| [#3441](https://github.com/42433422/XCMAX/pull/3441) | `910babadc74559628ae3713b11b686e2dcd50c6c` | 原子准入/状态候选；其 [§2.2](https://github.com/42433422/XCMAX/blob/910babadc74559628ae3713b11b686e2dcd50c6c/FHD/docs/architecture/PROCESS_FLOW_SSOT.md) 为来源实现证据；统一执行整合已将说明保留在本文 §2.2，main 状态仍以实际合入回执为准 |
| [#3446](https://github.com/42433422/XCMAX/pull/3446) | `8728855690accb824594f1d1671e6232817a40ff` | 来源叠在 #3441 的 `910babad…` 上；2026-11-21 已改以 main 为 base，但祖先依赖仍须随 #3441 一并核验 |
| [#3433](https://github.com/42433422/XCMAX/pull/3433) | `a28ed80eaa0d7bc1db97fcd1bb6d2aa190d129a9` | 上下文/澄清/恢复；metadata base SHA 为 `48f8f40d…`，需核对主线差异与 #3443 交叉修改 |
| [#3443](https://github.com/42433422/XCMAX/pull/3443) | `cfbbb44adb2bea1473e0afcef41b9335a8669127` | 真实模型容量、摘要和预算接入；保留完整工具合同及原业务记忆 |
| [#3430](https://github.com/42433422/XCMAX/pull/3430) | `8a165d72c5e8620e2243d28dbf9ceacfd6dd9563` | 桌面与直接浏览器；先处理 U06 重叠 |
| [#3434](https://github.com/42433422/XCMAX/pull/3434) | `a224a9a92ed970bd2cb8a42cca6399756a61d088` | AIOPEN 桥接与直接浏览器；与 #3430 统一站点/文件/结果政策 |
| [#3439](https://github.com/42433422/XCMAX/pull/3439) | `b959ae0ce377466bb31f86f13590b6f489f8352f` | MCP 持久会话与动态观察决策，接统一授权和原步骤身份 |
| [#3437](https://github.com/42433422/XCMAX/pull/3437) | `7989dfe541f4af0aee68247f196164032a87f119` | 原生回执、幂等及恢复消费者 |
| [#3438](https://github.com/42433422/XCMAX/pull/3438) | `d17e7e84274bb79c151316348e3e432d96c03151` | 跨层 Trace、错误与持续时间，不改变业务权威 |
| [#3435](https://github.com/42433422/XCMAX/pull/3435) | `de1e26d479223df7e140b5fbeca604b60e430c7d` | 宿主客来来；配套 [Kellai #2](https://github.com/42433422/kellai/pull/2) 还需核对 gitlink、scope 和真实回执 |
| [#3398](https://github.com/42433422/XCMAX/pull/3398) | `59034f0d4893000950bcda4a70fc2ed4e74cd8c6` | 企业自治、预算与业务反馈；原 MODstore 事务和资金责任不由宿主摘要替代 |
| [#3396](https://github.com/42433422/XCMAX/pull/3396) | `a0cf41c3f3d9007089d327fc86241938ce4eed72` | 调度治理来源；与 #3398 的包含关系须按提交祖先核对，不重复应用 |
| [#3415](https://github.com/42433422/XCMAX/pull/3415) | `ae2ddf0094ef326155b1ceaf5314252c9c5e8f47` | 市场模块/员工分类，复用原目录和安装链 |

本表不授权整批合入，不修改原主序列或架构评审。整合者逐项记录“保留 / 适配并指向替代提交 / 退休并证明旧调用方退出 / 仍未完成”。已有集成 PR（如 #3418）不因包含旧 head 自动涵盖本表的新 head；有文件重叠也不自动等于同责重复。

### 9.4 验收与关闭条件

每项关闭记录须包含 U 编号、被验提交、入口/场景、原 request/task/run/attempt 映射、独立业务回执、测试或 CI 链接和剩余边界。敏感账号、客户数据和正文使用权限受控证据；公开文档只放必要身份摘要。缺环境、skip、未运行不记通过；业务 unknown 不记业务完成，正确保留 unknown 并禁止重放的负向测试可通过对应保护合同验收。

| 验收组 | 必须证明的行为 | 可复用的现有测试入口（不是本轮通过记录） |
|---|---|---|
| 准入与调用方迁移 | 同范围同键并发一个赢家，同范围同键改内容拒绝；跨账号/租户/Mod 不得复用原任务或回执；事务失败不留半条 task/run；旧无键客户端明确能力边界；各入口独立验证 | [registered capabilities](../../tests/test_application/test_registered_capabilities.py)、#3441 新增准入回归 |
| 权限与审批 | 换主体/租户/Mod/员工权限/工作区/计划/工具合同拒绝旧批准；排队与恢复重新核对；批准仅续接原动作 | [approval persistence](../../tests/test_application/test_approval_persistence.py)、[employee write approval](../../tests/application/test_employee_runtime_write_approval.py) |
| 恢复与副作用 | 发送后丢回包、崩溃、租约过期、多设备部分成功只查原回执；未知不重放；对端无精确查询保持人工核对 | [tool idempotency](../../tests/test_application/test_tool_idempotency.py)、[native recovery](../../tests/test_application/test_native_task_recovery.py)、[task execution](../../tests/test_application/test_task_execution_repository.py) |
| 状态与投影 | waiting/unknown/paused 不被 success/EOF 覆盖；队列故障可见；迟到 worker/旧 run 不覆盖新代次；聊天/桌面/移动与原回执一致 | [task lifecycle](../../tests/test_domain/test_task_lifecycle_acceptance.py)、#3446 等待态反例 |
| 容量与上下文 | 原问候携完整工具目录按实际模型选路；预算/发送同一能力快照；工具调用/回执成组，已接受澄清保留；摘要失败不推进游标 | [context budget](../../tests/test_application/test_context_budget_regressions.py)、[clarification roundtrip](../../tests/test_application/test_planning_clarification_roundtrip.py) |
| 浏览器与外部适配 | 两个直接候选使用同一套 origin/locator/取消/截止时间/上传下载/核验合同；MCP 丢会话不伪造续接；Kellai/Para 分别核对授权和原请求回执 | #3430/#3434/#3439 的真实浏览器回归、#3435 跨仓回执；缺环境不记通过 |
| 核验、Trace 与记忆 | 公共分类与领域读回一致；ACK/文本不冒充成功；Trace 故障不重发；业务反馈引用原证据和时间，不覆盖事实 | [employee verifier](../../tests/application/test_employee_result_verifier.py)、§9.2 U09/U10 的消费者回归 |

完成文档登记后还须在同一集成提交验证上述合同，并沿原 CI/评审流程合入；发布与真实业务验收另记精确身份。仅更新本文件不会自动删除旧实现、接通入口或取得生产验收。

## 10. 四份旧对话测试的合同迁移审计（PR #3809）

### 10.1 身份、范围与结论

2026-11-30 独立读取 [main `6c3ab14903fe52d2f63c265352b3d6ca2a8e36dc`](https://github.com/xcagi/XCMAX/tree/6c3ab14903fe52d2f63c265352b3d6ca2a8e36dc) 的四份完整测试及生产消费者；补丁以 [PR #3809 原 HEAD `611953099402890817d6831f595841f9ba6da7de`](https://github.com/xcagi/XCMAX/pull/3809) 为父提交。开始与施工中复核远端 HEAD/main 均未前移，PR 仍 open、未合入。并行审计分别拥有 API、模式/缓存、并发/Kitten 文件；最终交叉审查后以同一组源码哈希联合验证。本节是技术审计与待评审补丁，不是退役、架构、受信目录、合入或发布批准。

静态 inventory 共 **71 个旧测试函数、75 个参数展开节点**：API 34/37、helpers 2/2、intent 34/34、nonblocking 1/2。逐函数表与原 AST 节点集合完全相等；原 assert、mock assert_called/awaited、参数枚举另保存在可机读原始证据。旧套件未在原主干整体执行，75 不是本轮通过数。旧 API 的空 history fixture 和 prompt stub 没有真正断言历史文本到达 provider，不能据此声称历史已受保护。

正式失败 [job 141563319277](https://github.com/xcagi/XCMAX/actions/runs/46331867550/job/141563319277) 的原日志已直接读取：first parent `6c3ab149…` 缺 `FHD/config/ci_test_scopes.json`，要求独立主干批准。此补丁不修改目录、选测程序、通配范围或其批准记录；四个原测试路径恢复为现役合同回归，也不等于首版目录已受信任。

分类含义：`MIGRATED_CONTRACT/EQUIVALENT` 保留业务不变量并给出当前实现及回归；`NEEDS_TEST_ADDED` 补足入口保护；`DEFECT_FIXED/GAP_PATCHED` 先复现再修复；`RETIRE_IMPLEMENTATION/RETIRE_*` 仅建议退出旧内部算法、标签或无消费者分支，不自动删除仍有业务意义的保护；`MIXED/RETIREMENT_REVIEW_REQUIRED` 必须拆分裁决，不能统计成全等价。

### 10.2 已复现缺口与最小生产修复

| 缺口 | 复现证据 | 当前修复与边界 |
|---|---|---|
| 输入预算只校验输出和请求字节，未约束实际文本 | 原候选独立 worktree、最终依赖环境：8 个预算拒绝反例实际 HTTP 200，另 2 个允许样例通过 | `model_gateway._prepare_body` 复用既有估算器、`ModelLimits.input_budget` 与受信 route；计算最终 input/instructions/tools/text/prompt 可见文本，预留实际 output 及既有 256 token 余量。超限先于供应商、账本和扣费拒绝；不截断原输入、不加第二个压缩器。图片/文件/原生密文的具体 opaque 字段只从估算副本排除，原请求照传。启发估算不是精确 tokenizer/多模态容量保证。prompt.variables 是交叉复核发现的第一版补丁漏项，另留修复前后证据。 |
| Settings 保存的 offline/local 未进入公共聊天 | 真实 SQL/可信 actor 的 6 个负例：五种保存值仍调用 runtime，basic 未绑定 offline；附件另 1 个负例仍调用模型证据入口 | 复用 `tenant_workspace_prefs` 与受信 `_bound_actor`，显式请求 → 已绑定 request mode → aiMode → aiModel → 当前配置；不按 body user_id 读他人偏好。JSON/stream 准备转 `to_thread`，返回 body 携带规范 mode；直接聊天/附件增强前阻断离线模型路径。读异常上传原边界，不静默联网。该缺口在指定 main 已存在，不能归因于本次删测试。 |
| request mode 的 local 别名未与环境模式一致 | 修复前一项 local 被解析成 online；早期另七项导入错误不计业务缺陷 | 环境、请求 ContextVar、离线准入共用既有别名表；不改变 current mode 的请求隔离与异常恢复。 |

生产改动限于五个现役文件：`app/infrastructure/xiaox/model_gateway.py`、`app/infrastructure/llm/client.py`、`app/application/planner_compat/offline.py`、`app/application/planner_compat_service.py`、`app/application/ai_chat_app_service.py`。不恢复 ApiMixin、IntentMixin、旧缓存、旧工具模板或第二套压缩循环；没有新增运行时模块、第三方依赖、数据库表或迁移。复用已锁 SDK/SQL/ContextVar/原预算与偏好组件，新增内容是这些已有组件间的合同校验与入口接线。

### 10.3 API 的全部 34 个旧函数

表中测试路径相对于 `FHD/tests/`；旧行号固定于上述 main。行内迁移含义必须结合最后一列，不将工具静态文案当实际执行、不将 trace 存储当公开字段兼容。

| ID | 旧测试及行号 | 分类 | 业务保护与当前落点/测试 | 可退役部分或边界 |
|---|---|---|---|---|
| API-01 | `test_conversation_default_output_fits_route_and_explicit_overflow_still_fails` L56–84 | NEEDS_TEST_ADDED | 默认输出=min系统默认/受信输出上限；显式512保持；显式超限不能发模型请求。原压缩器output_tokens同值由现役统一input_budget替代，旧ChatCompletions error字典不是公开HTTP协议。 当前：`app/infrastructure/xiaox/model_gateway.py::_prepare_body`。测试：`test_services/test_conversation_api.py::test_conversation_output_budget_uses_qualified_route` / `test_services/test_conversation_api.py::test_same_input_uses_selected_capacity_and_actual_output_reserve` | 旧调用CWM/mock参数及error.reason字段可随ApiMixin退役，输出容量和拒绝前无I/O必须保留。 |
| API-02 | `test_budget_uses_selected_provider_or_explicit_model` L89–118 | DEFECT_FIXED | 旧2个provider/model参数均断言超输入预算时不调用供应商；原候选gateway缺输入容量检查，8个HTTP负控实际200，补丁按受信route/实际输出余量拒绝。追加复核中间补丁漏prompt.variables，2个HTTP负控实际200；最终纳入同一投影，4个prompt明文/typed-media节点通过且原样透传。 当前：`app/application/agent_runtime/gateway.py::run_runtime_task_async` / `app/infrastructure/xiaox/model_gateway.py::_prepare_body`。测试：`test_services/test_conversation_api.py::test_oversized_context_is_rejected_before_provider_or_billing` / `test_services/test_conversation_api.py::test_same_input_uses_selected_capacity_and_actual_output_reserve` / `test_services/test_conversation_api.py::test_prompt_variables_respect_text_budget_and_preserve_original_payload` / `test_application/test_xiaox_model_gateway.py::test_route_and_tools_cannot_be_changed_by_model` | 任意call_llm_api(model=...)换路不可恢复；现役路由由认证账号和原run固定，不同model请求被409拒绝。 |
| API-03 | `TestMakeAiResponseCacheKey::test_deterministic_key` L125–128 | RETIRE_IMPLEMENTATION | 同一message/context缓存键确定性。 当前：`app/application/ai_chat/dialogue_memory.py::prepare_chat_turn`。测试：`test_services/test_conversation_api_helpers.py::test_identical_owned_turn_replays_original_receipt` | 旧进程回复缓存不再生产调用；同一轮幂等/回读须转由原SQL身份测试，不宣称同一个hash算法仍存在。 |
| API-04 | `TestMakeAiResponseCacheKey::test_different_messages_different_keys` L130–133 | MIGRATED_CONTRACT | 不同消息不能错误复用回复。 当前：`app/application/ai_chat/dialogue_memory.py::prepare_chat_turn`。测试：`test_services/test_conversation_api_helpers.py::test_case_or_whitespace_change_cannot_reuse_another_inputs_receipt` | 旧缓存key API退役；不同输入的同轮冲突由SQL防重保护。 |
| API-05 | `TestMakeAiResponseCacheKey::test_different_contexts_different_keys` L135–138 | MIGRATED_CONTRACT | 不同上下文不能互串回复。 当前：`app/application/ai_chat/dialogue_memory.py::conversation_key`。测试：`test_services/test_conversation_api_helpers.py::test_other_context_cannot_replay_original_turn` | 旧ctx_hash拼接退役；用户/租户/Mod/会话身份隔离应以新测试为准。 |
| API-06 | `TestMakeAiResponseCacheKey::test_case_insensitive` L140–143 | RETIRE_IMPLEMENTATION | Hello与hello曾被认定相同回复缓存key。 当前：`app/application/ai_chat/dialogue_memory.py`。测试：`test_services/test_conversation_api_helpers.py::test_case_or_whitespace_change_cannot_reuse_another_inputs_receipt` | 业务消息大小写可能有意义；仅为缓存命中而casefold不应恢复，不能把语义不同输入当原执行回执。 |
| API-07 | `TestMakeAiResponseCacheKey::test_whitespace_stripped` L145–148 | RETIRE_IMPLEMENTATION | 首尾空白曾被归一到同一回复缓存key。 当前：`app/application/ai_chat/dialogue_memory.py`。测试：`test_services/test_conversation_api_helpers.py::test_case_or_whitespace_change_cannot_reuse_another_inputs_receipt` | 旧优化键可退役；是否规范化新输入由统一conversation fingerprint合同裁决。 |
| API-08 | `TestCallAiOffline::test_with_known_intent` L156–163 | RETIRE_IMPLEMENTATION | final_intent=create_order时离线模板回显intent，action=offline_response。 当前：`app/domain/shared_services/conversation/manager.py::AIConversationService.chat` / `app/application/agent_runtime/chat.py::_run_runtime_chat`。测试：`test_services/test_conversation_intent.py` | 旧intent驱动离线模板不是业务执行；不应在runtime配置/资格不足时伪装业务继续。模式消费者是否全部迁移依intent矩阵审定。 |
| API-09 | `TestCallAiOffline::test_with_unknown_intent` L166–173 | RETIRE_IMPLEMENTATION | unknown intent时离线模板包含离线模式。 当前：`app/application/agent_runtime/chat.py::_run_runtime_chat`。测试：`test_services/test_conversation_intent.py` | 旧模板文案和offline_response标签随旧路径退役；当前应有明确setup blocked回执。 |
| API-10 | `TestCallAiOffline::test_with_primary_intent_fallback` L176–183 | RETIRE_IMPLEMENTATION | 缺final_intent时旧模板改用primary_intent。 当前：`app/domain/shared_services/conversation/manager.py::AIConversationService.chat`。测试：`test_services/test_conversation_intent.py` | primary_intent的旧内部回显优先级可退役，不构成执行或权限事实。 |
| API-11 | `TestMaybeAttachKittenWeb::test_no_kitten_analyzer_returns_unchanged` L190–198 | NEEDS_TEST_ADDED | 未开启kitten时不添加web_search_results。 当前：`app/application/kitten_planner_context.py::kitten_reply_attachments` / `app/application/planner_compat/runtime.py::merge_kitten_attachments`。测试：`test_application/test_kitten_planner_context.py::test_kitten_single_entry_preserves_runtime_receipt[ordinary]` | Kitten仍在真实CompatChatApplication.single→fast_paths→ChatTurnExecutor→execute_mainline→merge链使用，本轮补组合入口断言；原runtime正文/状态/run_id保持。测试用stub隔离认证/搜索/内核，不冒充真实模型/HTTP认证通过。 |
| API-12 | `TestMaybeAttachKittenWeb::test_attaches_web_search_results` L200–217 | NEEDS_TEST_ADDED | Kitten输出保留web_search_results与原meta字典。 当前：`app/application/kitten_planner_context.py::kitten_reply_attachments` / `app/application/planner_compat/runtime.py::merge_kitten_attachments`。测试：`test_application/test_kitten_planner_context.py::test_kitten_single_entry_preserves_runtime_receipt[results]` | Kitten仍在真实CompatChatApplication.single→fast_paths→ChatTurnExecutor→execute_mainline→merge链使用，本轮补组合入口断言；原runtime正文/状态/run_id保持。测试用stub隔离认证/搜索/内核，不冒充真实模型/HTTP认证通过。 |
| API-13 | `TestMaybeAttachKittenWeb::test_attaches_web_search_error` L219–234 | NEEDS_TEST_ADDED | Kitten失败输出web_search_error=timeout。 当前：`app/application/kitten_planner_context.py::kitten_reply_attachments` / `app/application/planner_compat/runtime.py::merge_kitten_attachments`。测试：`test_application/test_kitten_planner_context.py::test_kitten_single_entry_preserves_runtime_receipt[error]` | Kitten仍在真实CompatChatApplication.single→fast_paths→ChatTurnExecutor→execute_mainline→merge链使用，本轮补组合入口断言；原runtime正文/状态/run_id保持。测试用stub隔离认证/搜索/内核，不冒充真实模型/HTTP认证通过。 |
| API-14 | `TestMaybeAttachKittenWeb::test_creates_data_dict_if_missing` L236–251 | NEEDS_TEST_ADDED | 基础response没有data时也可建立Kitten数据容器。 当前：`app/application/kitten_planner_context.py::kitten_reply_attachments` / `app/application/planner_compat/runtime.py::merge_kitten_attachments`。测试：`test_application/test_kitten_planner_context.py::test_kitten_single_entry_preserves_runtime_receipt[missing-data]` | Kitten仍在真实CompatChatApplication.single→fast_paths→ChatTurnExecutor→execute_mainline→merge链使用，本轮补组合入口断言；原runtime正文/状态/run_id保持。测试用stub隔离认证/搜索/内核，不冒充真实模型/HTTP认证通过。 |
| API-15 | `TestExecuteOrGenerateResponse::test_missing_slots_returns_slot_fill` L259–274 | MIGRATED_CONTRACT | 缺必要参数要暂停提问；旧action=slot_fill、data含missing_slots。 当前：`app/infrastructure/xiaox/tools.py::XiaoxToolBridge` / `app/application/agent_runtime/chat.py::runtime_chat_payload`。测试：`test_application/test_xiaox_tools.py::test_request_input_is_durable_and_blocks_additional_actions` / `test_application/test_xiaox_goal_lifecycle.py::test_dynamic_clarification_and_actions_keep_original_goal_and_sql_parent` / `test_services/test_conversation_api.py::test_compatibility_chat_keeps_canonical_response_fields` | 暂停/澄清是保留业务合同；slot_fill内部标签迁为needs_user_input/clarification，不能恢复旧rule对话循环。 |
| API-16 | `TestExecuteOrGenerateResponse::test_tool_key_returns_tool_call` L277–294 | RETIRE_IMPLEMENTATION | 有tool_key时旧响应action=tool_call/data.tool_key=products。 当前：`app/infrastructure/xiaox/tools.py::XiaoxToolBridge` / `app/application/agent_runtime/chat.py::runtime_chat_payload`。测试：`test_application/test_xiaox_goal_lifecycle.py::test_dynamic_clarification_and_actions_keep_original_goal_and_sql_parent` / `test_application/test_xiaox_runtime.py::test_verified_child_receipts_are_projected_not_fabricated` | 旧tool_key→静态文案不证明工具执行，现役受控动作及原回执替代；字符串标签和旧映射可退役。 |
| API-17 | `TestExecuteOrGenerateResponse::test_offline_mode_calls_offline` L297–313 | RETIRE_IMPLEMENTATION | ai_mode=offline从_execute_or_generate_response转_call_ai_offline。 当前：`app/domain/shared_services/conversation/manager.py::AIConversationService.chat`。测试：`test_services/test_conversation_intent.py` | 与旧API08-10相同：不恢复竞争分支；模式业务含义由intent专项审定。 |
| API-18 | `TestExecuteOrGenerateResponse::test_online_mode_calls_ai` L316–350 | MIXED | 普通模型答复文本保持；原action=ai_response，data.provider/model/llm_trace三项也有实际断言。 当前：`app/application/agent_runtime/chat.py::runtime_chat_payload` / `app/infrastructure/xiaox/model_gateway.py::_finish`。测试：`test_services/test_conversation_api.py::test_compatibility_chat_keeps_canonical_response_fields` / `test_services/test_conversation_api.py::test_model_usage_is_queryable_after_sql_reopen` / `test_application/test_xiaox_model_observability.py::test_responses_emit_sdk_span_on_original_task_and_persist_final_observation` | 文本与实际模型事实保留；后端TraceRecorder仍实际读取旧llm_trace并入账，原生run_id回执绕过此包装；前端仅有新route_metadata读取/存储路径，尚未证明每轮原生输出均有等价字段。旧公开data schema仍待架构裁决，详见api-consumer-review.md。 |
| API-19 | `TestExecuteOrGenerateResponse::test_online_mode_fallback_on_empty_response` L353–378 | MIXED | choices=[]时旧fallback不建议联系人工客服，并请求补业务对象/结果。 当前：`app/application/agent_runtime/xiaox_runtime.py` / `app/domain/task_lifecycle/agent_runtime_results.py`。测试：`test_application/test_xiaox_runtime.py::test_empty_model_turn_is_not_a_completed_reply` | 无输出不得成功已有blocked状态覆盖；旧fallback标签可建议退役。原“不引导联系人工客服”及“请补业务对象和期望结果”是用户回复合同，所引节点未验证公开回复，UNVERIFIED/待架构裁决，不能随泛化文案一并宣称等价。 |
| API-20 | `TestBuildToolCallResponse::test_known_tool_key` L385–396 | RETIRE_IMPLEMENTATION | products静态工具模板action=tool_call且包含查询。 当前：`app/infrastructure/xiaox/tools.py` / `app/application/agent_runtime/chat.py::stream_runtime_event`。测试：`test_application/test_xiaox_runtime.py::test_verified_child_receipts_are_projected_not_fabricated` | 只证明模板文字，不证明产品查询执行；应由受控工具真实回执/进度合同替代。 |
| API-21 | `TestBuildToolCallResponse::test_unknown_tool_key` L398–409 | RETIRE_IMPLEMENTATION | 未知custom_tool也返回tool_call并回显名字。 当前：`app/infrastructure/xiaox/tool_names.py` / `app/infrastructure/xiaox/model_gateway.py::_validate_output_item`。测试：`test_application/test_xiaox_model_gateway.py::test_route_and_tools_cannot_be_changed_by_model` / `test_application/test_xiaox_model_gateway.py::test_unadvertised_native_or_forged_tool_proposals_never_reach_runtime` | 未知名字不能扩大授权工具目录；无回执的工具调用文案不应恢复。 |
| API-22 | `TestBuildToolCallResponse::test_habit_suggestion_appended` L411–421 | RETIREMENT_REVIEW_REQUIRED | 生成tool_call时自动追加旧habit建议文字。 当前：`app/domain/shared_services/conversation/manager.py::_check_habit_suggestion` / `app/application/agent_runtime/goal_admission.py::_context_evidence`。测试：`test_application/test_xiaox_goal_admission.py::test_live_memory_recall_uses_scoped_owner_and_ignores_caller_evidence` | 旧helper已无生产调用，但原尾缀由通用回复文本消费，缺调用不等于产品取消；MemoryV2/RAG和前端最近8条关键词建议均非个人习惯尾缀等价。保留待架构裁决，详见api-consumer-review.md。 |
| API-23 | `TestCallLlmApi::test_returns_none_when_no_provider` L429–436 | MIGRATED_CONTRACT | 没有provider时返回None，不发模型请求。 当前：`app/application/agent_runtime/gateway.py::run_runtime_task_async` / `app/application/agent_runtime/chat.py::_run_runtime_chat`。测试：`test_application/test_xiaox_gateway.py::test_detailed_setup_failure_retains_original_chat_task` / `test_application/test_xiaox_gateway.py::test_missing_deployment_config_preserves_original_run_pointer_without_replanning` | 无路由不得执行保留；None的无类型失败可退役，现役setup blocked及原run必须保留。 |
| API-24 | `TestCallLlmApi::test_returns_result_from_provider` L439–477 | MIXED | 原provider答复、model/provider_id、total_tokens、_last_llm_trace以及Neuro通知单次/准确用量。 当前：`app/infrastructure/xiaox/model_gateway.py::_finish` / `app/infrastructure/llm/genai_telemetry.py::ModelRequestObservation`。测试：`test_services/test_conversation_api.py::test_model_usage_is_queryable_after_sql_reopen` / `test_application/test_xiaox_model_observability.py::test_responses_emit_sdk_span_on_original_task_and_persist_final_observation` | 已结算原模型与用量有SQL/OTel覆盖；_last_llm_trace不应跨请求保存。ai.completed有真实订阅，会增requests/错误率分母及可选metric，市场适配器仍发布；原生路径没有等价桥接，Neuro观察合同待架构裁决，详见api-consumer-review.md。 |
| API-25 | `TestCallLlmApi::test_handles_exception` L480–487 | MIGRATED_CONTRACT | provider选择ConnectionError曾吞为None。 当前：`app/application/agent_runtime/gateway.py` / `app/infrastructure/xiaox/model_gateway.py`。测试：`test_application/test_xiaox_gateway.py::test_startup_failure_has_durable_blocked_parent_and_no_replay` / `test_application/test_xiaox_model_gateway_settlement.py::test_connect_failure_retries_on_same_route_and_charges_each_attempt_once` / `test_application/test_xiaox_model_gateway_settlement.py::test_uncertain_provider_failure_never_replays_request` | 可恢复失败不误成功并保留原任务；无分类None返回及吞错做法退役。 |
| API-26 | `TestContextWindowManagerIntegration::test_call_llm_api_invokes_context_window_manager` L497–544 | RETIRE_IMPLEMENTATION | call_llm_api必须调用ContextWindowManager.compress一次。 当前：`app/application/agent_runtime/gateway.py::run_runtime_task_async` / `app/infrastructure/xiaox/transport.py::XiaoxTransport`。测试：`test_application/test_xiaox_gateway.py::test_creates_independent_parent_with_private_resume_contract` / `test_infrastructure/test_xiaox_transport_contract.py::test_compaction_keeps_one_native_turn_and_requires_its_completed_item` | 压缩由SDK承担；不得为了mock调用次数恢复第二套CWM压缩循环。新输入保护补丁独立限制文本预算。 |
| API-27 | `TestContextWindowManagerIntegration::test_call_llm_api_trace_contains_compression_fields` L547–586 | RETIRE_IMPLEMENTATION | 压缩trace必须含noop、pre/post条数、tokens_saved=0、version2.1.0、latency0.5。 当前：`app/infrastructure/xiaox/transport.py::compact_thread` / `app/infrastructure/xiaox/lifecycle.py`。测试：`test_infrastructure/test_xiaox_transport_contract.py::test_compaction_keeps_one_native_turn_and_requires_its_completed_item` | 旧CWM实现版本/估计指标不是SDK真实遥测；不能编造字段来等价。以原生compaction完成事实替代且独立评审认可观察字段迁移。 |
| API-28 | `TestContextWindowManagerIntegration::test_call_llm_api_no_compression_when_under_budget` L589–625 | MIXED | 预算内不压缩、tokens_saved=0且仅主模型一次Neuro通知。 当前：`app/infrastructure/xiaox/model_gateway.py::_prepare_body` / `app/infrastructure/xiaox/model_gateway.py::_finish`。测试：`test_services/test_conversation_api.py::test_same_input_uses_selected_capacity_and_actual_output_reserve` / `test_application/test_xiaox_model_observability.py::test_responses_emit_sdk_span_on_original_task_and_persist_final_observation` | 预算内原文直传和单个HTTP模型请求由新测试覆盖；SDK是否压缩及Neuro单次通知未等价验证，ai.completed现役订阅统计仍待裁决，不虚报保留。 |
| API-29 | `TestContextWindowManagerIntegration::test_call_llm_api_compression_saves_tokens_notifies_neuro` L628–670 | RETIREMENT_REVIEW_REQUIRED | 压缩节约500 tokens时Neuro第二次通知model=context-window-manager、token_count=500。 当前：`app/infrastructure/xiaox/transport.py::compact_thread` / `app/neuro_bus/application_neuro_bridge.py::neuro_notify_ai_model_roundtrip`。测试：`test_infrastructure/test_xiaox_transport_contract.py::test_compaction_keeps_one_native_turn_and_requires_its_completed_item` | 节约估计不是实际token消费；旧synthetic事件会额外增加真实ai.completed订阅的requests/错误率分母。订阅未读取token_count，但观察口径确实改变；建议取消误导性完成事件，仍须独立批准或另定compaction指标，详见api-consumer-review.md。 |
| API-30 | `TestTokenUsagePersisted::test_call_llm_api_persists_token_usage` L680–711 | MIGRATED_CONTRACT | 实际prompt/completion/total、model、provider一次写账；source=conversation_service。 当前：`app/infrastructure/xiaox/model_gateway.py::_finish` / `app/infrastructure/billing/model_reservation.py::settle_model_usage`。测试：`test_services/test_conversation_api.py::test_model_usage_is_queryable_after_sql_reopen` / `test_application/test_xiaox_model_gateway.py::test_usage_event_replay_does_not_double_count` / `test_application/test_xiaox_model_gateway.py::test_wallet_reserved_before_io_and_actual_usage_settles_once` | 真实用量与单次结算保留；source归属改为xiaox.model_gateway，不能为了旧标签写第二笔账。 |
| API-31 | `TestTokenUsagePersisted::test_call_llm_api_record_failure_does_not_break` L714–743 | RETIRE_IMPLEMENTATION | 账本OSError仍返回成功模型答复。 当前：`app/infrastructure/xiaox/model_gateway.py::_settlement_storage` / `app/infrastructure/xiaox/model_gateway.py::_finish`。测试：`test_application/test_xiaox_model_gateway.py::test_settlement_storage_failure_reports_native_status_without_redispatch` / `test_application/test_xiaox_model_gateway.py::test_missing_usage_is_unknown_and_blocks_next_call` | 旧best-effort成功语义建议退役。已启动SSE保持HTTP 200但流内报告model_settlement_storage_failed，原请求标unknown/reconcile；JSON缺失用量的502及后续409由missing_usage节点验证，不把HTTP 200当业务成功。 |
| API-32 | `TestTokenUsagePersisted::test_end_to_end_token_usage_queryable` L746–786 | NEEDS_TEST_ADDED | call后公开query_local_token_usage可查询prompt/completion/total、单次数和按model分组。 当前：`app/infrastructure/xiaox/model_gateway.py::_finish` / `app/mod_sdk/employee_tools/usage.py::query_local_token_usage`。测试：`test_services/test_conversation_api.py::test_model_usage_is_queryable_after_sql_reopen` | 新增JSON/SSE HTTP→原SQLrun→新仓库读回→原TOOL_REGISTRY查询的完整合同；不以旧仅mock写账替代。 |
| API-33 | `TestCallAi::test_returns_cached_response` L794–806 | RETIRE_IMPLEMENTATION | 旧回复缓存命中返回cached reply，data.cached=True且不打模型。 当前：`app/application/ai_chat/dialogue_memory.py::prepare_chat_turn`。测试：`test_services/test_conversation_api_helpers.py::test_identical_owned_turn_replays_original_receipt` | 进程语义缓存已退役；原SQL同轮回执重放及授权隔离另保留。不得恢复仅凭message/model复用跨轮答复。 |
| API-34 | `TestCallAi::test_returns_fallback_on_no_choices` L809–824 | MIXED | 模型None/无choices时fallback且不导向人工客服。 当前：`app/application/agent_runtime/xiaox_runtime.py` / `app/application/agent_runtime/chat.py::runtime_chat_payload`。测试：`test_application/test_xiaox_runtime.py::test_empty_model_turn_is_not_a_completed_reply` / `test_application/test_xiaox_gateway.py::test_detailed_setup_failure_retains_original_chat_task` | 无输出不得成功已有blocked状态覆盖；旧fallback标签可建议退役。原“不引导联系人工客服”的用户回复保护未由所引状态节点验证，UNVERIFIED/待架构裁决；现役真实原因与原任务仍须保留。 |

### 10.4 Helpers 与 intent 的全部 36 个旧函数

下表 `PASS` 只指新替代节点在本地受控边界执行通过。模型识别质量、存量偏好自动搬迁和前端持久迁移不因此通过。相同 source 或旧 skip flag 的多个节点保留独立行，避免用“意图测试已退役”掩盖遗漏。

证据分层：source/skip flag 节点属于 **ENTRY_GUARD**，真实应用/聊天链运行到 `run_runtime_task` spy，验证原目标、单次委派及失败状态，没有执行模型意图推理；JSON/stream 准备 heartbeat 与 batch 节点分别检查线程/模式/身份传播，下游以受控执行函数替代。保存偏好与缓存重放节点使用真实 SQL 和可信 actor/owner 边界，但同样不代表供应商或客户端端到端验收。

| 旧节点 | 旧断言合同 | 当前处置 | 活跃位置与新增保护 | 本地结果 |
|---|---|---|---|---|
| `test_conversation_api_helpers.py::test_ai_response_cache_key_normalizes` | k1 == k2<br>len(k1) == 64 | RETIRE_INTERNAL_ALGORITHM_WITH_REPLACEMENT：旧message.strip().lower()与64位key为已无消费者回复缓存的算法，不应把大小写/空白不同输入当相同执行。现役保留输入原文，用同scope+turn+指纹回放原回执。 | `app/application/ai_chat/dialogue_memory.py:prepare_chat_turn/_input_fingerprint/_same_input`; `test_conversation_api_helpers.py::test_identical_owned_turn_replays_original_receipt`, `test_conversation_api_helpers.py::test_case_or_whitespace_change_cannot_reuse_another_inputs_receipt`, `test_conversation_api_helpers.py::test_same_text_in_a_new_turn_requires_new_execution` | PASS |
| `test_conversation_api_helpers.py::test_ai_response_cache_key_diff_context` | k1 != k2 | EQUIVALENT_BUSINESS_WITH_STRONGER_REGRESSION：隔离合同仍保留并增强到真实SQL/持久回执：owner/tenant/Mod/conversation不同不能读回原答复；复用他人SQL session被拒绝。 | `app/application/ai_chat/dialogue_memory.py:conversation_key/prepare_chat_turn; app/domain/shared_services/conversation_service.py:lock_conversation_session`; `test_conversation_api_helpers.py::test_other_context_cannot_replay_original_turn` | PASS |
| `test_conversation_intent.py::TestIsProSource::test_pro` | m._is_pro_source('pro') is True | RETIRE_INTERNAL_CLASSIFIER_KEEP_PUBLIC_ALIAS：旧pro布尔分支属于第二套意图选择器；所有旧source字符串在现役process_chat都保留原目标且只调用同一gateway，不能选择第二个执行器。 | `app/application/ai_chat_app_service.py:process_chat/_process_chat_impl → app/application/agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_all_legacy_source_aliases_use_the_same_runtime` | PASS_FOR_ENTRY_GUARDS |
| `test_conversation_intent.py::TestIsProSource::test_pro_mode` | m._is_pro_source('pro_mode') is True | RETIRE_INTERNAL_CLASSIFIER_KEEP_PUBLIC_ALIAS：旧pro布尔分支属于第二套意图选择器；所有旧source字符串在现役process_chat都保留原目标且只调用同一gateway，不能选择第二个执行器。 | `app/application/ai_chat_app_service.py:process_chat/_process_chat_impl → app/application/agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_all_legacy_source_aliases_use_the_same_runtime` | PASS_FOR_ENTRY_GUARDS |
| `test_conversation_intent.py::TestIsProSource::test_promode` | m._is_pro_source('promode') is True | RETIRE_INTERNAL_CLASSIFIER_KEEP_PUBLIC_ALIAS：旧pro布尔分支属于第二套意图选择器；所有旧source字符串在现役process_chat都保留原目标且只调用同一gateway，不能选择第二个执行器。 | `app/application/ai_chat_app_service.py:process_chat/_process_chat_impl → app/application/agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_all_legacy_source_aliases_use_the_same_runtime` | PASS_FOR_ENTRY_GUARDS |
| `test_conversation_intent.py::TestIsProSource::test_pro_mode_hyphen` | m._is_pro_source('pro-mode') is True | RETIRE_INTERNAL_CLASSIFIER_KEEP_PUBLIC_ALIAS：旧pro布尔分支属于第二套意图选择器；所有旧source字符串在现役process_chat都保留原目标且只调用同一gateway，不能选择第二个执行器。 | `app/application/ai_chat_app_service.py:process_chat/_process_chat_impl → app/application/agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_all_legacy_source_aliases_use_the_same_runtime` | PASS_FOR_ENTRY_GUARDS |
| `test_conversation_intent.py::TestIsProSource::test_pro_upper` | m._is_pro_source('PRO') is True | RETIRE_INTERNAL_CLASSIFIER_KEEP_PUBLIC_ALIAS：旧pro布尔分支属于第二套意图选择器；所有旧source字符串在现役process_chat都保留原目标且只调用同一gateway，不能选择第二个执行器。 | `app/application/ai_chat_app_service.py:process_chat/_process_chat_impl → app/application/agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_all_legacy_source_aliases_use_the_same_runtime` | PASS_FOR_ENTRY_GUARDS |
| `test_conversation_intent.py::TestIsProSource::test_non_pro` | m._is_pro_source('web') is False | RETIRE_INTERNAL_CLASSIFIER_KEEP_PUBLIC_ALIAS：旧pro布尔分支属于第二套意图选择器；所有旧source字符串在现役process_chat都保留原目标且只调用同一gateway，不能选择第二个执行器。 | `app/application/ai_chat_app_service.py:process_chat/_process_chat_impl → app/application/agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_all_legacy_source_aliases_use_the_same_runtime` | PASS_FOR_ENTRY_GUARDS |
| `test_conversation_intent.py::TestIsProSource::test_none` | m._is_pro_source(None) is False | RETIRE_INTERNAL_CLASSIFIER_KEEP_PUBLIC_ALIAS：旧pro布尔分支属于第二套意图选择器；所有旧source字符串在现役process_chat都保留原目标且只调用同一gateway，不能选择第二个执行器。 | `app/application/ai_chat_app_service.py:process_chat/_process_chat_impl → app/application/agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_all_legacy_source_aliases_use_the_same_runtime` | PASS_FOR_ENTRY_GUARDS |
| `test_conversation_intent.py::TestIsProSource::test_empty` | m._is_pro_source('') is False | RETIRE_INTERNAL_CLASSIFIER_KEEP_PUBLIC_ALIAS：旧pro布尔分支属于第二套意图选择器；所有旧source字符串在现役process_chat都保留原目标且只调用同一gateway，不能选择第二个执行器。 | `app/application/ai_chat_app_service.py:process_chat/_process_chat_impl → app/application/agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_all_legacy_source_aliases_use_the_same_runtime` | PASS_FOR_ENTRY_GUARDS |
| `test_conversation_intent.py::TestNormalizeAiMode::test_offline` | IntentMixin._normalize_ai_mode('offline') == 'offline' | EQUIVALENT_WITH_NEW_ENTRY_REGRESSION：环境/请求/离线准入共用现役LLM mode别名规范化；local不再在online进程误走在线。 | `app/infrastructure/llm/client.py:normalize_mode/_env_mode/request_llm_mode; app/application/planner_compat/offline.py:resolve_chat_mode`; `test_conversation_intent.py::test_legacy_mode_aliases_match_environment_and_request_scope` | PASS |
| `test_conversation_intent.py::TestNormalizeAiMode::test_local` | IntentMixin._normalize_ai_mode('local') == 'offline' | GAP_PATCHED：环境/请求/离线准入共用现役LLM mode别名规范化；local不再在online进程误走在线。 | `app/infrastructure/llm/client.py:normalize_mode/_env_mode/request_llm_mode; app/application/planner_compat/offline.py:resolve_chat_mode`; `test_conversation_intent.py::test_legacy_mode_aliases_match_environment_and_request_scope` | PASS |
| `test_conversation_intent.py::TestNormalizeAiMode::test_online` | IntentMixin._normalize_ai_mode('online') == 'online' | EQUIVALENT_WITH_NEW_ENTRY_REGRESSION：环境/请求/离线准入共用现役LLM mode别名规范化；local不再在online进程误走在线。 | `app/infrastructure/llm/client.py:normalize_mode/_env_mode/request_llm_mode; app/application/planner_compat/offline.py:resolve_chat_mode`; `test_conversation_intent.py::test_legacy_mode_aliases_match_environment_and_request_scope` | PASS |
| `test_conversation_intent.py::TestNormalizeAiMode::test_other` | IntentMixin._normalize_ai_mode('deepseek') == 'online' | RETIRE_INTERNAL_CONSTANT_DEFAULT：旧内部None/空/未知恒online不直接移植：未指定或非mode字符串沿原当前配置（包括offline），不强行改为online；basic/pro不是模型模式。 | `app/application/planner_compat/offline.py:resolve_chat_mode; app/infrastructure/llm/client.py:request_llm_mode`; `test_conversation_intent.py::test_unselected_or_unknown_mode_preserves_current_configuration` | PASS |
| `test_conversation_intent.py::TestNormalizeAiMode::test_none` | IntentMixin._normalize_ai_mode(None) == 'online' | RETIRE_INTERNAL_CONSTANT_DEFAULT：旧内部None/空/未知恒online不直接移植：未指定或非mode字符串沿原当前配置（包括offline），不强行改为online；basic/pro不是模型模式。 | `app/application/planner_compat/offline.py:resolve_chat_mode; app/infrastructure/llm/client.py:request_llm_mode`; `test_conversation_intent.py::test_unselected_or_unknown_mode_preserves_current_configuration` | PASS |
| `test_conversation_intent.py::TestNormalizeAiMode::test_empty` | IntentMixin._normalize_ai_mode('') == 'online' | RETIRE_INTERNAL_CONSTANT_DEFAULT：旧内部None/空/未知恒online不直接移植：未指定或非mode字符串沿原当前配置（包括offline），不强行改为online；basic/pro不是模型模式。 | `app/application/planner_compat/offline.py:resolve_chat_mode; app/infrastructure/llm/client.py:request_llm_mode`; `test_conversation_intent.py::test_unselected_or_unknown_mode_preserves_current_configuration` | PASS |
| `test_conversation_intent.py::TestNormalizeAiMode::test_upper` | IntentMixin._normalize_ai_mode('OFFLINE') == 'offline' | EQUIVALENT_WITH_NEW_ENTRY_REGRESSION：环境/请求/离线准入共用现役LLM mode别名规范化；local不再在online进程误走在线。 | `app/infrastructure/llm/client.py:normalize_mode/_env_mode/request_llm_mode; app/application/planner_compat/offline.py:resolve_chat_mode`; `test_conversation_intent.py::test_legacy_mode_aliases_match_environment_and_request_scope` | PASS |
| `test_conversation_intent.py::TestEnvSkipIntentLlm::test_default_false` | IntentMixin._env_skip_intent_llm() is False | RETIRE_SECONDARY_INTENT_SWITCH：XCAGI_SKIP_INTENT_LLM/context.skip_intent_llm仅控制已无消费者的二次意图识别；不能成为跳过唯一runtime或虚报成功的权限。每个旧开关取值均补现役入口行为回归。app/config.py仍有旧开关注释，退役说明需架构评审同步。 | `app/application/ai_chat_app_service.py:process_chat/_process_chat_impl → agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_retired_intent_flags_do_not_bypass_runtime_or_fabricate_success` | PASS_FOR_ENTRY_GUARDS |
| `test_conversation_intent.py::TestEnvSkipIntentLlm::test_1` | IntentMixin._env_skip_intent_llm() is True | RETIRE_SECONDARY_INTENT_SWITCH：XCAGI_SKIP_INTENT_LLM/context.skip_intent_llm仅控制已无消费者的二次意图识别；不能成为跳过唯一runtime或虚报成功的权限。每个旧开关取值均补现役入口行为回归。app/config.py仍有旧开关注释，退役说明需架构评审同步。 | `app/application/ai_chat_app_service.py:process_chat/_process_chat_impl → agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_retired_intent_flags_do_not_bypass_runtime_or_fabricate_success` | PASS_FOR_ENTRY_GUARDS |
| `test_conversation_intent.py::TestEnvSkipIntentLlm::test_true` | IntentMixin._env_skip_intent_llm() is True | RETIRE_SECONDARY_INTENT_SWITCH：XCAGI_SKIP_INTENT_LLM/context.skip_intent_llm仅控制已无消费者的二次意图识别；不能成为跳过唯一runtime或虚报成功的权限。每个旧开关取值均补现役入口行为回归。app/config.py仍有旧开关注释，退役说明需架构评审同步。 | `app/application/ai_chat_app_service.py:process_chat/_process_chat_impl → agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_retired_intent_flags_do_not_bypass_runtime_or_fabricate_success` | PASS_FOR_ENTRY_GUARDS |
| `test_conversation_intent.py::TestEnvSkipIntentLlm::test_yes` | IntentMixin._env_skip_intent_llm() is True | RETIRE_SECONDARY_INTENT_SWITCH：XCAGI_SKIP_INTENT_LLM/context.skip_intent_llm仅控制已无消费者的二次意图识别；不能成为跳过唯一runtime或虚报成功的权限。每个旧开关取值均补现役入口行为回归。app/config.py仍有旧开关注释，退役说明需架构评审同步。 | `app/application/ai_chat_app_service.py:process_chat/_process_chat_impl → agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_retired_intent_flags_do_not_bypass_runtime_or_fabricate_success` | PASS_FOR_ENTRY_GUARDS |
| `test_conversation_intent.py::TestEnvSkipIntentLlm::test_on` | IntentMixin._env_skip_intent_llm() is True | RETIRE_SECONDARY_INTENT_SWITCH：XCAGI_SKIP_INTENT_LLM/context.skip_intent_llm仅控制已无消费者的二次意图识别；不能成为跳过唯一runtime或虚报成功的权限。每个旧开关取值均补现役入口行为回归。app/config.py仍有旧开关注释，退役说明需架构评审同步。 | `app/application/ai_chat_app_service.py:process_chat/_process_chat_impl → agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_retired_intent_flags_do_not_bypass_runtime_or_fabricate_success` | PASS_FOR_ENTRY_GUARDS |
| `test_conversation_intent.py::TestEnvSkipIntentLlm::test_false_value` | IntentMixin._env_skip_intent_llm() is False | RETIRE_SECONDARY_INTENT_SWITCH：XCAGI_SKIP_INTENT_LLM/context.skip_intent_llm仅控制已无消费者的二次意图识别；不能成为跳过唯一runtime或虚报成功的权限。每个旧开关取值均补现役入口行为回归。app/config.py仍有旧开关注释，退役说明需架构评审同步。 | `app/application/ai_chat_app_service.py:process_chat/_process_chat_impl → agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_retired_intent_flags_do_not_bypass_runtime_or_fabricate_success` | PASS_FOR_ENTRY_GUARDS |
| `test_conversation_intent.py::TestEnvSkipIntentLlm::test_empty` | IntentMixin._env_skip_intent_llm() is False | RETIRE_SECONDARY_INTENT_SWITCH：XCAGI_SKIP_INTENT_LLM/context.skip_intent_llm仅控制已无消费者的二次意图识别；不能成为跳过唯一runtime或虚报成功的权限。每个旧开关取值均补现役入口行为回归。app/config.py仍有旧开关注释，退役说明需架构评审同步。 | `app/application/ai_chat_app_service.py:process_chat/_process_chat_impl → agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_retired_intent_flags_do_not_bypass_runtime_or_fabricate_success` | PASS_FOR_ENTRY_GUARDS |
| `test_conversation_intent.py::TestShouldUseRuleOnlyIntent::test_env_skip` | m._should_use_rule_only_intent(None) is True | RETIRE_SECONDARY_INTENT_SWITCH：XCAGI_SKIP_INTENT_LLM/context.skip_intent_llm仅控制已无消费者的二次意图识别；不能成为跳过唯一runtime或虚报成功的权限。每个旧开关取值均补现役入口行为回归。app/config.py仍有旧开关注释，退役说明需架构评审同步。 | `app/application/ai_chat_app_service.py:process_chat/_process_chat_impl → agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_retired_intent_flags_do_not_bypass_runtime_or_fabricate_success` | PASS_FOR_ENTRY_GUARDS |
| `test_conversation_intent.py::TestShouldUseRuleOnlyIntent::test_context_skip` | m._should_use_rule_only_intent({'skip_intent_llm': True}) is True | RETIRE_SECONDARY_INTENT_SWITCH：XCAGI_SKIP_INTENT_LLM/context.skip_intent_llm仅控制已无消费者的二次意图识别；不能成为跳过唯一runtime或虚报成功的权限。每个旧开关取值均补现役入口行为回归。app/config.py仍有旧开关注释，退役说明需架构评审同步。 | `app/application/ai_chat_app_service.py:process_chat/_process_chat_impl → agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_retired_intent_flags_do_not_bypass_runtime_or_fabricate_success` | PASS_FOR_ENTRY_GUARDS |
| `test_conversation_intent.py::TestShouldUseRuleOnlyIntent::test_context_no_skip` | m._should_use_rule_only_intent({'skip_intent_llm': False}) is False | RETIRE_SECONDARY_INTENT_SWITCH：XCAGI_SKIP_INTENT_LLM/context.skip_intent_llm仅控制已无消费者的二次意图识别；不能成为跳过唯一runtime或虚报成功的权限。每个旧开关取值均补现役入口行为回归。app/config.py仍有旧开关注释，退役说明需架构评审同步。 | `app/application/ai_chat_app_service.py:process_chat/_process_chat_impl → agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_retired_intent_flags_do_not_bypass_runtime_or_fabricate_success` | PASS_FOR_ENTRY_GUARDS |
| `test_conversation_intent.py::TestShouldUseRuleOnlyIntent::test_none_context` | m._should_use_rule_only_intent(None) is False | RETIRE_SECONDARY_INTENT_SWITCH：XCAGI_SKIP_INTENT_LLM/context.skip_intent_llm仅控制已无消费者的二次意图识别；不能成为跳过唯一runtime或虚报成功的权限。每个旧开关取值均补现役入口行为回归。app/config.py仍有旧开关注释，退役说明需架构评审同步。 | `app/application/ai_chat_app_service.py:process_chat/_process_chat_impl → agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_retired_intent_flags_do_not_bypass_runtime_or_fabricate_success` | PASS_FOR_ENTRY_GUARDS |
| `test_conversation_intent.py::TestIntentRuleOnlyFast::test_basic` | result['primary_intent'] == 'shipment_generate'<br>result['final_intent'] == 'shipment_generate'<br>result['tool_key'] == 'shipment_generate'<br>result['intent_source'] == 'rule_only_fast'<br>result['slots'] == {} | RETIRE_SECONDARY_INTENT_SCHEMA：primary/final/tool_key/intent_source/is_negated/is_greeting/slots的此旧转换schema无生产调用方。原始业务目标完整进入runtime，工具与审批由现役ToolSpec/真实回执控制；不宣称新模型语义准确率等价。 | `app/application/ai_chat_app_service.py:_process_chat_impl; app/application/agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_all_legacy_source_aliases_use_the_same_runtime`, `test_conversation_intent.py::test_retired_intent_flags_do_not_bypass_runtime_or_fabricate_success` | PASS_FOR_ENTRY_GUARDS; MODEL_INTENT_ACCURACY_UNVERIFIED |
| `test_conversation_intent.py::TestIntentRuleOnlyFast::test_none_result` | result['primary_intent'] is None<br>result['intent_source'] == 'rule_only_fast' | RETIRE_SECONDARY_INTENT_SCHEMA：primary/final/tool_key/intent_source/is_negated/is_greeting/slots的此旧转换schema无生产调用方。原始业务目标完整进入runtime，工具与审批由现役ToolSpec/真实回执控制；不宣称新模型语义准确率等价。 | `app/application/ai_chat_app_service.py:_process_chat_impl; app/application/agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_all_legacy_source_aliases_use_the_same_runtime`, `test_conversation_intent.py::test_retired_intent_flags_do_not_bypass_runtime_or_fabricate_success` | PASS_FOR_ENTRY_GUARDS; MODEL_INTENT_ACCURACY_UNVERIFIED |
| `test_conversation_intent.py::TestIntentRuleOnlyFast::test_empty_dict` | result['primary_intent'] is None<br>result['is_negated'] is False<br>result['is_greeting'] is False | RETIRE_SECONDARY_INTENT_SCHEMA：primary/final/tool_key/intent_source/is_negated/is_greeting/slots的此旧转换schema无生产调用方。原始业务目标完整进入runtime，工具与审批由现役ToolSpec/真实回执控制；不宣称新模型语义准确率等价。 | `app/application/ai_chat_app_service.py:_process_chat_impl; app/application/agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_all_legacy_source_aliases_use_the_same_runtime`, `test_conversation_intent.py::test_retired_intent_flags_do_not_bypass_runtime_or_fabricate_success` | PASS_FOR_ENTRY_GUARDS; MODEL_INTENT_ACCURACY_UNVERIFIED |
| `test_conversation_intent.py::TestConvertRecognizerResult::test_basic` | result['primary_intent'] == 'products'<br>result['tool_key'] == 'products'<br>result['intent_source'] == 'unified_recognizer'<br>result['slots'] == {'key': 'val'} | RETIRE_SECONDARY_INTENT_SCHEMA：primary/final/tool_key/intent_source/is_negated/is_greeting/slots的此旧转换schema无生产调用方。原始业务目标完整进入runtime，工具与审批由现役ToolSpec/真实回执控制；不宣称新模型语义准确率等价。 | `app/application/ai_chat_app_service.py:_process_chat_impl; app/application/agent_runtime/chat.py:_run_runtime_chat`; `test_conversation_intent.py::test_all_legacy_source_aliases_use_the_same_runtime`, `test_conversation_intent.py::test_retired_intent_flags_do_not_bypass_runtime_or_fabricate_success` | PASS_FOR_ENTRY_GUARDS; MODEL_INTENT_ACCURACY_UNVERIFIED |
| `test_conversation_intent.py::TestResolveAiMode::test_preference_offline` | result == 'offline' | GAP_PATCHED：真实Settings仍存aiMode，前端发mode:basic；原候选没有消费偏好。现在仅从受信actor归属的同一tenant/session user_pref: SSOT读，离线禁止增强、模型调用及旧执行器。此缺口base已存在。 | `tenant_workspace_prefs.py:get_owner_preferences/workspace_owner_id_from_user → planner_compat/offline.py:resolve_chat_mode → planner_compat_service.py:_prepare_compat_chat_body → request_llm_mode`; `test_conversation_intent.py::test_saved_offline_preference_blocks_direct_chat_before_enrichment`, `test_conversation_intent.py::test_compat_basic_request_resolves_authenticated_saved_mode`, `test_conversation_intent.py::test_batch_children_resolve_saved_offline_mode_at_the_same_entry` | PASS |
| `test_conversation_intent.py::TestResolveAiMode::test_preference_online` | result == 'online' | GAP_PATCHED：在线偏好与aiMode优先级接入现役入口；显式合法请求mode优先且不重复读取偏好。 | `app/application/planner_compat/offline.py:resolve_chat_mode`; `test_conversation_intent.py::test_current_preference_wins_and_legacy_is_read_without_rewriting`, `test_conversation_intent.py::test_explicit_request_mode_precedes_saved_preference` | PASS |
| `test_conversation_intent.py::TestResolveAiMode::test_legacy_model_migration` | result == 'offline'<br>m.user_preference_service.set_preference.assert_called_once() | LEGACY_READ_PATCHED_CHAT_WRITE_RETIRABLE：当前同归属user_pref:aiModel local/offline已只读兼容。旧测试仅断言set_preference调用一次，未证明落库；热聊天不重写偏好，避免覆盖并行设置。持久迁移仍由现有Settings loadPreferences负责，前端迁移测试本子任务未执行。旧未加user_pref前缀/旧user1命名记录的身份映射未知，不能自动跨归属搬迁。 | `app/application/planner_compat/offline.py:resolve_chat_mode; frontend/src/composables/settings/useSettingsBasics.ts:loadPreferences`; `test_conversation_intent.py::test_saved_offline_preference_blocks_direct_chat_before_enrichment[aiModel-local]`, `test_conversation_intent.py::test_current_preference_wins_and_legacy_is_read_without_rewriting`, `frontend/src/composables/settings/useSettingsBasics.test.ts` | PASS_FOR_CURRENT_SCOPED_READ; FRONTEND_MIGRATION_AND_UNPREFIXED_HISTORICAL_DATA_UNVERIFIED |
| `test_conversation_intent.py::TestResolveAiMode::test_fallback_online` | result == 'online' | RETIRE_UNSAFE_ONLINE_FALLBACK：读取离线偏好失败不能默默外发；此旧fallback_online行为明确改为异常上传原边界，模型和增强0调用，request scope恢复。此为待架构评审的显式安全语义变化。 | `app/application/planner_compat/offline.py:resolve_chat_mode; app/application/ai_chat_app_service.py:process_chat`; `test_conversation_intent.py::test_preference_read_failure_cannot_fall_back_to_online` | PASS |

### 10.5 Nonblocking 的原函数与四项合同

原节点：`FHD/tests/test_services/test_conversation_intent_nonblocking.py::test_concurrent_intent_calls_keep_loop_responsive_and_contexts_isolated`，`neuro_enabled=False/True` 两个实例。新的同一现役服务并发回归覆盖 `reply/error × False/True` 四个实例。

| 合同 | 旧断言与实例 | 候选实现及已有覆盖 | 审计处置 |
|---|---|---|---|
| NB01 同一个服务对象中，两个并发请求的工作线程读取各自 ContextVar | `observed` 必须为 `(first, first)` 与 `(second, second)`；两种 Neuro flag | `conversation/manager.py:294-314` 把每次请求复制后用 `asyncio.to_thread` 交给现役 `AIChatApplicationService.process_chat`；已有 `test_conversation_scope_routing.py::test_nested_non_agent_calls_keep_each_threads_model_without_environment_key` 仅测试分别在线程内绑定模型，不覆盖这个异步入口传递 | 需要补测，已恢复原测试文件路径，测试真实现役薄链，不恢复旧 IntentMixin |
| NB02 await 返回后，两个请求的调用方 ContextVar 保持原值 | `first == ('first', 'first')`，`second == ('second', 'second')`；两种 Neuro flag | `process_chat` 使用 tenant/channel/model rate scope；这些 scopes 的退出逻辑分散存在，没有本入口调用前后联合隔离断言 | 需要补测；新测试还让 gateway 探针修改 worker-local ContextVar，再核对调用方仍为原值，并核对外层 scope 在所有任务后未被污染 |
| NB03 同步识别工作执行期间，事件循环持续可调度 | 两个 blocking recognize 各 `sleep(0.2)`，各自 `loop_ticks_delta > 10`；两种 Neuro flag | 候选 `manager.chat` 中保留 to_thread，但旧测试已删除；没有检索到同入口同强度 heartbeat 回归。`test_json_chat_routes_bind_request_credentials_lazily` 只证明单个 to_thread 能读 client | 需要补测；新测试两条同步 gateway 调用均进入且尚未结束时，独立 heartbeat 必须完成 12 次调度，才释放两个工作线程。使用 Events，取消固定 0.2 秒耗时阈值 |
| NB04 原 Neuro/普通 recognizer 两个分支均满足上述合同 | 参数 `neuro_enabled=False/True`，假结果分别直接取值 / 取 recognizer_result | 原 `intent.py` 被删除，调用链统一到 Xiaox；`test_chat_runtime_retirement.py::test_production_cannot_import_retired_conversation_engines` 只保护退役模块边界 | 两套 recognizer 及它们的结果解包是退役实现，不能据此退役 NB01–NB03。新测试保留两个旧 flag 值，证实它们都走同一现役链并满足同样合同；这不是对删除 CI 范围的批准 |

### 10.6 等价、补测与待裁决边界

- **保持并补测：**输出/可见文本预算与受信 route、模型失败和等待态、实际单次计量与公开用量读回、按 owner/tenant/Mod/conversation/turn 的持久回执隔离、模式别名与已保存偏好、请求上下文隔离和事件循环响应性。回执重放使用原 SQL 身份，不能用消息大小写归一缓存跨轮冒充原执行。
- **Kitten 必须保留：**实际 `CompatChatApplication.single → fast_paths → ChatTurnExecutor → execute_mainline → merge_kitten_attachments` 仍在运行。新 6 实例核对普通/关闭/结果/错误/异常/缺 data，完整保留原正文、状态和回执。旧文件已有一项 `test_kitten_analyzer_with_business_db_success` 无断言，明确不算合同证据；真实检索与 stream 附件组合尚未执行。
- **可退出的旧内部约束：**SHA-256 长度与 strip/lower 算法、pro 布尔分类器、二次意图识别开关及结果解包、静态 tool_call/offline 文案标签、CWM 2.1.0 版本/调用次数/估计 trace、跨请求 `_last_llm_trace` 容器。业务目标、授权、缺参数等待、无输出不成功、原回执隔离继续由表中现役合同保护。旧计量落库失败仍报成功、偏好读取失败强制在线均与现役保护冲突，补丁明确保留失败/待核对；该语义变化须独立架构评审。
- **不能宣称等价，保留裁决：**API-18 旧公开 `data.provider/model/llm_trace` 响应形状；API-22 habit 学习建议尾缀；API-24 Neuro 模型 roundtrip 通知；API-29 把压缩节约量作为第二次完成通知；API-19/34 空答复时不引导人工客服、请求补充业务对象和期望结果的用户回复保护。当前 SQL/OTel/MemoryV2 或 blocked 状态不自动证明这些字段、UI 行为、订阅事件或回复引导等价。不得为旧计数伪造模型消费或双记账。
- **历史偏好迁移仍未知：**现役同归属 `user_pref:aiModel` 可只读兼容；旧无前缀/raw user1 记录如何映射到可信 tenant/session 未获证，不自动跨归属搬迁。本轮真实保存偏好的正向用例使用 tenant:7/tenant:8；无租户的 session-user owner 分支仅静态追踪，未执行该正向场景。Settings 原有持久迁移与真实客户端未执行，`UNVERIFIED`。

### 10.7 验证证据与未执行项

本地原始日志、JUnit、完整命令、依赖版本、旧测试 AST inventory、源码 SHA-256 和负控探针作为本次独立证据附件保留。最终联合验证结果及源码身份由本节后续记录和 PR 审计说明共同定位；不引用旧 c826 提交的全量统计。

最终联合范围 **19 个模块，539 passed / 0 failed / 0 errors / 0 skipped，87.77 秒**；`integrated-final.xml` 与 `integrated-final.log` 相符，`integrated-final-manifest.json` 证明被测生产/测试文件前后 SHA-256 完全相同。四个恢复路径分别 API 34、helpers 9、intent 53、nonblocking 4，共 100 项；Kitten 文件 21 项，其中新增 6 项。已有 Kitten 无断言节点虽被 pytest 计入通过数，仍不计业务合同覆盖。初版联合的 535 项只作中间证据，不替代追加 prompt 修复后的 539 项。

| 反例或检查 | 实际结果与身份 |
|---|---|
| 原 `6119530` 生产源码上的预算回归 | 8 failed / 2 passed / 18 deselected；原 worktree 和负例 AST 身份另存 manifest |
| 初版预算补丁漏计 prompt.variables | 2 failed / 2 passed / 30 deselected；明确是修复中间源码，不冒充原 HEAD |
| 保存偏好未消费 / offline 附件仍增强 | 6 failed / 1 failed；日志分别记录修复前实际 gateway / collect_evidence 调用 |
| 移除 manager 的线程切换 | 4 failed，事件循环阻塞；只注入独立测试进程，生产文件未变 |
| 不传播 ContextVar 到 worker | 4 failed，worker 读到 unset；只注入独立测试进程 |
| 移除 Kitten 最终附件合并 | 5 failed / 1 passed / 15 deselected；普通非 Kitten 请求通过，五个附件分支失败 |
| 最终 11 个改动 Python 文件 | Ruff check、Ruff format --check、git diff --check 均执行通过 |

最终 pytest 命令（cwd=`FHD`；完整解释器、命令数组、依赖与时间戳见原始 manifest）：

```bash
python -m pytest \
  tests/test_services/test_conversation_api.py \
  tests/test_services/test_conversation_api_helpers.py \
  tests/test_services/test_conversation_intent.py \
  tests/test_services/test_conversation_intent_nonblocking.py \
  tests/test_services/test_conversation_scope_routing.py \
  tests/test_application/test_kitten_planner_context.py \
  tests/test_application/test_planner_compat_offline_boundary.py \
  tests/test_infrastructure/test_llm_client.py \
  tests/test_application/test_chat_runtime_retirement.py \
  tests/test_application/test_chat_single_flight.py \
  tests/test_application/test_xiaox_model_gateway.py \
  tests/test_application/test_xiaox_model_gateway_settlement.py \
  tests/test_application/test_xiaox_model_observability.py \
  tests/test_application/test_xiaox_gateway.py \
  tests/test_application/test_xiaox_runtime.py \
  tests/test_application/test_xiaox_tools.py \
  tests/test_application/test_xiaox_goal_lifecycle.py \
  tests/test_application/test_xiaox_goal_admission.py \
  tests/test_infrastructure/test_xiaox_transport_contract.py \
  --no-cov -q -o 'addopts=--tb=short -p no:xdist --import-mode=importlib' \
  --junitxml=integrated-final.xml
```

解释器 Python 3.12.14，关键依赖 pytest 9.1.1 / pytest-asyncio 1.4.0 / anyio 4.14.2 / openai 2.45.0 / SQLAlchemy 2.0.51；沿现有隔离 venv 的 system-site-packages 使用其余已安装库（如 numpy 2.3.5），**未执行完整 uv sync**，208 个实际 distribution 版本另存 `environment-versions.json`。早期 pytest 插件版本冲突、缺 openai/bm25s 的导入失败完整保留，不当业务缺陷或通过数。未加 xfail/skip、未降仓库 warnings-as-error、未改测试或 CI 阈值；本次 `--no-cov` 不提供覆盖率证明。

真实供应商/原生 CLI 资格、精确 tokenizer 与媒体 token、模型业务意图准确率、PostgreSQL、四端真机、全仓测试/覆盖率、部署与同 SHA 业务验收均为 **UNVERIFIED**。本地 HTTP transport/模型/搜索边界使用受控替代；SQL、范围与现役调用链的测试只证明各自注明的边界。任何未执行现役节点只作静态映射，不计通过。

## 11. 002 层级任务自主分解与统一内核衔接

### 11.1 范围、身份与唯一执行链

本节对应 002.01–002.48。审计基线是 main `6c3ab14903fe52d2f63c265352b3d6ca2a8e36dc`；实施从 #3809 `654e06268910c11e99ea452c68bc1a5a942418be` 开始，沿用其已收敛的 canonical 入口。#3802、#3805、#3820 的架构方向用于约束接缝，不能将这些来源或其他候选的测试回执计作本次验收。合并主干更新、最终提交及测试身份以本 PR 的冻结验证记录为准。

Codex 通过原工具目录自动发现 `task_plan_read` 与 `task_plan_revise`。简单目标可以沿原 `execute_action` 直接执行，不强制先建树，不继承旧 `_split` 的三个子任务下限。复杂目标由同一 SDK 决定策略、节点数量、细化顺序和停止条件；宿主只校验边界，不生成替代计划、不执行规划循环。一次提交可以只有一个子目标，可以先建立复合目标再逐层细化。

目标树保存在原 AgentRun 的 `metadata.runtime_hierarchy`；根运行只保存唯一的 `runtime_hierarchy_owner_run_id`，防止后代和兄弟各建一套可绕开全局限制的计划。`parent_node_id` 表示目标归属，`execution_dependencies` 表示展开后的叶节点执行依赖，两者分开。逻辑复合节点不是另一个执行器：原子节点绑定现有 call、task 和单动作 run，仍经原统一派工、LangGraph、AgentToolExecutor、审批及业务读回。没有新增 SQL 表、JSON 任务账本、并发队列或独立 HTN 调度器。

原目标和需求引文在首版冻结。每次局部修改在原 SQL 事务内检查 `expected_version`、当前授权代次、实际调用回执和实时能力目录，追加完整修订依据后 CAS 提交；旧快照不能覆盖已落库计划、调用或根归属。已提交叶及其祖先不能删除、改写或改动已消费的展开依赖，回执与版本保留。未执行的直接子目标可以局部替换；模型先读当前版本再提交，不能用冲突覆盖其他修改。

`task_plan_read` 对目标树分页，保留完整摘要和整体完成状态；SDK 反馈仅包含缺口节点 ID 与小页视图。目标核验只增加结构和回执映射，不复制整树目标正文到每次请求。权限和执行身份始终来自可信宿主及原 SQL 祖先调用；可选上下文的选择不能删除审批、租户或安全约束。

### 11.2 48 项实施与证据边界

下表“工程接通”表示实现和对应本地合同可检查，**不表示真实模型能力、生产环境或建议指标已验收**。“模型待验”表示选择或语义判断由实际 Codex 负责，需要冻结真实样本验证。“局部实现”明确保留当前能力边界。真实任务失败、阻塞和跳过均不得计为成功。

| 编号 | 已接通机制 | 当前验收边界 |
|---|---|---|
| 002.01 | 原直接执行入口与按需建树并存；SDK 按复杂度选择 | 工程接通；简单任务不必要拆分率待真实样本测量 |
| 002.02 | 严格协议允许单个子任务，不含至少三个限制 | 工程接通；一子任务和原子终止有合同回归 |
| 002.03 | 原子节点须声明实时工具、动作和 schema 摘要，或明确待满足条件 | 工程接通；实际可调用性由原目录校验，语义识别模型待验 |
| 002.04 | 复合节点可保留未展开状态，不能直接当业务成功 | 工程接通；复合识别质量模型待验 |
| 002.05 | direct、serial、parallel、rolling、defer 策略及理由进入修订记录 | 工程接通；模型自主选择质量待验，parallel 不新增并发执行器 |
| 002.06 | 保存直接执行与拆分成本估计及收益理由，提示优先避免无收益拆分 | 局部实现；估计明确标记 model_estimates_not_measured，收益预测未标定 |
| 002.07 | 原始目标摘要冻结，原 task/run 与整树唯一归属绑定 | 工程接通；改写原目标被拒绝 |
| 002.08 | 每个节点保存直接父 ID，经同一原计划追溯根；执行叶绑定原 task/run | 工程接通；拒绝移动已存在分支身份及伪造调用关联 |
| 002.09 | 原子、复合节点和多层嵌套使用同一严格协议 | 工程接通；三级以上 SQL 集成链路有明确夹具边界 |
| 002.10 | 目标归属树与叶依赖 DAG 分离，共用 graphlib 和原 PlanGraph 校验 | 工程接通；自引用、祖先依赖、跨分支环和非法引用被拒绝 |
| 002.11 | 所有当前计划、调用映射和修订保存在原 SQL AgentRun 账本 | 工程接通；不设第二事实源，SQLite 恢复与首版候选 PostgreSQL 合同已覆盖，生产实例另验 |
| 002.12 | 保存完整提案、前版本摘要、树摘要、原因和策略 | 工程接通；版本 CAS、同提案重放及陈旧快照保护有回归 |
| 002.13 | 同一 SDK 可对任意未完成复合节点提交下一层局部细化 | 工程接通；自主递归决策模型待验 |
| 002.14 | 模型按剩余资源决定深度，宿主限制深度 8、非根节点 128、单次子节点 32、修订 64 | 工程接通；数值为安全上限，不强制模型拆到上限 |
| 002.15 | 有实际能力的原子节点停止递归，复合未展开仍为缺口 | 工程接通；停止粒度的业务适当性模型待验 |
| 002.16 | 规范化重复目标、身份/依赖循环、无结构变化修订及原无进展调用门禁 | 工程接通；语义改写重复仍需模型识别和根核验 |
| 002.17 | 根范围唯一计划所有者及全树节点上限；嵌套运行不能另建树绕过 | 工程接通；原物理父子任务限制继续生效 |
| 002.18 | 达边界拒绝提交，反馈要求在权限内执行、缩减未执行计划或明确阻塞 | 工程接通；不能删必要需求或把边界阻塞改成完成 |
| 002.19 | 需求范围、可用动作、上下文选择、预算与独占资源沿父子关系收敛 | 工程接通；安全身份不可由提案重写 |
| 002.20 | 冻结原文引文需求，每层声明覆盖完整；最终独立评审再次检查原始全文 | 局部实现；声明覆盖为 100% 不等于语义必要需求覆盖实测 100% |
| 002.21 | 确定性拦截规范化重复目标，提示模型检查语义重叠 | 局部实现；未声称任意近义重复的确定性识别率 |
| 002.22 | 拦截非法依赖、声明的独占资源无序冲突、预算与权限冲突 | 局部实现；未声明的业务语义冲突由模型及原业务校验处理 |
| 002.23 | 提交时核对实时动作目录、schema、原 PlanGraph；执行时仍经原工具门禁 | 工程接通；无法调用的节点须显式阻塞，不能凭计划成功 |
| 002.24 | 最多四个候选保存成本、风险、预期成功率、收益与选择理由 | 工程接通；候选为模型估计，必要性与择优效果待真实任务验收 |
| 002.25 | 先建主要复合目标，再按近期待执行范围细化；只读分页 | 工程接通；没有一次性生成完整树的要求 |
| 002.26 | 新观察可触发原 SDK 下一轮局部修订，历史效果与剩余缺口保留 | 工程接通；未知效果不重发，不自动替换已提交失败操作 |
| 002.27 | 未执行直接子节点可替换，移除旧子树时完整重验依赖和覆盖 | 工程接通；不受旧 split_request_sha256 整份冻结清单限制 |
| 002.28 | 已提交叶及祖先、已消费依赖、原调用身份和原回执不可重解释 | 工程接通；读操作也复用原叶调用，换 call_id 不触发重复业务 |
| 002.29 | 原 SQL guarded transaction 内局部版本 CAS，根归属与计划提交原子一致 | 工程接通；回滚、重开仓储和并发归属有 SQLite/PostgreSQL 回归，生产并发另验 |
| 002.30 | 修订重验全树覆盖、依赖、当前能力、权限、资源与预算 | 工程接通；旧核验报告不能证明新版本完成 |
| 002.31 | 复用原根预算、已用量、预留与独立核验额度；后代不新增预算池 | 工程接通；层级额度仅进一步收窄 |
| 002.32 | 模型可按节点分配预算，子额度总和及单额度不得超过父范围 | 工程接通；跨子树消费按原 SQL 调用去重计算，不以模型成本估计扣账 |
| 002.33 | 所有层级继续受原根预算和单活跃业务子调用准入控制 | 工程接通；当前 max_active_children=1，未实现额外并行派工 |
| 002.34 | 声明动作逐层交集；Employee 委派、显式连续执行及恢复重建原 SQL 权限边界 | 工程接通；不信任模型传来的 parent、goal_node 或 approval 字段 |
| 002.35 | 可选业务上下文按 context_keys 收窄，原身份、授权、审批仍完整保留 | 工程接通；树分页及核验结构摘要限制重复上下文 |
| 002.36 | 沿原 call 结算/取消释放已确认未消耗预留，未执行计划额度不另占资金 | 复用现有治理；未知效果和未结清费用仍保留原预留，不能为续跑擅自释放 |
| 002.37 | 每个原子动作从原 canonical bridge 进入单动作 run 和 AgentToolExecutor | 工程接通；复合节点不生成竞争 Runtime |
| 002.38 | 模型通过已有工具调用绑定 goal_node_id，由现有任务入口自动派工 | 工程接通；不要求人工复制子任务或指定执行者 |
| 002.39 | 原 SQL 计划、版本、根归属、调用与核验检查点一起恢复 | 工程接通；本地重建仓储及重放原身份已覆盖，真实进程/生产库另验 |
| 002.40 | 原子独立业务回执逐层汇总，任意允许深度的父节点投影一致 | 工程接通；未展开、失败、未知和取消向上传播，不吞掉缺口 |
| 002.41 | 每层完成仅来自下级原 SQL 业务证明，Agent 自报和规划工具 success 不计完成 | 工程接通；不是每个复合节点新开一套评审或执行循环 |
| 002.42 | 所有必要叶有证据后，原 goal_verifier 独立检查完整 original_request | 工程接通；核验、恢复、SQL 收尾、UI 和企业认知同查当前 hierarchy_digest |
| 002.43 | 原 run metadata/events 保存决策、版本、完整提案、节点与资源变化 | 工程接通；沿原观测和分页工具读取，不建立新遥测事实源 |
| 002.44 | 返回声明覆盖、精确重复率、声明可执行率、节点/深度、估计与实际账本费用 | 局部实现；没有将声明指标包装为语义评分或企业实测成功率 |
| 002.45 | 同账号、租户、Mod 的最近 SQL 历史提供策略/质量/费用；只有精确目标核验通过才标记 verified | 局部实现；是可追溯经验复用，没有证明策略效果持续提升或进行模型训练 |
| 002.46 | 三级以上任务树可实际执行隔离 SQL 业务并恢复原回执 | BLOCKED_REAL；SDK 决策和独立模型响应使用测试夹具，未运行真实模型样本 |
| 002.47 | 版本冲突、限额、部分失败、未完成树、陈旧回执、恢复核验和业务防重有本地故障回归 | 局部验收；真实进程退出、模型超时、生产 PostgreSQL 与远端故障仍需同版本环境 |
| 002.48 | 原目标、计划修订、调用、业务读回、层级摘要与独立报告已形成可核查链路 | BLOCKED_REAL；缺真实企业任务集、业务系统与原始签收证据，不能宣布企业完整验收通过 |

### 11.3 验收口径与保留边界

范围测试使用本任务独立环境和仓库内 vendored LangGraph 来源校验。新增覆盖位于 `tests/domain/test_hierarchical_plan.py`、`tests/test_application/test_xiaox_hierarchy_binding.py`、`test_xiaox_hierarchy_tools.py`、`test_xiaox_hierarchy_authority.py` 与 `tests/test_agent_runtime_hierarchy_integration.py`，并联测受改动影响的现役桥接、预算、SQL 保存、SDK 补偿、核验、恢复和状态消费者。层级 SQL 合同复用原 `admission_sessions` 在 SQLite/PostgreSQL 两种后端参数化，并加入原 `Agent PostgreSQL transactions` CI 作业；原身份、角色及会话证据在账本同一数据库内重验，不 mock 发布授权。最终精确数量、源码摘要与命令在本 PR 冻结验证记录登记；不把重叠子套件通过数相加，也不以旧 #3809 的 PostgreSQL 绿灯替代新增代码的验收。

2026-11-30 首轮本地结果：**771 passed、81 skipped、0 failed，333.19 秒**，27 个去重模块；81 个跳过实例全部为缺少 CI PostgreSQL 服务，其中新层级 SQL 合同 21 个、原生命周期合同 60 个。测试启动提交为 `9f5e77689b01f7a1d87bac4d3709439cfb1d7fe1`，同时合并主干 `6c0e5720fe44bf3094290227d4d2e54ccc67cb6f` 的治理更新；46 个受测生产/测试文件执行前后 SHA-256 一致，合并只调整 CI 目录、分类器及文档；首版发布与这组文件一致，后续修正按新的源码快照单独验证。解释器 Python 3.12.14；实际依赖 pytest 9.2.0、SQLAlchemy 2.0.52、Pydantic 2.13.5、vendored LangGraph 1.2.10 / checkpoint 4.3.0。未执行完整锁文件同步或全仓覆盖率测试，生产锁版本及正式 CI 独立核对。

修正后的联合范围命令（cwd=`FHD`）；前 27 模块沿用首轮范围，末 6 模块对应 CI 暴露的现役接缝：

```bash
python -m pytest \
  tests/domain/test_hierarchical_plan.py \
  tests/test_agent_runtime_hierarchy_integration.py \
  tests/test_application/test_xiaox_hierarchy_binding.py \
  tests/test_application/test_xiaox_hierarchy_tools.py \
  tests/test_application/test_xiaox_hierarchy_authority.py \
  tests/test_application/test_xiaox_binding.py \
  tests/test_application/test_agent_run_repository.py \
  tests/test_application/test_xiaox_lifecycle.py \
  tests/test_application/test_xiaox_tool_stability.py \
  tests/test_application/test_xiaox_tools.py \
  tests/test_application/test_xiaox_mcp_tools.py \
  tests/test_application/test_xiaox_goal_verifier.py \
  tests/test_application/test_goal_verification_task.py \
  tests/test_application/test_xiaox_runtime_compensation.py \
  tests/test_application/test_run_state_dimensions.py \
  tests/test_application/test_enterprise_outcomes.py \
  tests/test_application/test_goal_verification_recovery.py \
  tests/test_application/test_xiaox_queued_runtime.py \
  tests/test_application/test_xiaox_gateway.py \
  tests/test_application/test_xiaox_employee_entry.py \
  tests/test_application/test_xiaox_goal_admission.py \
  tests/test_application/test_xiaox_runtime.py \
  tests/test_application/test_conversation_attachment_groups.py \
  tests/test_application/test_owned_planner_docx_attachments.py \
  tests/application/test_employee_runtime_tool_scope.py \
  tests/application/test_employee_runtime_write_approval.py \
  tests/application/test_employee_memory_isolation.py \
  tests/test_application/test_xiaox_workbook_write.py \
  tests/test_application/test_xiaox_workbook_receipt_recovery.py \
  tests/application/test_employee_runtime_scheduler.py \
  tests/test_application/test_workspace_resume_persistence.py \
  tests/test_application/test_continuity_canonical.py \
  tests/test_routes/test_xcmax_admin_cov.py \
  --no-cov -q --junitxml=002-correction-scope.xml
```

首版发布提交 `0639d7169d596f5132dfb797aea19567b2bcd14c` 的 [Agent PostgreSQL transactions](https://github.com/xcagi/XCMAX/actions/runs/46374359990/job/141698281846) 成功。原始 JUnit 中新增层级 SQL 合同为 42 项：SQLite 21、PostgreSQL 21，均无失败、无跳过；归档 SHA-256 为 `7dc1cbb1343af2d9050e75ef59527ca6ed234f0ac6b04f63699a7e5047e7440b`。这补充了该候选的 PostgreSQL 证据，不替代后续修正提交的 CI。

首版 CI 同时发现实际问题：祖先校验误拒绝宿主自动生成的工作簿子任务身份，5 个可空值类型错误，以及 `goal_verifier.py` 超过既有 40,000 字节结构门槛。本地修正源码提交 `61c86a68aa17fc7ec5025dfc5744ea3545d42a12` 保留原身份校验，仅识别原 SQL 中可证明的宿主默认值；补足类型不变量；将原有纯回执投影原样移入已有 `goal_review_models.py`，没有放宽结构阈值。其 29 模块联合结果为 **815 passed、81 skipped、1 failed，388.86 秒**，49 个受测文件执行前后摘要一致。唯一失败为真实 LibreOfficeDev 26.8 alpha 计算引擎退出 134，原业务回执仍保留、核验保持 blocked；失败不计成功。

完整 CI 又暴露非聊天 Cron 的会话版本误判、旧 continuity 必拒绝结果被层级读取遮盖，以及 #3809 已有 Cron 路由测试的伪造登录 fixture。本地源码提交 `c3ae914c3ab14df8e87eb5c4c4599fe8e40b0a9f` 只对原 SQL 能完整证明的非聊天 Cron 识别相关身份；复用原 continuity 纯拒绝判定，canonical 命令和历史读取仍经过原权限门；路由测试改用原真实 SQL actor/session/tenant 夹具。没有修改生产路由鉴权或新增仓储、进程、调度协议。最终精确范围结果绑定该源码快照登记，不用重叠定向套件的通过数累加。

最终本地修正范围结果为 **1012 passed、81 skipped、1 failed，474.90 秒**，33 个去重模块；54 个受测生产/测试文件在执行前后 SHA-256 完全一致，源码身份为上述 `c3ae914c3ab`。81 个跳过仍全部为未配置本地 PostgreSQL 服务；唯一失败是原真实 Calc 单例，本轮记录引擎退出 137，核验仍为 inconclusive/blocked，没有重发原业务。该结果不是全绿；首版 CI 的其他代码失败场景已在这份同源范围中通过。发布树另行逐文件核对这些摘要，正式 CI 只认新的候选 HEAD 与实际 merge source。

发布前共享分支再次前移，已合并 main `32193320f63fad22d77af4ed99a10b5857c55ec6`（#3827）及 #3809 并行修正 `62d074141457746db24e18522aecba7e4e07dd2b`。本地合解源码为 `a2d8c9b5c6d02d358a1f6ac42862778809767c4a`：上述 54 文件中 50 个保持字节一致，4 个变化文件只涉及纯核验投影复用及 SQL 类型/重复检查收敛。合解后核验 2 模块 **91 passed（55.84 秒）**；SQL/恢复/集成 3 模块 **53 passed、21 PostgreSQL skipped（23.10 秒）**，执行前后源码一致；权限与现役入口另 **87 passed（40.37 秒）**。这些是重叠定向证据，不相加为新一轮全套结果。保留完整 trusted_context 的首次身份检查与真实 SQL 路由认证测试，原并行修复的合法投影搬迁保留且只留一份实现。

真实 Calc 的进一步诊断取得原生 `std::bad_alloc` 和退出码 134；地址空间仍为原 2 GiB，CPU/文件限制未放宽。收敛线程和 allocator 的环境试验同样失败，不能记作修复；初版 CI 对该单例明确为 skipped。这是当前宿主引擎验收阻塞，原层级效果和回执并未重发。引擎入口、限额和测试文件与 #3809 原 `654e0626` 相同，具体原生分配栈未取得，不宣称引擎缺陷已经修复。

新主干合并后的独立治理验证：仓根 `python -m unittest scripts.dev.test_change_classifier` **56 passed**；FHD 的 `test_pr_test_scope`、`test_backend_shards`、`test_workflow_gate_contracts`、`test_business_contract_evidence` 共 **440 passed（36.63 秒）**，其中范围模块从 55 增至 79 项。前端分片原生测试为 **3 passed、3 环境失败**（本地未安装 Vitest），未计成功；正式 CI 用其原依赖环境另验。恢复两条层级领域/集成测试的未来映射，不修改本次 PR 的受信第一父目录或缩减范围。静态检查、源码增长请求与提交前自检继续按仓库门禁执行，填写增长理由不构成人工架构批准。

三级集成用例沿真实隔离 SQL 客户表、可信 actor/审批、LangGraph 和 AgentToolExecutor 创建两个客户，重新构造 repository、binding store 和 bridge 后复用原调用，检查没有第二次业务写入，然后才执行独立原目标评审。模型传输是显式夹具；这证明接缝与本地业务证据链，不证明模型自主能力或企业结果。环境未配置可用的实际模型路由、运行资格回执及真实企业样本，002.46/002.48 保持 BLOCKED_REAL。本地未配置 PostgreSQL 测试连接的条件用例记录为 skipped，不计成功；远端 CI 的实际回执按各自提交单独登记。

当前已提交叶均保留原语义。明确未产生效果的失败可沿原精确重试规则处理，但“不改动失败历史而以另一业务操作替代该叶”尚无层级替代协议；这类情况安全阻塞。未知效果不得重新派发。复合目标的语义充分性仍由原目标评审判定，字符串去重、原文引文和声明覆盖不能证明所有自然语言条件已经识别。经验读取仅在相同授权范围内提供去除业务正文的策略摘要，失败、阻塞和无完整独立报告的历史不会标记为 verified。

[独立安全评审 P2](https://github.com/xcagi/XCMAX/pull/3809#discussion_r4736211247) 仍为未决：#3827 加强受信目录、push 身份及必需节点保留，但同路径测试内容哈希仍来自候选源码，不证明断言没有被削弱。该边界在 002 之前已存在，不能因归属较早或 CI 通过而宣布解决；保留原独立评审与主序列合入要求，不用自填豁免替代批准。

建议验收指标保持原定义：不必要拆分率 ≤5%，必要子目标覆盖 100%，循环/非法依赖/越权拦截 100%，全局预算突破、重启后已提交任务丢失、已完成业务重复执行及父任务虚假成功均为 0，多层递归真实验收成功率 ≥95%。这些数字不是当前实测值。真实评估须预先冻结样本及成功标准，分母包含失败、阻塞和跳过；样本身份、代码提交、模型/路由、原任务与业务回执必须能逐一对应。缺样本或环境时保留未验，不以本地断言推导生产百分比。
