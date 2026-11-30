"""Project-scoped evidence for development workflows and their deliveries."""

import hashlib
import re
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import Protocol

from pydantic import JsonValue

from pyromind_runtime.application.plan_artifact_delivery import (
    REBUILT_REPORT,
    delivery_key,
    delivery_version_key,
)
from pyromind_runtime.application.versions import Versions
from pyromind_runtime.domain.content import JsonObject
from pyromind_runtime.domain.context import RequestContext
from pyromind_runtime.domain.experiment_execution import ExperimentExecutionView
from pyromind_runtime.domain.lineage_evidence import validate_archive_document
from pyromind_runtime.domain.snapshot import ConversationSnapshot
from pyromind_runtime.domain.storage_paths import (
    AGENT_STORAGE_ROOT,
    to_storage_api_path,
)
from pyromind_runtime.domain.versions import ArtifactVersion
from pyromind_runtime.domain.workflow_execution import WorkflowExecutionRequest


class EvidenceWriter(Protocol):
    def record(self, relative_path: str, document: JsonObject) -> object: ...

    def capture_file(
        self,
        relative_path: str,
        storage_uri: str,
        *,
        expected_sha256: str | None = None,
    ) -> object: ...


def archive_segment(identity: str) -> str:
    if re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]{0,119}", identity):
        return identity
    return hashlib.sha256(identity.encode()).hexdigest()


def _dev_root(stage: str, plan_sequence: int | None, run_id: str) -> str:
    return (
        f"dev/{archive_segment(stage)}/{plan_sequence or 0}-{archive_segment(run_id)}"
    )


def _withheld(reason: str) -> JsonObject:
    return {"available": False, "reason": reason}


def capture_reference(
    writer: EvidenceWriter, path: str, uri: str, checksum: str | None = None
) -> JsonObject:
    try:
        validate_archive_document(uri)
    except ValueError:
        return _withheld("unsafe_asset_uri")
    item: JsonObject = {"source_uri": uri, "expected_sha256": checksum}
    try:
        writer.capture_file(path, uri, expected_sha256=checksum)
    except (ValueError, OSError):
        item.update(preservation="reference_only", reason="capture_unavailable")
    else:
        item["capture_target"] = path
    return item


def _output_asset(
    writer: EvidenceWriter,
    root: str,
    conversation_id: str,
    version: ArtifactVersion,
) -> JsonObject:
    uri = version.manifest.storage_ref or version.manifest.source.storage_ref
    if not uri:
        return _withheld("storage_reference_missing")
    try:
        validate_archive_document(uri)
        path = PurePosixPath(to_storage_api_path(uri))
    except ValueError:
        return _withheld("unsafe_asset_uri")
    private = PurePosixPath(AGENT_STORAGE_ROOT)
    managed = private / conversation_id.replace("-", "")
    if path.is_relative_to(private) and not path.is_relative_to(managed):
        return _withheld("outside_conversation")
    reference: JsonObject = {"source_uri": uri, "preservation": "reference_only"}
    if version.kind == "model":
        return {**reference, "reason": "model_weights_not_archived"}
    if not path.is_relative_to(managed):
        return {**reference, "reason": "outside_conversation_capture_scope"}
    if path.suffix.lower() not in {
        ".json",
        ".jsonl",
        ".csv",
        ".txt",
        ".html",
        ".htm",
        ".md",
        ".py",
        ".sh",
        ".yaml",
        ".yml",
        ".toml",
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
    }:
        return {**reference, "reason": "directory_or_unsupported_file"}
    directory = f"{root}/files/outputs/{archive_segment(version.id)}"
    target = f"{directory}/{archive_segment(path.name)}"
    result = capture_reference(writer, target, uri)
    if "capture_target" in result:
        result.update(preservation="capture_requested", capture_scope="file_only")
    return result


