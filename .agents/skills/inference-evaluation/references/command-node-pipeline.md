# 模型推理评测提交

用 `pyromind_common.platform.evaluation_core.EvaluationOptions.model_validate(...)` 校验业务参数，
再传给 `pyromind_common.platform.evaluation.stage_evaluation(...)`。
以下为 EvaluationOptions 的业务参数示例，不是 `studio.create()` 的直接参数：

```json
{
  "operation": "inference",
  "input_path": "/datasets/demo/eval.jsonl",
  "model_path": "/models/immutable-checkpoint",
  "served_model_name": "default",
  "dataset_config_path": "public_data/inference_dataset_config.json",
  "evaluation_config_path": "public_data/inference_evaluation_config.json",
  "gpu_product": "NVIDIA-L40S",
  "gpu_count": 1,
  "port": 3000,
  "cpu": 4,
  "memory": 32
}
```

上例省略 model_source，默认 Storage 模型。评测配置 JSON 仍含 mode、rubrics 等评价规则：
添加 `"model_source":{"type":"clone"}` 时，model_path 填中心仓模型标识；
添加 `"model_source":{"type":"download","download_source":"huggingface"}` 时填外部仓模型名称。
下载源还支持 modelscope，省略时默认 huggingface。model_source 只写入评测配置 JSON。
Train 产出 LoRA 时，model_path 填上游登记的适配器路径，例如 `/workspace/train/run/final_model`，
并按 [模型来源契约](input-contract.md) 配置 `type="checkpoint"`、`kind="lora"` 和实际基模。

max_model_len 可按模型约束指定。平台实时校验资源；不支持时修正明确的配置，不切换节点类型。
served_model_name 来自服务契约，默认 default，不从 checkpoint 路径猜测。

准备函数接收 `files=LocalFiles(root)`、`staging=StagingDirectory(local, storage)`、
本次 UUID `run_id` 和本 Skill 的 `scripts` 目录 `runtime_dir`，可选 `frozen_reward`、`selection`。
`stage_evaluation` 不发 HTTP、不提交平台任务；返回的 `StagedEvaluation` 包含
`name`、`dsl`、`workflow_path`、`frozen_files` 和 `requires_inference`。

Prepare 的 prediction-only Init 复用同一入口。以下代码在本会话 terminal 的起始目录运行，`options_dict` 使用上表字段，配置文件路径相对此目录。记录 run_id 与 `staging.storage`，供提交回执和回调核验使用。

```python
from pathlib import Path
from uuid import uuid4
from pyromind_common.platform.evaluation import stage_evaluation
from pyromind_common.platform.evaluation_core import EvaluationOptions
from pyromind_common.platform.preparation import LocalFiles, StagingDirectory

root = Path.cwd()
run_id = uuid4()
staging = StagingDirectory.mounted(root / "public_data" / "init" / str(run_id))
staged = stage_evaluation(
    EvaluationOptions.model_validate(options_dict),
    files=LocalFiles(root), staging=staging, run_id=run_id,
    runtime_dir=root / ".agents/skills/inference-evaluation/scripts",
)
print(staged.name, staged.workflow_path.relative_to(root), run_id, staging.storage)
```

将 `staging.local` 放在当前工作区内，用工作区相对路径调用
`validate_workflow_dsl(dsl_path=staged.workflow_path.relative_to(root), name=staged.name)`。
从返回的 `validated_workflow_path` 读取实际图，交给
`pyromind_common.platform.workflows.submit_workflow`。
校验未提供实际图时停止；保存返回的 `task_id`、`run_id` 和 `output_dir`。
storage 和 checkpoint 的 full 模型使用 Inference → CPU；
clone 使用 CloneAndCacheModel → Inference → CPU；
download 使用 DownloadAndCacheModel → Inference → CPU；
checkpoint 的 lora 适配器使用 ModelMergeLoraNode → Inference → CPU。
准备节点的 model_path 或 merged_model_path 输出连接 Inference.model_path。
LoRA 评测的合并模型写入本轮评测目录，评分回执记录原适配器路径。
服务端连接 Inference.endpoint 与 CustomCommandCPUNode.param，CPU 通过
直接的小写 `$param` 请求内部服务。CPU 不启动或安装 vLLM，不需要外部部署 API Key。
需要同步画布时使用同一份冻结 DSL，提交的是校验 Tool 保存到返回路径的实际图。

输出包括 progress.json、processed.jsonl、report.json、predictions.jsonl、metrics.json 和
独立 evaluation_report.html。request_count 是累计请求尝试数，current_request_count 是本次尝试数，
reused_predictions 是复用的 prediction 数。业务不通过与请求/评分异常分别统计。

同配置恢复：`operation="resume"`、`resume_run_id="原 run_id"`、`input_path="原路径"`。
恢复不传模型、配置或任务参数；省略 cpu、memory 继承原资源配置。
新运行有独立 output_dir；来源、模型或评测配置变化不能混用已有结果。

## 验证集选模后的独立测试

使用 `operation="inference"`、原选模批次 `selection_run_id` 和选定模型的实际路径。
从已有版本、训练产物和选模报告取得已授权证据，构造
`pyromind_common.platform.evaluation_core.ValidationSelection`，传给
`stage_evaluation(..., selection=selection)`：

| 字段 | 冻结证据 |
|---|---|
| `selection_run_id` | 验证集选模批次 ID，与 EvaluationOptions 中相同 |
| `train`、`validation`、`test` | `FrozenDataset(path=..., sha256=...)`；真实 Storage 路径及原始字节 SHA256 |
| `model` | `ValidationCheckpoint(path=..., kind="full" 或 "lora", base_model=...)`；路径与选模记录一致，LoRA 必须有被冻结的 Storage 基模路径 |
| `frozen_reward` | 采用冻结 Reward 时填验证集使用的同一快照，并与准备函数的 `frozen_reward` 参数一致 |
| `scoring_script`、`scoring_spec` | 不使用冻结 Reward 时提供原验证批次的评分代码正文和规格对象，不是新脚本路径 |

准备函数核对 test 与 train/validation 的路径和摘要不同，核对选中的模型、基模、Reward
及完整测试范围；最终 test 不设置 `generation.limit`。这些检查不替代执行授权，
不能从自报 task_id 推导证据归属，也不能证明不存在近重复或业务泄漏。
选择证据冻结到 staging 的 validation-selection.json；恢复从该文件读取，不重新选模。
平台成功不等于业务验收通过。
