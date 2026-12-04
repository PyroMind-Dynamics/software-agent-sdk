"""Issue one scoped repair for the first incomplete development stage."""

import json
import re
from datetime import timedelta
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel

from pyromind_runtime.application.consolidation_evidence import Stage
from pyromind_runtime.domain.base import utc_now
from pyromind_runtime.domain.commands import CommandReceipt, UserMessageCommand
from pyromind_runtime.domain.content import JsonObject, TextContent
from pyromind_runtime.domain.snapshot import ConversationSnapshot, TimelineMessage


_REPAIR_COMMAND_ID = re.compile(
    r"consolidation-[0-9a-f]{64}-(?:dataset-(?:local-)?|train-|eval-)"
    r"[0-9a-f]{20}-[1-9][0-9]*"
)


class ConsolidationRepair(BaseModel):
    stage: Stage
    command_id: str
    status: Literal["working", "needs_input", "blocked"]
    message: str


def repair_recipe_path(evidence: str, stage: Stage) -> str:
    return (
        f"public_data/execution-recipes/{evidence.removeprefix('sha256:')}-{stage}.json"
    )


def conversation_has_work(snapshot: ConversationSnapshot) -> bool:
    return snapshot.status in {"running", "waiting_for_external_task"} or any(
        item.kind == "operation"
        and item.category == "subagent"
        and item.status == "running"
        for item in snapshot.timeline
    )


def consolidation_repair_active(snapshot: ConversationSnapshot) -> bool:
    run_id = snapshot.active_run_id
    if run_id is None:
        return False
    if run_id.startswith("callback:"):
        tasks = {item.task_id: item for item in snapshot.external_tasks}
        origin = run_id
        seen: set[str] = set()
        while origin.startswith("callback:") and origin not in seen:
            seen.add(origin)
            task = tasks.get(origin.split(":", 2)[1])
            if task is None or task.correlation is None:
                break
            origin = task.correlation.origin_run_id or ""
            if _REPAIR_COMMAND_ID.fullmatch(origin):
                return True
    progress = (snapshot.task_runs or {}).get(run_id)
    if progress and _REPAIR_COMMAND_ID.fullmatch(
        progress.task_id.removeprefix("requirement:")
    ):
        return True
    return any(
        isinstance(item, TimelineMessage)
        and item.run_id == run_id
        and item.role == "user"
        and item.command_id is not None
        and _REPAIR_COMMAND_ID.fullmatch(item.command_id)
        for item in snapshot.timeline
    )


