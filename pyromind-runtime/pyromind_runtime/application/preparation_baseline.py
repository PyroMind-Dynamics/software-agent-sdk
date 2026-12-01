"""Verify the products of a completed generation before using them for planning."""

import hashlib
import json
import math
from pathlib import PurePosixPath
from typing import Any, cast
from uuid import UUID

from pyromind_common.platform.credentials import matches_bound_profile_command
from pyromind_runtime.application.sdk_execution_metadata import portable_sdk_workflow
from pyromind_runtime.domain.content import JsonObject
from pyromind_runtime.domain.preparation import (
    BaselineInputs,
    BaselineScore,
    CalibrationDifference,
    PreparationBaseline,
    PreparationState,
)
from pyromind_runtime.domain.reward_bundle import RewardBundle
from pyromind_runtime.domain.snapshot import ConversationSnapshot, TimelineOperation
from pyromind_runtime.domain.storage_paths import to_storage_api_path
from pyromind_runtime.ports.storage import (
    EvaluationStorage,
    EvaluationStorageMissingError,
)


def verify_baseline(
    baseline: PreparationBaseline, storage: EvaluationStorage
) -> PreparationBaseline:
    root = baseline.output_dir
    report = json.loads(storage.read(f"{root}/report.json"))
    manifest = json.loads(storage.read(f"{root}/run_manifest.json"))
    if (
        report.get("status") != "succeeded"
        or report.get("run_id", baseline.run_id) != baseline.run_id
        or manifest.get("run_id") != baseline.run_id
        or manifest.get("model_reference")
        != (
            to_storage_api_path(baseline.request.model_path)
            if baseline.request.model_path.startswith("/")
            else baseline.request.model_path
        )
        or manifest.get("dataset_sha256") != baseline.request.dataset_sha256
        or manifest.get("evaluation_config", {}).get(
            "task_prompt", baseline.request.task_prompt
        )
        != baseline.request.task_prompt
    ):
        raise ValueError("Baseline report does not match the submitted run and inputs")
    raw = storage.read(f"{root}/predictions.jsonl")
    digest = hashlib.sha256(raw).hexdigest()
    if report.get("predictions_sha256", digest) != digest:
        raise ValueError("Baseline predictions fingerprint does not match the report")
    rows = [json.loads(line) for line in raw.splitlines() if line.strip()]
    ids = [row["id"] for row in rows]
    usable = sum(
        bool(
            isinstance(row.get("prediction"), str)
            and row["prediction"].strip()
            and not row.get("error")
        )
        for row in rows
    )
    metrics = report.get("metrics", {})
    if (
        not usable
        or len(ids) != len(set(ids))
        or len(rows) != metrics.get("total")
        or usable != metrics.get("successful_predictions")
        or metrics.get("request_count", 0) < usable
    ):
        raise ValueError(
            "Baseline report lacks consistent per-sample generation evidence"
        )
    return baseline.model_copy(
        update={
            "status": "completed",
            "predictions_sha256": digest,
            "sample_ids": tuple(ids),
            "failed_samples": len(rows) - usable,
        }
    )


