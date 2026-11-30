"""Prepare the selected Storage range for an EchoMind GraphRun."""

from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

from pyromind_agent_server.echomind_graph_runs import GraphRun
from pyromind_agent_server.echomind_storage import project_directory, read_model
from pyromind_common.platform.sample_batch import SampleBatchStorage
from pyromind_runtime.domain.storage_paths import normalize_workspace_path


BATCH_SAMPLE_REQUEST_PREFIX = "batch-sample:"


class BatchSampleProgress(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_path: str = Field(min_length=1, max_length=4000)
    offset: int = Field(ge=0, le=2**53 - 1, strict=True)
    limit: int = Field(ge=1, le=1000, strict=True)

    @field_validator("source_path")
    @classmethod
    def workspace_source(cls, value: str) -> str:
        return normalize_workspace_path(value)


class BatchSampleSelection(BatchSampleProgress):
    request_id: UUID


class BatchSampleRequest(BaseModel):
    selection: BatchSampleSelection
    release_id: str
    release_digest: str
    input_name: str
    prepared_path: str | None = None

    def matches_run(self, run: GraphRun) -> bool:
        return (
            run.request_id
            == f"{BATCH_SAMPLE_REQUEST_PREFIX}{self.selection.request_id}"
            and run.execution_mode == "published"
            and run.trigger == "manual"
            and run.release_id == self.release_id
            and run.release_digest == self.release_digest
            and self.prepared_path is not None
            and run.inputs.get(self.input_name) == self.prepared_path
        )


def batch_sample_request_path(
    projects_root: Path, project_id: str, request_id: UUID
) -> Path:
    return (
        project_directory(projects_root, project_id)
        / "batch-sample-requests"
        / f"{request_id}.json"
    )


def read_run_sample_batch(
    projects_root: Path, run: GraphRun
) -> BatchSampleProgress | None:
    if not run.request_id.startswith(BATCH_SAMPLE_REQUEST_PREFIX):
        return None
    try:
        request_id = UUID(run.request_id.removeprefix(BATCH_SAMPLE_REQUEST_PREFIX))
        path = batch_sample_request_path(projects_root, run.project_id, request_id)
        record = read_model(path, BatchSampleRequest)
    except (OSError, ValueError):
        return None
    if not record.matches_run(run):
        return None
    return BatchSampleProgress(
        source_path=record.selection.source_path,
        offset=record.selection.offset,
        limit=record.selection.limit,
    )


def materialize_sample_batch(
    *, storage: object, source_path: str, output_root: str, offset: int, limit: int
) -> str:
    if not isinstance(storage, SampleBatchStorage):
        raise ValueError("当前 Project 的 Storage 工作区不可用，无法准备采集批次。")
    return storage.materialize_sample_batch(
        source_path=source_path, output_root=output_root, offset=offset, limit=limit
    )
