# FHD__docs__architecture__PROCESS_FLOW_SSOT.md hunk 1

- start_line: 203
- symbol: `### 2.5 WG05 替代策略自主生成`
- ours/base/theirs lines: 5/0/9

## base_to_ours

```diff
--- base
+++ ours
@@ -0,0 +1,5 @@
+| H01–H06 反馈验收 | 原事件记录登记、拒绝、失效、选择与切换；`candidate_quality` 及 `recovery_learning_candidate` 读取原 SQL 已提交事实，沿原 RunKnowledge/NeuroBus 提出候选 | 没有独立读回的只读结果不能当作恢复业务成功；学习仍为 proposed/BLOCKED，独立留出、发布授权和真实业务效果不能由候选标志代替 |
+
+候选记录默认五分钟有效；失效保留原记录，重新生成仍消耗原搜索额度。只有新增加的、独立核验的业务成果才解除无进展限制；文字改名、重复观察与模型自评不补充额度。登记和比较不创建业务审批，实际写入仍走原权限、审批、幂等及副作用核对。
+
+验证入口为 `test_strategy_candidates.py`、`test_strategy_assessment.py`、`test_strategy_evidence.py`、`test_xiaox_strategy_candidates.py`，并复验原 `test_plan_revision*`、`test_redecomposition_decisions.py` 和工作簿/客户/父子续跑专项。源代码及范围回归、精确 head 的正式 CI、主线合并与部署身份分别登记在原 [PR #3826](https://github.com/xcagi/XCMAX/pull/3826)。真实模型、客户原件、至少 300 项独立留出场景及策略提升数据尚不能由这些合成输入测试替代；本表不记作 48/48 生产验收完成。
```

## base_to_theirs

```diff
--- base
+++ theirs
@@ -0,0 +1,9 @@
+| H01–H06 反馈验收 | 原事件记录登记、拒绝、失效、选择与切换；原 RunKnowledge 从 SQL 已提交事实观察恢复效果，按原父任务隔离训练与时间后置留出，复用 OnlineLearner 纯评估形成方法建议；采用随原修订提交，未知效果、缺失证据或效果退化撤回建议 | 正常回执入账到独立 QC 之间及严格绑定的回读等待不计成功或退化；只读结果不能冒充业务改善；建议不授予执行权，不替代真实模型、独立效果及发布验收 |
+
+候选记录默认五分钟有效；失效保留原记录，重新生成仍消耗原搜索额度。只有新增加的、独立核验的业务成果才解除无进展限制；文字改名、重复观察与模型自评不补充额度。登记和比较不创建业务审批，实际写入仍走原权限、审批、幂等及副作用核对。
+
+原父任务活动时间沿现有 SQL 快照累计：父线程与子任务执行区间取并集，审批和排队等待不打开执行区间；重拆、重启和同父新子任务共用原总额及独立核验预留。原租约心跳提供已观测时间，崩溃后未确认的尾段单独占额，不冒充实测时长或停止证明。缺少历史执行区间时保留原累计值并等待原事实对账，普通保存不能清空记录、替换已绑定子任务、增加总额或释放未知占额。
+
+开发交付复用原员工文件与 pytest 工具、原 SQL 调用和审批，冻结 Git 身份、原源码、测试及配置；同路径保留全部已核验写入回执，以最后有效版本作为当前成果。原生 pytest 只在审批后运行一次，其完整收集身份与 JUnit 由独立读回核对。原父目标核验在接受结果前再次读当前源码、Git 和 JUnit；任何必要目标未满足或证据改变，父任务都不能成功。客户、库存与工作簿同样继续原父核验入口；子任务已完成不代替父目标完成。
+
+验证入口为 `test_strategy_candidates.py`、`test_strategy_assessment.py`、`test_strategy_evidence.py`、`test_xiaox_strategy_candidates.py`，并复验原 `test_plan_revision*`、`test_redecomposition_decisions.py`、`test_recovery_strategy_evaluation.py` 及开发/工作簿/客户/父子续跑专项。原基线见 [PR #3826](https://github.com/xcagi/XCMAX/pull/3826)；后续增量分别绑定各集成 PR 的精确源码、正式 CI 与主线/部署身份，不能继承旧 head 的测试资格。真实模型、客户原件、至少 300 项独立留出场景及策略提升数据尚不能由这些合成输入测试替代；本表不记作 48/48 生产验收完成。
```

