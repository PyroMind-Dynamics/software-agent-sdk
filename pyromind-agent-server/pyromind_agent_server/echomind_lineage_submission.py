from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from http.cookies import SimpleCookie
from pathlib import Path, PurePosixPath
from typing import Any

from pyromind_agent_server.echomind_graph_runs import GraphRun, TaskRun
from pyromind_agent_server.echomind_lineage_policy import lineage_enabled
from pyromind_agent_server.echomind_lineage_storage import ArchiveOutbox
from pyromind_agent_server.echomind_stage_runs import StageRun
from pyromind_agent_server.echomind_storage import canonical_sha256
from pyromind_runtime.application.development_lineage import archive_segment
from pyromind_runtime.domain.context import RequestContext
from pyromind_runtime.domain.lineage_evidence import validate_archive_document


_logger = logging.getLogger(__name__)
_prepared_target: ContextVar[tuple[Path, str, str] | None] = ContextVar(
    "graph_lineage_prepared_target", default=None
)


def attempt_prefix(run: GraphRun, stage: StageRun) -> str:
    return f"runs/{run.run_id}/{archive_segment(stage.node_id)}/{stage.run_id}"


@contextmanager
def observe_platform_submission(
    root: Path, run: GraphRun, stage: StageRun, task: TaskRun
) -> Iterator[None]:
    path = f"{attempt_prefix(run, stage)}/tasks/{task.task_run_id}"
    target = (
        (root, run.project_id, path)
        if run.lineage_recording and lineage_enabled(run.project_id)
        else None
    )
    token = _prepared_target.set(target)
    try:
        yield
    finally:
        _prepared_target.reset(token)


def record_prepared_workflow(
    workflow: dict[str, Any], *, task_name: str, context: RequestContext | None
) -> None:
    target = _prepared_target.get()
    if target is None:
        return
    root, project_id, prefix = target
    try:
        document = {
            "schema_version": 1,
            "source": "client_before_credential_binding",
            "name": task_name,
            "workflow": workflow,
            "workflow_sha256": canonical_sha256(workflow),
        }
        validate_archive_document(document)
        if context:
            encoded = str(document)
            credentials = [context.authorization, context.cookie]
            if context.authorization:
                credentials.append(context.authorization.removeprefix("Bearer "))
            if context.cookie:
                parsed = SimpleCookie(context.cookie)
                credentials.extend(item.value for item in parsed.values() if item.value)
            if any(value and value in encoded for value in credentials):
                raise ValueError("credential-bearing document")
        ArchiveOutbox(root, project_id).record(f"{prefix}/prepared.json", document)
    except Exception:
        _logger.warning("Graph lineage prepared evidence unavailable for %s", prefix)


def safe_storage_uri(value: object) -> str | None:
    if not isinstance(value, str) or not value.startswith("/workspace/"):
        return None
    if (
        any(char in value for char in ("?", "#", "\\", ":"))
        or any(ord(char) < 32 for char in value)
        or ".." in PurePosixPath(value).parts
    ):
        return None
    return value
