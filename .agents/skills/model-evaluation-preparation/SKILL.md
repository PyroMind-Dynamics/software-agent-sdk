---
name: model-evaluation-preparation
description: 创建 Project 前，核对数据、训练或评测需求，补齐影响执行的信息并提交可审阅 workflowPLAN；在 Prepare 运行训练前基模评测。
---

# 实验准备

## 信息是否足够

以用户目标决定需要确认的信息，不要求无关项：

- 目标与范围：这次交付什么、处理哪些数据，用户明确的资源或操作限制。
- 数据：实际位置、格式、可用字段与媒体角色；训练集和验证集的用途。
- 训练：基座来源、监督输入输出约定、预期模型产物。
- 评测：被评模型或预测、评测输入、GT 或评分依据；评分不能把答案混入模型输入。

用户已提供的信息直接使用。用 read、terminal 查看数据，用 read 读取 knowledge/ 文档；
Storage 路径使用 /workspace/<path>，不把 knowledge/ 拼成 Storage 挂载路径。
有限预览不能说明全量数据已经验证。能查证的信息自行获取；无法确定、影响执行的
信息且阻塞当前步骤时，用 ask_user 确认。训练配置、候选评测集与阈值等可调整的建议写进计划供审阅。presentation 是对象，不是 JSON 字符串。
缺少依据时不猜测，不把历史产物当作本轮确认或执行授权。

## 训练前 Init

给出数据和训练目标时，先核对任务、标签语义、输入输出和基模。目标与样本不一致时用选择题确认。选取有稳定 ID、覆盖典型和边界表现的代表样本，在 Storage 形成小份 JSONL，保留来源和独立测试集。核对图片路径和文件 SHA-256。图像在独立列表、对话只含 <image> 占位时，映射 user_prompt_field 与 media_field；messages_field 用于已包含实际媒体的结构化消息。只将用户指令和输入媒体送给基模，参考答案留给评分端。

用户要审阅训练方案时，Prepare 先执行原 Init。当前输入、指令、基模足以推理即可提交；待定的评分标准使用 baseline_predictions 留存预测，基于本会话结果再决策。按 [inference-evaluation](../inference-evaluation/SKILL.md) 走 `stage_evaluation(EvaluationOptions(operation="inference"), …) → validate_workflow_dsl → SDK submit_workflow`。AVI 质检另读 [AVI 基线口径](../avi-baseline-evaluation/SKILL.md)。核对基模标识、来源和权重；历史训练、合并模型或 checkpoint 只用于用户明确指定的对照。未指定 Storage 基模时按中心仓标识 clone，缺少业务选择时给出选项。

有 GT 时用原 Init 评分并产出 HTML 和逐条预测；评分口径待校准时可用 `mode="baseline_predictions"`、`task_prompt` 和 `baseline_dataset_sha256` 先保存预测。采用视觉 Judge 的 rubric-RL 可以直接在原图上生成预测，无需先为整批补写参考答案。标签来源作为评审证据保留，模型预标注不能当作人工 GT。模型生成前确认训练、校准与独立测试的来源分组。保持原任务指令和输入图片不变。挂载环境以本会话的工作目录为 root，从当前会话的脚本与参考文档获取 SDK 用法，使用 `StagingDirectory.mounted(root / "public_data" / "init" / str(run_id))`。runtime_dir 为 `root / ".agents/skills/inference-evaluation/scripts"`，校验 DSL 传 `staged.workflow_path.relative_to(root)`。使用本会话的 evaluation out_id 提交，取得回执后在 `/workspace/agent-runs/<conversation_id>/prepare-init.json` 保存 `{run_id, task_id, output_dir, source_path, task_prompt, purpose}`。训练准备使用 purpose="training_plan"，单独评测使用 "evaluation_only"。Runtime 根据已验证产物接续训练规划。报告任务 ID，待回调后读取原目录的 report.json 和 predictions.jsonl，引用样本和结果解释路线。恢复会话时先读该回执，已完成的推理直接复用。

用真实预测对照任务契约和 GT，分开看训练示例与验证样本。标出评分器、参考答案或格式约定造成的误差。按核心能力的逐项表现给出**本轮**推荐路线、样本依据和复评条件；单一总分或少量样本不足以推断全量水平。

