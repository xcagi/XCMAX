# OpenHands `StuckDetector`（迁移参考）

- 上游：`openhands-sdk==1.64.1`（PyPI，`License-Expression: MIT`）
- 源文件：`openhands/sdk/conversation/stuck_detector.py`
- SHA-256：`15244d4ff6fcc5762bb5da2dde39664348bbe80255c3b2b772dc27ed24b0b3f1`
- 许可证：见同目录 `LICENSE`（MIT）

## 选择理由

需要判断“执行代理是否在原地打转”。上游 `StuckDetector` 是成熟且被持续维护的实现，
已有三类与本宿主可观测数据对齐的模式：动作/观测重复、动作/错误重复、动作/观测交替。
阈值保持上游默认：`action_observation=4`、`action_error=3`、`alternating_pattern=6`，
扫描窗口 20 个事件。

## 迁移范围

- 保留：上述三类模式的判定逻辑、`_event_eq` 比较语义、阈值与窗口。
- 替换：OpenHands 的 `ConversationState`/`Event` 模型，改由本宿主的三类事件
  （工具调用、业务观测、工具错误）表达，见
  `FHD/app/infrastructure/xiaox/stuck_detection.py`。
- 未迁移：monologue 检测（本宿主流没有 agent message 事件），以及
  `_action_error_pairs` 的并行调用窗口扩张、`_tool_has_summary_param` 等
  依赖 OpenHands 工具模型的辅助逻辑。

## 产品侧补充

上游只比较“调用是否完全相同”。本宿主实际出现过“参数一直在变、业务结果却没有任何新信息”
的空转，这一类没有成熟开源实现可复用，因此由宿主按“结果指纹不再出现新值”补充判定，
并在 PR 中说明原因。
