# EchoMind Project 执行记录与交付

用 write/edit 工具更新当前会话工作目录下的相对路径 `public_data/workflowPLAN.json`。
将项目启动消息中的 `project_id`、`conversation_id`、`plan_sequence` 写入 `runtime`，
在 `runtime.tasks[任务 ID]` 中记录 `business_status`
（pending、in_progress、blocked、completed 或 failed）、`decision` 和 `next_action`。
`attempt` 从 1 开始。提交平台任务后填写真实的 `platform_task_id`。本地任务完成后同样写入完成状态和原始证据。有回执但归属尚待确认时保留回执。
每个 `verified_outputs` 键使用计划声明的输出名，值为已核验的绝对 `/workspace/...` Storage 路径。

Dataset 回放使用已审阅的准备、标注和导出脚本。提交多模态 SFT 前，用选定的训练 reader
和基模 chat template 渲染 train、val 各一条代表性样本，确认用户文本、图片顺序和
assistant 监督文本均进入训练输入。Hugging Face Dataset 能载入 JSONL 仅证明结构可读。
例如，Qwen3-VL 模板直接处理内容块时，文本使用 `text` 字段，图片使用该 reader 可识别的
`image` 内容块。DataFlow 原始内容块需先按训练契约转换。

Train 交付实际选定的 checkpoint 或合并模型，并把同一路径传给获批的 Eval。
训练中验证若全部输出空文本，先检查训练输入渲染和监督文本，再决定是否提交全量 Eval。
将已有评测预测作为原始证据交给报告子 Agent。

## 计划声明的报告

Main Agent 在当前任务和 attempt 的 evidence_paths 中交接原始结果、指标或清单的绝对路径，在 verified_outputs 中记录已经核实的非报告产物。执行结束后，Runtime 调用对应阶段的报告子 Agent；它读取这些证据，分析、格式化、校验并提交主报告，Runtime 保存版本回执。纯分析任务交接复用的上游证据路径。