def verify_baseline_score(
    baseline: PreparationBaseline, score: BaselineScore, storage: EvaluationStorage
) -> BaselineScore:
    batch = json.loads(storage.read(f"{score.output_dir}/batch_result.json"))
    steps = batch.get("steps", [])
    if (
        batch.get("run_id") != score.run_id
        or batch.get("reward_manifest_sha256") != score.reward_manifest_sha256
        or len(steps) != 1
        or steps[0].get("role") != "baseline"
    ):
        raise ValueError(
            "Saved scoring batch differs from the approved Reward or baseline"
        )
    metrics = steps[0].get("metrics", {})
    if (
        metrics.get("source_sha256") != baseline.predictions_sha256
        or metrics.get("request_count") != 0
        or metrics.get("completed_scores")
        != len(baseline.sample_ids) - baseline.failed_samples
    ):
        raise ValueError("Scoring batch did not reuse the verified predictions")
    source = storage.read(f"{baseline.output_dir}/predictions.jsonl")
    if hashlib.sha256(source).hexdigest() != baseline.predictions_sha256:
        raise ValueError("Baseline predictions changed after verification")
    predictions = {
        row["id"]: row["prediction"]
        for row in map(json.loads, source.splitlines())
        if not row.get("error")
    }
    scored = [
        json.loads(line)
        for line in storage.read(
            f"{score.output_dir}/steps/0/predictions.jsonl"
        ).splitlines()
    ]
    if (
        len(scored) != len(predictions)
        or {row.get("id"): row.get("prediction") for row in scored} != predictions
    ):
        raise ValueError(
            "Rescored sample IDs or prediction contents differ from the baseline"
        )
    if any(
        row.get("error")
        or type(row.get("overall_score")) not in (int, float)
        or not math.isfinite(row["overall_score"])
        or not 0 <= row["overall_score"] <= 1
        for row in scored
    ):
        raise ValueError("Rescored rows lack valid reward values")
    manifest = storage.read(f"{score.reward_directory.rstrip('/')}/manifest.json")
    if hashlib.sha256(manifest).hexdigest() != score.reward_manifest_sha256:
        raise ValueError("Approved Reward manifest changed")
    scores = {row["id"]: row["overall_score"] for row in scored}
    differences = []
    for reviewed in json.loads(manifest)["calibration"]:
        case_id = reviewed["case_id"]
        if (
            reviewed.get("predictions_sha256") != baseline.predictions_sha256
            or case_id not in scores
        ):
            raise ValueError("Reviewed case belongs to a different baseline")
        if not math.isclose(scores[case_id], reviewed["score"], abs_tol=1e-8):
            differences.append(
                CalibrationDifference(
                    case_id=case_id,
                    reviewed=reviewed["score"],
                    observed=scores[case_id],
                )
            )
    return score.model_copy(
        update={"status": "completed", "differences": tuple(differences)}
    )


def _run_directory(receipt: dict, default: str, conversation_id: str) -> str:
    value = receipt.get("output_dir") or default
    if not isinstance(value, str):
        raise ValueError("Evaluation output directory must be a path")
    path = PurePosixPath(to_storage_api_path(value))
    if not any(
        path.is_relative_to(root)
        for root in (
            f"/agent-runs/{conversation_id}",
            f"/.pyromind-agent/{conversation_id}/public_data",
        )
    ):
        raise ValueError(
            "Evaluation output directory belongs outside this conversation"
        )
    return str(path)


def receipt_score(
    score_receipt: dict,
    baseline: PreparationBaseline,
    reward: RewardBundle,
    conversation_id: str,
) -> BaselineScore:
    score_id = str(UUID(score_receipt["run_id"]))
    score_task = str(score_receipt["task_id"])
    output = baseline.output_dir
    return BaselineScore(
        run_id=score_id,
        task_id=score_task,
        output_dir=_run_directory(
            score_receipt, f"{output}/scores/{score_id}", conversation_id
        ),
        reward_directory=reward.snapshot.storage_ref,
        reward_manifest_sha256=reward.manifest_digest,
    )


def validated_init_graphs(snapshot: ConversationSnapshot) -> dict[str, JsonObject]:
    """Index server-issued graph IDs from this conversation's completed validations."""
    graphs = {}
    for entry in snapshot.timeline:
        if not isinstance(entry, TimelineOperation) or (
            entry.name != "validate_workflow_dsl" or entry.status != "completed"
        ):
            continue
        details = entry.details
        if not isinstance(details, dict) or details.get("valid") is not True:
            continue
        raw = details.get("raw_response")
        data = raw.get("data") if isinstance(raw, dict) else None
        graph = data.get("workflow") if isinstance(data, dict) else None
        key = details.get("workflow_id")
        if isinstance(key, str) and isinstance(graph, dict) and graph.get("id") == key:
            graphs[key] = graph
    return graphs