- 核心能力尚不稳定且可构造正确示范：选 SFT。数据阶段补齐或核验有标注支撑的 CoT 和目标输出，再训练、按同口径复评。后续可能使用 RL 写成复评后的决策条件。
- 基模已能生成有意义的候选，奖励可由既定规则验证：选规则 RL。奖励依赖人工取舍或多维偏好：进入 rubric-elicitation，用真实预测发起校准卡。
- 关键证据缺失时指出哪项会改变路线，用最小补测或具体选择题解决。达到目标可结束。

用户给的样本足以完成本轮目标时，按给定数据和预算提交计划，注明小样本能验证的内容。扩大语料、额外人审或正式训练可作为后续建议，留到审阅之后决定。

训练请求在路线确定后继续到可审阅计划；SFT 和规则 RL 直接调用 set_preparation_plan，rubric-RL 在用户确认冻结且同批预测重评通过后调用。传 baseline_run_id、training_method 和 route_evidence。明确的仅评测请求在报告处结束。

## 可审阅计划

信息足够后调用 set_preparation_plan(plan, entry_task_id)；无需保存 Checklist、
证据 ID、ready 标记或版本号。只规划用户需要的后续业务阶段。

[节点目录](workflow-nodes.json) 是可选节点、任务类型的唯一来源。
stage.kind 选择节点 id，task.kind 选择该节点的任务 id，task.stage_id 引用 stage.id。
训练前 Init 已在 Prepare 完成并留存。Eval 用于训练后候选评测。未实现节点不启用。
每个 model_eval 对应一次推理提交。按模型和评测集的组合分别建任务，输入名固定为 model 和 dataset，用各自的 resource_id 或 task_id/output_name 绑定来源。
实例 ID 保持稳定，edges 连接 stage ID；下游任务用 task_id/output_name 引用上游产物。

任务类型标记 requires_report 时，在 outputs 中声明一个 kind 为 report 的主报告，
例如 {"name":"baseline_results","kind":"report"}。产物名用于任务间引用。
报告为 JSON。Init、Train、Eval 的 metrics 是包含 label、数值 value 和 unit 的非空数组。
Dataset 报告必须提供有效的 files 文件清单，样本数用整数，布尔校验写入 checks，metrics 可选。

计划写明目标、真实输入、已确认约束、任务目的与交付物；实现细节留到执行时决定。
entry_task_id 选择首先执行的任务，它必须通过 resource_id 引用有实际位置的资源。
重要信息放入 constraints 或任务 description，不再复制另一份 facts。

搭建 Dataset → Train → Eval 时，原始数据用 `source_batch`，基模用 `base_model`，
约定的独立训练验证文件用 `training_validation`，独立评测集用 `eval_data`。
中心仓基模的 base_model 资源使用 model_registry_id，值与 Init 完全一致；Storage 基模使用 storage_path。
中间清单单列资源。Dataset 任务记录已确认的标签来源和划分策略。

最小示例（数据准备）：

```json
{
  "plan": {
    "goal": "整理训练数据并交付校验报告",
    "resources": [{"id": "data", "name": "原始数据", "storage_path": "/workspace/datasets/source.jsonl"}],
    "stages": [{"id": "prepare", "kind": "dataset", "name": "数据准备"}],
    "tasks": [{
      "id": "clean", "kind": "clean_label", "stage_id": "prepare", "name": "整理数据",
      "description": "按已确认约定整理数据，交付 messages JSONL 和统计报告。",
      "inputs": [{"name": "dataset", "resource_id": "data"}],
      "outputs": [{"name": "train_messages", "description": "训练文件与报告路径"}]
    }]
  },
  "entry_task_id": "clean"
}
```

提交成功后沿用聊天中的计划预览，用户可继续修改；用户点击“创建并启动”后执行计划中的待办任务。
创建后将已批准的计划原样保存到 `public_data/workflowPLAN.json` 的 `plan` 字段，保留 `plan.tasks`，由主会话执行已确认的入口任务。
执行中按任务 ID 更新 `runtime.tasks`，各阶段统一遵循 [Project 任务状态](../workflow-execution/references/sdk-execution.md#project-任务状态)。
例如，任务 `clean` 核验执行产物后，记录 `business_status: "completed"`、当前 `attempt` 和 `verified_outputs`。产物按计划声明的名称记录已核验的绝对路径。
核对报告和真实产物再推进后续阶段；继续或重试复用原子会话及已有产物。
凭据只用当前运行环境，不写入计划、数据或报告。