class DevelopmentArchive:
    def __init__(
        self,
        open_writer: Callable[[str, str, str, str | None], EvidenceWriter | None],
        versions: Versions,
    ) -> None:
        self.open_writer = open_writer
        self.versions = versions

    def workflow(
        self,
        owner_id: str,
        snapshot: ConversationSnapshot,
        receipt: WorkflowExecutionRequest,
    ) -> None:
        corr = receipt.correlation
        if receipt.conversation_id != snapshot.conversation_id:
            return
        if corr and corr.conversation_id != receipt.conversation_id:
            return
        ref = corr.execution if corr else None
        parent_task = (
            receipt.dataset_recipe.replay_of_task_id if receipt.dataset_recipe else None
        )
        linked_tasks = {t for t in (receipt.task_id, parent_task) if t}
        matches = [
            r
            for r in snapshot.experiment_executions or ()
            if (
                ref
                and r.project_id == ref.project_id
                and r.task_id == ref.task_id
                and r.plan_sequence == ref.plan_sequence
                and (r.plan_attempt or 1) == ref.attempt
            )
            or (
                not ref
                and any(
                    t in linked_tasks
                    for t in (r.platform_task_id, *r.platform_task_ids)
                )
            )
        ]
        if len(matches) != 1:
            return
        run = matches[0]
        if not run.stage_id:
            return
        writer = self.open_writer(
            run.project_id,
            receipt.conversation_id,
            owner_id,
            corr.cluster if corr else None,
        )
        if writer is None:
            return
        root = _dev_root(run.stage_id, run.plan_sequence, run.run_id)
        prefix = (
            f"{root}/tasks/{archive_segment(receipt.request_id)}/r{receipt.revision}"
        )
        data: JsonObject = {
            "schema_version": 1,
            "request_id": receipt.request_id,
            "project_id": run.project_id,
            "conversation_id": receipt.conversation_id,
            "execution_id": run.run_id,
            "platform_task_id": receipt.task_id,
            "status": receipt.status,
            "definition_fingerprint": receipt.fingerprint,
            "evidence_source": "platform_accepted_graph"
            if receipt.summary.get("metadata_source") == "studio_task"
            else "client_workflow_receipt",
        }
        try:
            validate_archive_document(receipt.workflow)
        except ValueError:
            data["workflow"] = _withheld("unsafe_workflow")
        else:
            writer.record(f"{prefix}/workflow.json", receipt.workflow)
            data["workflow"] = {"file": "workflow.json"}
        recipe = receipt.dataset_recipe
        if recipe is not None:
            assets = []
            for asset in recipe.assets:
                name = archive_segment(PurePosixPath(asset.path).name)
                target = f"files/{asset.sha256}/{name}"
                assets.append(
                    {
                        "role": asset.role,
                        **capture_reference(
                            writer, f"{root}/{target}", asset.path, asset.sha256
                        ),
                    }
                )
            data["recipe_assets"] = assets
            data["replay_of_task_id"] = recipe.replay_of_task_id
            try:
                validate_archive_document(recipe.command_template)
            except ValueError:
                data["command_template"] = _withheld("unsafe_command")
            else:
                data["command_template"] = recipe.command_template
        ledger = self.versions.project(
            receipt.conversation_id, RequestContext(user_id=owner_id), create=False
        )
        if ledger and receipt.workflow_path.startswith("version://"):
            version_run = next(
                (
                    item
                    for item in self.versions.store.list_runs(ledger.id)
                    if "version://" + item.id == receipt.workflow_path
                ),
                None,
            )
            code_id = version_run.spec.inputs.get("code") if version_run else None
            if code_id:
                version = self.versions.store.get_version(ledger.id, code_id)
                source = version.manifest.source.text
                if source is not None:
                    try:
                        validate_archive_document(source)
                    except ValueError:
                        data["dsl"] = _withheld("unsafe_dsl")
                    else:
                        writer.record(
                            f"{prefix}/dsl.json",
                            {"filename": "workflow.py", "text": source},
                        )
                        data["dsl"] = {"file": "dsl.json", "version_id": code_id}
        writer.record(f"{prefix}/receipt.json", data)

    def _registered_outputs(
        self,
        writer: EvidenceWriter,
        root: str,
        conversation_id: str,
        owner_id: str,
        execution: ExperimentExecutionView,
    ) -> list[JsonValue]:
        report_ids = execution.registered_report_ids
        if not report_ids:
            return []
        ledger = self.versions.project(
            conversation_id, RequestContext(user_id=owner_id), create=False
        )
        if ledger is None:
            return []
        binding = [execution.plan_sequence, execution.run_id]
        keys = {
            delivery_version_key(execution, "report"),
            delivery_key(execution, "report"),
            delivery_key(execution, REBUILT_REPORT),
        }
        outputs: list[JsonValue] = []
        for report_id in dict.fromkeys(report_ids):
            try:
                report = self.versions.store.get_version(ledger.id, report_id)
            except ValueError:
                continue
            if (
                report.state != "ready"
                or report.kind not in {"report", "evaluation"}
                or report.manifest.summary.get("plan_execution") != binding
            ):
                continue
            for edge in report.manifest.parents:
                if edge.relation == "supersedes":
                    continue
                try:
                    validate_archive_document(edge.relation)
                except ValueError:
                    outputs.append(_withheld("unsafe_output_role"))
                    continue
                row: JsonObject = {
                    "role": edge.relation,
                    "version_id": edge.version_id,
                    "report_version_id": report_id,
                    "source": "registered_report_parent",
                }
                try:
                    asset = self.versions.store.get_version(ledger.id, edge.version_id)
                except ValueError:
                    outputs.append({**row, **_withheld("version_missing")})
                    continue
                asset_binding = asset.manifest.summary.get("plan_execution")
                # Approved plan delivery also accepts versions attributed by the
                # platform producer instead of a plan_execution summary.
                if asset_binding != binding and not (
                    asset_binding is None
                    and asset.producer_run_id
                    and report.registration_key in keys
                ):
                    outputs.append({**row, **_withheld("execution_binding_mismatch")})
                    continue
                row.update(
                    kind=asset.kind,
                    version_no=asset.version_no,
                    version_state=asset.state,
                    producer_run_id=asset.producer_run_id,
                )
                if asset.state in {"ready", "reference_only"}:
                    row.update(_output_asset(writer, root, conversation_id, asset))
                else:
                    row.update(_withheld("version_not_finalized"))
                outputs.append(row)
        return outputs

    def stage(
        self,
        owner_id: str,
        conversation_id: str,
        execution: ExperimentExecutionView,
        sequence: int,
    ) -> None:
        if not execution.stage_id:
            return
        writer = self.open_writer(execution.project_id, conversation_id, owner_id, None)
        if writer is None:
            return
        root = _dev_root(execution.stage_id, execution.plan_sequence, execution.run_id)
        identity: JsonObject = {
            "schema_version": 1,
            "project_id": execution.project_id,
            "conversation_id": conversation_id,
            "stage_id": execution.stage_id,
            "execution_id": execution.run_id,
            "plan_sequence": execution.plan_sequence,
            "attempt": execution.plan_attempt,
            "task_id": execution.task_id,
        }
        writer.record(f"{root}/receipt.json", identity)
        observation: JsonObject = {
            **identity,
            "sequence": sequence,
            "status": execution.state,
            "report_status": execution.report_state,
            "platform_task_ids": list(
                dict.fromkeys(
                    x
                    for x in (execution.platform_task_id, *execution.platform_task_ids)
                    if x
                )
            ),
            "report_version_ids": list(execution.registered_report_ids),
        }
        observation["registered_outputs"] = self._registered_outputs(
            writer, root, conversation_id, owner_id, execution
        )
        report = execution.report_uri
        if report:
            try:
                validate_archive_document(report)
            except ValueError:
                observation["report"] = _withheld("unsafe_report_uri")
            else:
                observation["report"] = {
                    "source_uri": report,
                    "preservation": "reference_only",
                }
                directory = PurePosixPath(report)
                if report.startswith(
                    ("/workspace/", "/.pyromind-agent/")
                ) and directory.suffix.lower() in {".json", ".html", ".md", ".jsonl"}:
                    target = (
                        f"{root}/files/{sequence}/{archive_segment(directory.name)}"
                    )
                    observation["report"] = capture_reference(writer, target, report)
        writer.record(f"{root}/observations/{sequence}.json", observation)