def matches_validated_init(
    accepted: JsonObject, validated: dict[str, JsonObject], name: str
) -> bool:
    key = accepted.get("id")
    original = validated.get(key) if isinstance(key, str) else None
    if not original or accepted.get("name") != name or original.get("name") != name:
        return False
    before, after = portable_sdk_workflow(original), portable_sdk_workflow(accepted)
    for expected, actual in zip(
        cast(list[dict[str, Any]], before["nodes"]),
        cast(list[dict[str, Any]], after["nodes"]),
    ):
        config = expected["data"].get("config", {})
        other = actual["data"].get("config", {})
        declared, bound = config.get("command"), other.get("command")
        if (
            isinstance(declared, str)
            and isinstance(bound, str)
            and matches_bound_profile_command(declared, bound)
        ):
            other["command"] = declared
    return all(before.get(field) == after.get(field) for field in ("nodes", "edges"))


def read_init_receipt(conversation_id: str, storage: EvaluationStorage) -> dict | None:
    try:
        value = json.loads(
            storage.read(f"/agent-runs/{conversation_id}/prepare-init.json")
        )
    except EvaluationStorageMissingError:
        return None
    if not isinstance(value, dict):
        raise ValueError("Invalid preparation receipt")
    return value


def import_init_receipt(
    conversation_id: str,
    state: PreparationState,
    cluster: str,
    storage: EvaluationStorage,
    receipt: dict,
) -> PreparationState:
    """Adopt artifacts from ordinary inference-evaluation runs with owned receipts."""
    root = f"/agent-runs/{conversation_id}"
    run_id = str(UUID(receipt["run_id"]))
    task_id = str(receipt["task_id"])
    output = _run_directory(receipt, f"{root}/baseline/{run_id}", conversation_id)
    baseline = state.baseline
    if not baseline or baseline.run_id != run_id or baseline.status != "completed":
        definition = json.loads(storage.read(output + "/evaluation-definition.json"))
        manifest = json.loads(storage.read(output + "/run_manifest.json"))
        config = definition["evaluation_config"]
        if (
            definition.get("run_id") != run_id
            or config != manifest["evaluation_config"]
            or definition["dataset_config"] != manifest["dataset_config"]
        ):
            raise ValueError(
                "Init manifest differs from the frozen evaluation definition"
            )
        inputs = BaselineInputs(
            source_path=receipt["source_path"],
            dataset_path=definition["input_path"],
            dataset_sha256=manifest["dataset_sha256"],
            model_path=definition["inference"]["model_path"],
            task_prompt=config.get("task_prompt") or receipt["task_prompt"],
            dataset_mapping=definition["dataset_config"],
            gpu_product=definition["inference"].get("gpu_product"),
        )
        baseline = verify_baseline(
            PreparationBaseline(
                run_id=run_id,
                task_id=task_id,
                cluster=cluster,
                output_dir=output,
                purpose=receipt.get("purpose"),
                request=inputs,
            ),
            storage,
        )
        state = state.model_copy(
            update={
                "baseline": baseline,
                "plan": None,
                "entry_task": None,
                "phase": "collecting",
                "review_pending": True,
                "training_method": None,
                "route_evidence": None,
                "approved_reward": None,
                "reward_review": None,
                "reward_approval_id": None,
            }
        )
    elif baseline.task_id != task_id or baseline.cluster != cluster:
        raise ValueError("Init receipt does not match its verified task and cluster")
    score_receipt = receipt.get("score")
    if score_receipt and state.approved_reward:
        reward = state.approved_reward
        score_task = str(score_receipt["task_id"])
        if score_task == task_id or reward.cluster != cluster:
            raise ValueError("Rescoring awaits its own successful Studio callback")
        score = receipt_score(score_receipt, baseline, reward, conversation_id)
        if baseline.scoring == score.model_copy(update={"status": "completed"}):
            return state
        score = verify_baseline_score(baseline, score, storage)
        state = state.model_copy(
            update={"baseline": baseline.model_copy(update={"scoring": score})}
        )
    return state
