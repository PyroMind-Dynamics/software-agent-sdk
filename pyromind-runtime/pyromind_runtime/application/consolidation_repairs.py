"""Issue one scoped repair for the first incomplete development stage."""

import json
import re
from datetime import timedelta
from hashlib import sha256
from typing import Literal

from pydantic import BaseModel

from pyromind_runtime.application.consolidation_evidence import Stage
from pyromind_runtime.application.versions import Versions
from pyromind_runtime.domain.base import utc_now
from pyromind_runtime.domain.commands import CommandReceipt, UserMessageCommand
from pyromind_runtime.domain.content import JsonObject, TextContent
from pyromind_runtime.domain.context import RequestContext
from pyromind_runtime.domain.persisted_payload import validate_persisted_payload
from pyromind_runtime.domain.snapshot import ConversationSnapshot, TimelineMessage
from pyromind_runtime.domain.storage_paths import from_storage_api_path
from pyromind_runtime.domain.versions import SaveVersion, SnapshotSource, canonical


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


def freeze_repair_reference(
    versions: Versions,
    conversation_id: str,
    stage: Stage | Literal["graph"],
    reference: JsonObject,
    ctx: RequestContext,
) -> JsonObject:
    project = versions.project(conversation_id, ctx, create=False)
    if project is None:
        raise ValueError("Repair references require an existing version project.")
    if project.owner_user_id != ctx.user_id:
        raise PermissionError("Repair references belong to another user.")
    validate_persisted_payload(reference)
    text = canonical(reference)
    digest = sha256(text.encode()).hexdigest()
    key = f"consolidation-reference:{stage}"
    version = versions.save(
        project,
        f"{key}:{digest}",
        SaveVersion(
            kind="config",
            logical_key=key,
            source=SnapshotSource(text=text, filename="reference.json"),
        ),
        ctx,
    )
    if version.state != "ready" or not version.manifest.storage_ref:
        raise ValueError("Repair reference snapshot was not completed.")
    return {
        "path": from_storage_api_path(version.manifest.storage_ref),
        "artifact_id": version.id,
        "sha256": digest,
    }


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
        "复用 Dataset 成功的一步式配方和研发登记的输入准备、处理、导出脚本，"
        "保持 source_batch 到训练数据的完整链路。只补齐版本路径、摘要、"
        "source_batch 与每轮 output_uri 的替换位置。"
        "Train 的固定验证集保留在 Train；本批全部训练时不增加批内切分。"
        "此阶段仅静态核验，不运行数据处理、模型或两批小样。"
        "真实输入输出在采用后的 Debug 验证。"
        f"保存到 {path}，JSON 只含 evidence_sha256 和 dataset_runtime。"
        if stage == "dataset"
        else (
            "复用引用文件中的完整归档成功图，保留所有节点、连线、固定参数及版本化资产。"
            "按 workflow-execution/references/replay-bindings.md 用"
            " pyromind_common.platform.workflow_replay.prepare_replay_binding"
            "声明 workflow_bindings/workflow_templates、original_inputs、"
            "output_uri、artifact_selection 和 assets。原值代回必须还原原图。"
            "用 replay_runtime_config 生成含 replay_binding 的运行配置。"
            "已有 runtime_candidate 时直接复用。只填写绑定，不能重新生成流程。"
            "固定训练验证集和 Eval 数据集沿用研发值，不改造成 Dataset 输出。"
            f"保存到 {path}，JSON 只含 evidence_sha256 和 "
            + ("evaluator_runtime。" if stage == "eval" else "train_runtime。")
        )
    )
    prompt = (
        f"请在主会话直接补齐当前 Project 的 {stage} 固化缺口，"
        "引用原研发任务和已有回执，在该阶段记录验证结果及产物。\n"
        + "\n".join(f"- {issue}" for issue in issues)
        + f"\n{stage_instruction}\n"
        "仅静态核验工作流、绑定和资产摘要，不得运行模型、提交平台任务、"
        "部署或修改 Project。"
        "使用本轮的输入绑定和独立输出目录，不得保存密钥；已有可验证的节点无需重写。"
        "完整参考由 workflow_reference 指向不可变 JSON 文件。"
        "在短脚本中用 json.loads(Path(workflow_reference['path']).read_text()) "
        "读取并直接生成绑定文件；不要把源图打印、转抄到终端参数或回复。"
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