def plan_repair(
    *,
    stage: Stage,
    evidence: str,
    facts: JsonObject,
    issues: list[str],
    revision: str,
    receipts: tuple[CommandReceipt, ...],
    snapshot: ConversationSnapshot,
    retry_command_id: str | None,
) -> tuple[ConsolidationRepair, UserMessageCommand | None]:
    prefix = f"consolidation-{evidence.removeprefix('sha256:')}-{stage}-"
    if stage == "dataset":
        prefix += "local-"
    previous = [
        receipt for receipt in receipts if receipt.command_id.startswith(prefix)
    ]
    previous.sort(key=lambda item: item.recorded_at)
    latest = previous[-1] if previous else None
    latest_id = latest.command_id if latest else ""
    if (
        snapshot.pending_inputs
        or snapshot.pending_permissions
        or snapshot.status
        in {
            "waiting_for_confirmation",
            "waiting_for_input",
        }
    ):
        return ConsolidationRepair(
            stage=stage,
            command_id=latest_id,
            status="needs_input",
            message=(
                "请在当前会话查看待授权的操作，处理后将继续校验。"
                if snapshot.status == "waiting_for_confirmation"
                or snapshot.pending_permissions
                else "请先在当前对话回答待确认的问题，工作台会继续校验。"
            ),
        ), None
    if conversation_has_work(snapshot) or (
        latest is not None
        and latest.status != "failed"
        and utc_now() - latest.recorded_at < timedelta(seconds=15)
    ):
        return ConsolidationRepair(
            stage=stage,
            command_id=latest_id,
            status="working",
            message=(
                "当前会话正在等待平台任务回调，随后重新校验。"
                if snapshot.status == "waiting_for_external_task"
                else "当前会话正在处理，结束后将重新校验。"
            ),
        ), None

    payload = json.dumps(facts, ensure_ascii=False, sort_keys=True)
    digest = sha256(
        json.dumps([issues, payload, revision], ensure_ascii=False).encode()
    ).hexdigest()[:20]
    same = [
        item for item in previous if item.command_id.startswith(f"{prefix}{digest}-")
    ]
    manual_retry = latest is not None and retry_command_id == latest_id
    if latest and not manual_retry and (same or len(previous) >= 2):
        return ConsolidationRepair(
            stage=stage,
            command_id=latest_id,
            status="blocked",
            message=f"{stage} 仍缺可验证的交付。核对下方原因后可重新交给 Agent。",
        ), None
    command_id = f"{prefix}{digest}-{len(same) + 1}"
    path = repair_recipe_path(evidence, stage)
    stage_instruction = (
        "在当前会话沙箱用 $PYROMIND_SDK_PYTHON 调用 "
        "pyromind_common.platform.preparation.verify_pipeline_locally，"
        "传入 PipelineOptions(mode='full', "
        "replay_of_task_id=development_task.task_id, ...)、"
        "files=LocalFiles(Path.cwd())、staging=StagingDirectory.mounted(独立运行目录)、"
        "runtime_dir=Path.cwd() / "
        "'.agents/skills/data-processing/scripts/preparation'、"
        "run_id=本次独立 UUID、train_fields=train_input_fields、"
        "train_uses_validation=(inputs.train_uses_validation "
        "and not inputs.training_validation)。"
        "通过原研发回执或 dataset_research_recipe 复用 pipeline、"
        "model_profile 和 output_schema。"
        "若有 dataset_research_scripts，按 artifact_id 调用 product_versions 的 read，"
        "优先复用本次研发已登记的脚本版本。"
        "用 prepare_script_path 接入实际执行的原始输入转换，用 sft_export_script_path "
        "接入给最后一次成功 Train 生成输入的导出脚本。"
        "train_development_input 给出该 Train 的工作流版本、读取节点和输入路径。"
        "以实际绑定的文件为参照，核对导出脚本版本和字段；未知版本保持未知。"
        "在沙箱先导出一行，对照 train_input_fields 核对字段、类型、图片与监督。"
        "验证正式绑定给 Train 的同一份完整 JSONL，包括附加列；"
        "编译器用 datasets.Dataset.from_list 复核整行。保持训练字段和图片顺序。"
        "多模态 messages 中三个角色的 content 使用统一内容块结构。"
        "若建表或图片、监督校验失败，先修正 Dataset 导出，再用同一配方验证两批。"
        "inputs.training_validation 是 Train 已绑定的固定验证集，"
        "保留在原 Train 工作流，本批全部用于训练。"
        "Dataset 无需读取、复制或重新导出该文件，fixed_validation_path 填 None。"
        "只有 Train 使用 Dataset 本批产出的验证集时才需批内切分，"
        "此时每批至少两条，训练、验证文件都须非空。"
        "Train 未绑定验证集时全批训练。"
        "正式 Eval 集保持独立。"
        "按已确认策略设置 batch_label_source（dataset 或 collection）。"
        "从同一确认来源取两批互不重复的样本，每批 1–5 条，"
        "分别准备独立的 input_path，保留样本身份和媒体。"
        "保持 Project 原始输入形式。图片目录小样也作为目录传入，"
        "由配方内的 prepare_script_path 生成 Manifest。"
        "有合法的已封存 Tracer 样本时覆盖其实际输入布局。"
        "在 /workspace/.pyromind-agent/<当前会话ID>/data_preparation/ 下"
        "每次用不同 UUID。"
        "已有当前证据且匹配配方的本地回执可复用，仅补齐缺少的小样。"
        "本地 SDK 实际运行输入准备、处理、SFT 导出和 verifier。"
        "本阶段只进行本地验证，不创建、重投或绑定任何平台任务。"
        "对照研发任务和已确认的样本身份与标签策略，缺少业务决定时使用 ask_user。"
        f"两批均成功后，将补丁保存到 {path}，"
        "JSON 只含 evidence_sha256 和 dataset_local_runs；"
        "dataset_local_runs 填 SDK 返回的两个绝对 Storage 路径（local-replay.json），"
        "evidence_sha256 填下方本轮证据摘要。由编译器读取工具生成的回执。"
        if stage == "dataset"
        else (
            "优先复用研发任务的实际工作流和版本化评分资产。"
            f"将运行配置保存到 {path}，JSON 只含 evidence_sha256 和 evaluator_runtime。"
            "workflow 直接内联带 nodes、edges 的完整平台图。"
            "用 workflow_bindings 或 workflow_templates 绑定 candidate_model 和"
            " validation_dataset。命令模板要同时指定 command_binding_path。"
            "output_uri 使用包含 {graph_run_id} 的 Storage JSON 报告文件路径，"
            "不是研发任务目录。将同一路径绑定到 workflow，"
            "artifact_selection 填 evaluation_report。"
            "校验结果、分析说明和取证记录写在配方之外。"
        )
        if stage == "eval"
        else (
            "复用该研发任务的工作流、执行器端口和已归档的版本化资产。"
            f"保存到 {path}，JSON 只含 evidence_sha256 和 train_runtime。"
        )
    )
    prompt = (
        f"请在主会话直接补齐当前 Project 的 {stage} 固化缺口，"
        "引用原研发任务和已有回执，在该阶段记录验证结果及产物。\n"
        + "\n".join(f"- {issue}" for issue in issues)
        + f"\n{stage_instruction}\n"
        "可以在沙箱验证有界的小样，不得提交平台任务、部署或修改 Project。"
        "使用本轮的输入绑定和独立输出目录，不得保存密钥；已有可验证的节点无需重写。"
        "\n以下为该 Project 已核对的输入及资产引用。\n" + payload
    )
    if any(issue.startswith("dataset_policy_conflict") for issue in issues):
        prompt = (
            "当前 Dataset 的回放与 Project 已确认的业务策略冲突。请通过 ask_user "
            "列明具体差异，让用户确认保留哪一种标签/切分策略。等待决定后再调整；"
            "在此之前不要重复提交回放或覆盖 Project。\n"
            + "\n".join(issues)
            + "\n"
            + payload
        )
    return ConsolidationRepair(
        stage=stage,
        command_id=command_id,
        status="working",
        message=f"主 Agent 正在补齐 {stage}，完成后自动校验。",
    ), UserMessageCommand(command_id=command_id, content=(TextContent(text=prompt),))
