"""Read only the Dataset exports registered on a selected flywheel attempt."""

import json
from pathlib import Path, PurePosixPath
from typing import Any

from pyromind_agent_server.echomind_graph_runs import ArtifactRef, GraphRunStore
from pyromind_agent_server.echomind_lineage_submission import safe_storage_uri
from pyromind_agent_server.echomind_projects import ProjectNode
from pyromind_agent_server.echomind_run_lineage import _release
from pyromind_agent_server.echomind_stage_runs import (
    ProjectArtifact,
    ProjectRunStore,
    StageRun,
)
from pyromind_agent_server.echomind_storage import canonical_sha256
from pyromind_agent_server.evaluation_storage import build_evaluation_storage
from pyromind_runtime.application.project_observations import dataset_report_files
from pyromind_runtime.domain.context import RequestContext
from pyromind_runtime.domain.observations import (
    ObservationDatasetFile,
    ObservationReportDetails,
)
from pyromind_runtime.ports.storage import (
    EvaluationStorageMissingError,
    EvaluationStorageUnavailableError,
)


_MAX_FILE_BYTES = 256 * 1024
_MAX_INSPECTIONS = 4
_DATASET_SPLITS = {"dataset.messages.train", "dataset.messages.validation"}


def _registered_file(
    store: ProjectRunStore,
    stage: StageRun,
    node: ProjectNode,
    ref: ArtifactRef,
    artifact: ProjectArtifact,
    conversation_id: str,
) -> ObservationDatasetFile | None:
    port_name = ref.metadata.get("port")
    port = node.outputs.get(port_name) if isinstance(port_name, str) else None
    if (
        port is None
        or port.artifact_type != ref.artifact_type
        or artifact.kind != ref.artifact_type
        or artifact.project_id != stage.project_id
        or artifact.node_id != node.id
        or artifact.run_id not in (stage.run_id, stage.reused_from_stage_run_id)
        or artifact.uri != f"artifacts/{artifact.artifact_id}.json"
        or ref.uri != artifact.uri
        or ref.content_sha256 != f"sha256:{artifact.content_sha256}"
    ):
        return None
    content: dict[str, Any] = {}
    try:
        doc = store.load_artifact(
            project_id=stage.project_id, artifact_id=artifact.artifact_id
        )
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        return None
    else:
        if (
            doc.artifact != artifact
            or canonical_sha256(doc.content) != ref.content_sha256
        ):
            return None
        content = doc.content
    path = safe_storage_uri(content.get("uri") or ref.metadata.get("source_uri"))
    if not path or (
        "source_uri" in ref.metadata and ref.metadata["source_uri"] != path
    ):
        return None
    parts = PurePosixPath(path).parts
    if parts[2:3] == (".pyromind-agent",) and parts[3:4] != (conversation_id,):
        return None
    if str(PurePosixPath(path)) != path:
        return None
    row = {
        key: content[key]
        for key in ("sample_count", "size_bytes", "distributions")
        if key in content
    }
    stats = content.get("stats")
    if isinstance(stats, dict):
        for reported in dataset_report_files(stats, explicit_only=True):
            if reported.path == path:
                row.update(reported.model_dump(exclude_none=True))
                break
    rows = dataset_report_files({"files": [{**row, "path": path}]}, explicit_only=True)
    return next(iter(rows), None)


def _jsonl_count(content: bytes) -> int | None:
    try:
        rows = (json.loads(line) for line in content.splitlines() if line.strip())
        count = 0
        for row in rows:
            if not isinstance(row, dict):
                return None
            count += 1
        return count
    except (ValueError, RecursionError):
        return None


def flywheel_dataset_details(
    root: Path,
    project_id: str,
    conversation_id: str,
    project_node_id: str,
    graph_run_id: str,
    context: RequestContext,
) -> ObservationReportDetails:
    run = GraphRunStore(root).load(project_id=project_id, run_id=graph_run_id)
    if run.run_id != graph_run_id or run.execution_mode != "published":
        raise FileNotFoundError("Flywheel round is unavailable")
    release = _release(root, run)
    if release.release_id != run.release_id:
        raise ValueError("Flywheel release mismatch")
    node = next(
        (
            node
            for node in release.nodes
            if node.id == project_node_id and node.type == "dataset"
        ),
        None,
    )
    if node is None:
        raise FileNotFoundError("Dataset node is unavailable")
    store = ProjectRunStore(root)
    stages = store.list_for_graph_run(project_id=project_id, graph_run_id=run.run_id)
    stage = max(
        (
            s
            for s in stages
            if s.node_id == node.id
            and s.node_type == node.type
            and s.project_id == run.project_id
            and s.mode == "published_run"
        ),
        key=lambda s: (s.attempt, s.created_at, s.run_id),
        default=None,
    )
    files: dict[str, ObservationDatasetFile] = {}
    if stage and stage.status == "succeeded":
        artifacts = {a.artifact_id: a for a in stage.artifacts}
        for ref in stage.output_refs:
            if ref.artifact_type not in _DATASET_SPLITS:
                continue
            aid = ref.metadata.get("artifact_id")
            if not isinstance(aid, str) or aid not in artifacts:
                continue
            file = _registered_file(
                store, stage, node, ref, artifacts[aid], conversation_id
            )
            if file:
                files[file.path] = file

    can_read = (context.cookie or context.authorization) and (
        not run.lineage_cluster or run.lineage_cluster == context.x_cluster
    )
    if files and can_read:
        storage = build_evaluation_storage(
            context, timeout=3, max_read_bytes=_MAX_FILE_BYTES, read_attempts=1
        )
        for file in list(files.values())[:_MAX_INSPECTIONS]:
            if (
                not file.path.lower().endswith(".jsonl")
                or (file.size_bytes is not None and file.size_bytes > _MAX_FILE_BYTES)
                or (file.size_bytes is not None and file.sample_count is not None)
            ):
                continue
            try:
                content = storage.read(file.path)
            except (
                EvaluationStorageMissingError,
                EvaluationStorageUnavailableError,
                PermissionError,
                OSError,
                ValueError,
            ):
                continue
            if len(content) <= _MAX_FILE_BYTES:
                files[file.path] = file.model_copy(
                    update={
                        "size_bytes": len(content),
                        "sample_count": _jsonl_count(content)
                        if file.sample_count is None
                        else file.sample_count,
                    }
                )
    return ObservationReportDetails(
        project_id=project_id,
        graph_run_id=graph_run_id,
        project_node_id=node.id,
        report_version_ids=(),
        files=tuple(files.values()),
    )
