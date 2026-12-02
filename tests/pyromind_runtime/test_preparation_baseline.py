import hashlib
import json
from dataclasses import replace
from uuid import uuid4

import pytest

from pyromind_runtime.application.conversation_runtime import ConversationRuntime
from pyromind_runtime.application.versions import Versions
from pyromind_runtime.domain.content import JsonObject
from pyromind_runtime.domain.context import RequestContext
from pyromind_runtime.domain.events import ProductEvent
from pyromind_runtime.domain.preparation import PREPARATION_TOOLS
from pyromind_runtime.domain.reward_bundle import RewardBundle
from pyromind_runtime.domain.task_correlation import TaskCorrelation
from pyromind_runtime.domain.versions import SnapshotSource
from pyromind_runtime.infrastructure.file_artifact_snapshots import (
    FileArtifactSnapshots,
)
from pyromind_runtime.infrastructure.sqlite_version_store import SQLiteVersionStore
from pyromind_runtime.ports.harness import SessionSpec
from pyromind_runtime.ports.storage import EvaluationStorageMissingError

from .fake_adapter import FakeAdapter
from .test_preparation import (
    preparation_setup as preparation_setup,
    ready_request as ready_request,
)
from .test_workflow_execution import FakeSubmission


@pytest.mark.parametrize("method", ["sft", "rule_rl", "rubric_rl"])
async def test_project_inherits_verified_sdk_init_without_resubmitting(
    preparation_setup,
    ready_request,
    method,
    tmp_path,
):
    store, owner, policy = preparation_setup
    policy = policy.model_copy(
        update={
            "allowed_roles": (),
            "workflow_nodes": tuple(
                node.model_copy(update={"roles": ()}) for node in policy.workflow_nodes
            ),
            "baseline_required_for": ("measure",),
            "training_constraints": {
                "sft": ("Verify the supervision before training.",)
            },
        }
    )
    ctx = RequestContext(
        user_id=owner.user_id,
        profile_id=owner.profile_id,
        x_cluster="test",
        preparation_revision=0,
    )
    args = dict(
        source_path="/workspace/source",
        dataset_path="/workspace/samples.jsonl",
        dataset_sha256="a" * 64,
        model_path="/workspace/model",
        task_prompt="Locate dimensions",
        dataset_mapping={"messages_field": "messages"},
    )

    run_id, score_id = str(uuid4()), str(uuid4())

    validated: JsonObject = {
        "id": str(uuid4()),
        "name": f"agent-evaluation-{run_id[:8]}",
        "nodes": [{"id": "1", "data": {"nodeType": "VLLMInference", "config": {}}}],
        "edges": [],
    }
    accepted = {**validated, "id": str(uuid4())}

    async def read_archive(task_id, context):
        assert task_id in {"task-123", "failed-score"}
        return accepted if context.x_cluster == "test" else {}

    platform_status = "Succeeded"

    class Platform(FakeSubmission):
        async def query(self, task_id: str, context: RequestContext) -> JsonObject:
            name = run_id if task_id == "task-123" else score_id
            return {"status": platform_status, "name": f"agent-evaluation-{name[:8]}"}

    studio = Platform(training=False)
    storage = {}

    class Storage:
        def write(self, path: str, payload: bytes) -> None:
            storage[path] = payload

        def list(self, prefix: str) -> set[str]:
            return {
                p.removeprefix(prefix + "/")
                for p in storage
                if p.startswith(prefix + "/") and "/" not in p[len(prefix) + 1 :]
            }

        def read(self, path):
            if path not in storage:
                raise EvaluationStorageMissingError(path)
            return storage[path]

    root = tmp_path / "conversations"

    def restart():
        return ConversationRuntime(
            root,
            FakeAdapter(),
            preparation_store=store,
            workflow_submission=studio,
            external_task_query=studio,
            accepted_workflow_reader=read_archive,
            versions=Versions(
                SQLiteVersionStore(tmp_path / "versions.db"),
                FileArtifactSnapshots(tmp_path / "storage"),
            ),
            evaluation_storage_factory=lambda _ctx: Storage(),
        )

    runtime = restart()
    scope = owner.conversation_id
    try:
        await runtime.create_conversation(
            SessionSpec(
                conversation_id=scope,
                user_id=owner.user_id,
                profile_id=owner.profile_id,
                workspace_root=str(root / scope),
                preparation_policy=policy,
                tool_allowlist=tuple(PREPARATION_TOOLS),
            ),
            ctx,
        )

        async def call(name, args, context=ctx):
            return await runtime.preparation_call(scope, name, args, context)

        with pytest.raises(ValueError, match="completed preparation baseline"):
            await call("set_preparation_plan", ready_request.model_dump(mode="json"))

        def callback(task_id):
            correlation = runtime._store(scope).issue_task_correlation(
                TaskCorrelation(
                    conversation_id=scope, cluster="test", task_kind="evaluation"
                )
            )
            runtime.register_external_task(
                scope,
                {
                    "task_id": task_id,
                    "kind": "workflow_run",
                    "status": "succeeded",
                    "correlation": correlation.model_dump(mode="json"),
                },
            )

        receipt = dict(
            task_id="task-123", run_id=run_id, source_path=args["source_path"]
        )
        receipt["purpose"] = (
            "evaluation_only" if method == "rule_rl" else "training_plan"
        )
        receipt_path = f"/agent-runs/{scope}/prepare-init.json"
        out = f"/agent-runs/{scope}/baseline/{run_id}"
        model_reference = "vendor/base" if method == "sft" else "/model"
        evaluation = {"task_prompt": args["task_prompt"]}
        if method == "sft":
            out = f"/.pyromind-agent/{scope}/public_data/init/{run_id}"
            receipt.update(
                output_dir="/workspace" + out,
                source_path=args["dataset_path"],
                task_prompt=args["task_prompt"],
            )
            evaluation = {"mode": "agent_rubric"}
        storage[receipt_path] = json.dumps(receipt).encode()
        storage[out + "/evaluation-definition.json"] = json.dumps(
            {
                "run_id": run_id,
                "inference": {"model_path": model_reference},
                "input_path": args["dataset_path"],
                "evaluation_config": evaluation,
                "dataset_config": args["dataset_mapping"],
            }
        ).encode()
        raw = b'{"id":"A","prediction":"real output in fixture","error":null}\n'
        if method == "sft":
            raw = b'{"id":"A","prediction":{"labels":[]}}\n'
        digest = hashlib.sha256(raw).hexdigest()
        storage[out + "/predictions.jsonl"] = raw
        storage[out + "/report.json"] = json.dumps(
            {
                "status": "succeeded",
                **(
                    {"run_id": run_id, "predictions_sha256": digest}
                    if method != "sft"
                    else {"report_status": "ready"}
                ),
                "metrics": {
                    "total": 1,
                    "request_count": 0 if method == "sft" else 1,
                    "successful_predictions": 1,
                },
            }
        ).encode()
        storage[out + "/run_manifest.json"] = json.dumps(
            {
                "run_id": run_id,
                "dataset_sha256": args["dataset_sha256"],
                "model_reference": model_reference,
                "dataset_config": args["dataset_mapping"],
                "evaluation_config": evaluation,
            }
        ).encode()
        assert (await runtime.get_preparation(scope, ctx)).baseline is None
        if method == "sft":
            payload: JsonObject = {
                "operation_id": "validate",
                "name": "validate_workflow_dsl",
            }
            for kind in ("operation.started", "operation.completed"):
                if kind == "operation.completed":
                    payload["details"] = {
                        "valid": True,
                        "workflow_id": validated["id"],
                        "raw_response": {"data": {"workflow": validated}},
                    }
                runtime._store(scope).append(
                    ProductEvent(conversation_id=scope, type=kind, payload=payload)
                )
            assert (await runtime.get_preparation(scope, ctx)).baseline is None
            accepted.update(id=validated["id"], edges=[{"source": "other"}])
            assert (await runtime.get_preparation(scope, ctx)).baseline is None
            accepted.update(validated)
            platform_status = "Running"
            pending_report = storage.pop(out + "/report.json")
            assert (await runtime.get_preparation(scope, ctx)).baseline is None
            tracked = runtime._store(scope).load_snapshot().external_tasks
            assert [(job.task_id, job.status) for job in tracked] == [
                ("task-123", "running")
            ]
            # Only the verified evidence should start the planning turn.
            assert tracked[0].resume_auto_run is False
            storage[out + "/report.json"] = pending_report
            platform_status = "Succeeded"
            active = runtime._active[scope]
            active.context = replace(ctx, authorization="fixture")
            await runtime.deliver_external_task_status(
                scope, task_id="task-123", status="succeeded", trusted_platform=True
            )
            recovery = runtime._read_recoveries.get(scope)
            if recovery:
                await recovery
            assert store.get(owner).baseline.task_id == "task-123"
        else:
            callback("task-123")
        await runtime.close()
        runtime = restart()
        with pytest.raises(PermissionError):
            await runtime.get_preparation(scope, replace(ctx, profile_id="different"))
        other = await runtime.get_preparation(scope, replace(ctx, x_cluster="other"))
        assert (other.baseline is not None) == (method == "sft")
        view = await runtime.get_preparation(scope, ctx)
        assert view.baseline is not None
        assert (
            view.baseline.task_id == "task-123"
            and view.baseline.predictions_sha256 == digest
        )
        assert view.baseline.purpose == receipt["purpose"]

        async def verify_continuation(expected: list[str]) -> None:
            # A cold attach plus repeated preparation reads must resume the same
            # verified job at most once, without an additional user command.
            local = await runtime._ensure_active(scope, ctx)
            active = runtime._active[scope]
            for _ in range(2):
                await runtime.get_preparation(scope, ctx)
                await runtime._resume_notifications(active, local)
            assert isinstance(active.adapter, FakeAdapter)
            notifications = [
                n
                for _, n, _ in active.adapter.external_task_notifications
                if n.kind == "preparation_evidence"
            ]
            assert [n.task_id for n in notifications] == [
                f"preparation-evidence:{job}" for job in expected
            ]
            for notification in notifications:
                assert digest in notification.hidden_text
            assert not active.adapter.sent

        await verify_continuation([] if method == "rule_rl" else [run_id])
        result = {"revision": view.revision}
        plan = ready_request.model_dump(mode="json")
        plan.update(
            training_method=method,
            baseline_run_id=run_id,
            route_evidence="A lacked the target geometry",
        )
        if method == "sft":
            inputs = plan["plan"]["tasks"][0]["inputs"]
            model = {
                "id": "base_model",
                "name": "Base",
                "model_registry_id": "other/base",
            }
            plan["plan"]["resources"].append(model)
            inputs.append({"name": "model", "resource_id": "base_model"})
            del model["model_registry_id"]
            with pytest.raises(ValueError, match="requires concrete inputs"):
                await call(
                    "set_preparation_plan",
                    plan,
                    replace(ctx, preparation_revision=view.revision),
                )
            model["model_registry_id"] = "other/base"
            plan["plan"]["resources"][0].update(
                id="eval_data", storage_path=args["dataset_path"]
            )
            inputs[0]["resource_id"] = "eval_data"
            plan["plan"]["resources"].append(
                {
                    "id": "source_batch",
                    "name": "Training images",
                    "storage_path": "/workspace/training/images",
                }
            )
            inputs.append({"name": "training_source", "resource_id": "source_batch"})
        if method == "rubric_rl":
            current = store.get(owner)
            assert runtime.versions is not None
            assert ctx.x_cluster is not None
            frozen = runtime.versions.snapshots.save(
                SnapshotSource(text="frozen", filename="reward.py"),
                "/rewards/frozen",
                ctx,
            )
            manifest = json.dumps(
                {
                    "calibration": [
                        {"case_id": "A", "predictions_sha256": digest, "score": 0.75}
                    ]
                }
            ).encode()
            storage[frozen.storage_ref + "/manifest.json"] = manifest
            reward = RewardBundle(
                approval_id="approved",
                manifest_digest=hashlib.sha256(manifest).hexdigest(),
                snapshot=frozen,
                cluster=ctx.x_cluster,
            )
            current = store.save(
                owner,
                current.model_copy(update={"approved_reward": reward}),
                current.revision,
            )
            plan["reward_approval_id"] = reward.approval_id
            with pytest.raises(ValueError, match="Score the saved predictions"):
                await call(
                    "set_preparation_plan",
                    plan,
                    replace(ctx, preparation_revision=current.revision),
                )
            # A short-lived score can fail before the first monitor observation.
            validated.update(name=f"agent-evaluation-{score_id[:8]}")
            accepted.update(validated)
            for kind in ("operation.started", "operation.completed"):
                runtime._store(scope).append(
                    ProductEvent(
                        conversation_id=scope,
                        type=kind,
                        payload={
                            "operation_id": "validate-score",
                            "name": "validate_workflow_dsl",
                            "details": {
                                "valid": True,
                                "workflow_id": validated["id"],
                                "raw_response": {"data": {"workflow": validated}},
                            },
                        },
                    )
                )
            receipt["score"] = {"task_id": "failed-score", "run_id": score_id}
            storage[receipt_path] = json.dumps(receipt).encode()
            platform_status = "Failed"
            failed = await runtime.get_preparation(scope, ctx)
            assert failed.baseline and failed.baseline.scoring
            assert failed.baseline.scoring.status == "failed"
            assert failed.baseline.scoring.task_id == "failed-score"
            assert any(
                t.task_id == "failed-score" and t.status == "failed"
                for t in runtime._store(scope).load_snapshot().external_tasks
            )
            platform_status = "Succeeded"
            receipt["score"] = {"task_id": "task-124", "run_id": score_id}
            storage[receipt_path] = json.dumps(receipt).encode()
            callback("task-124")
            folder = out + "/scores/" + score_id
            storage[folder + "/batch_result.json"] = json.dumps(
                {
                    "run_id": score_id,
                    "reward_manifest_sha256": reward.manifest_digest,
                    "steps": [
                        {
                            "step": 0,
                            "role": "baseline",
                            "metrics": {
                                "completed_scores": 1,
                                "request_count": 0,
                                "source_sha256": digest,
                            },
                        }
                    ],
                }
            ).encode()
            storage[folder + "/steps/0/predictions.jsonl"] = json.dumps(
                {
                    "id": "A",
                    "prediction": "real output in fixture",
                    "overall_score": 0.75,
                }
            ).encode()
            prediction_file = folder + "/steps/0/predictions.jsonl"
            approved = storage[prediction_file]
            storage[prediction_file] = approved.replace(b"0.75", b"0.5")
            rescored = await runtime.get_preparation(scope, ctx)
            assert rescored.baseline and rescored.baseline.scoring
            assert rescored.baseline.scoring.status == "completed"
            (diff,) = rescored.baseline.scoring.differences
            assert (diff.case_id, diff.reviewed, diff.observed) == ("A", 0.75, 0.5)
            storage[prediction_file] = approved
            await runtime.close()
            runtime = restart()
            view = await runtime.get_preparation(scope, ctx)
            assert view.baseline is not None and view.baseline.scoring is not None
            assert view.baseline.scoring.status == "completed"
            saved = store.get(owner)
            assert saved.planning_evidence() == view.baseline.scoring
            assert (
                saved.model_copy(
                    update={
                        "baseline": view.baseline.model_copy(
                            update={"purpose": "evaluation_only"}
                        )
                    }
                ).planning_evidence()
                is None
            )
            assert (
                saved.model_copy(
                    update={
                        "approved_reward": reward.model_copy(
                            update={"manifest_digest": "0" * 64}
                        )
                    }
                ).planning_evidence()
                is None
            )
            await verify_continuation([score_id])
            result = {"revision": view.revision}
        result = await call(
            "set_preparation_plan",
            plan,
            replace(ctx, preparation_revision=result["revision"]),
        )
        saved = store.get(owner)
        assert saved.plan.constraints == ready_request.plan.constraints
        assert saved.entry_task.task.constraints == saved.plan.constraints
        project = store.activate(
            owner, result["revision"], "create", cluster=ctx.x_cluster
        )
        assert (
            project.baseline.task_id == "task-123"
            and project.baseline.predictions_sha256 == digest
        )
        assert store.project(owner) == project
        assert studio.submissions == []
    finally:
        await runtime.close()
