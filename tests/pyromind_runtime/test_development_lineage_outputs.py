from unittest.mock import Mock
from uuid import uuid4

import pytest

from pyromind_runtime.application.development_lineage import DevelopmentArchive
from pyromind_runtime.application.plan_artifact_delivery import delivery_version_key
from pyromind_runtime.application.plan_execution import with_plan_report
from pyromind_runtime.application.versions import Versions
from pyromind_runtime.domain.content import JsonObject
from pyromind_runtime.domain.context import RequestContext
from pyromind_runtime.domain.experiment_execution import ExperimentExecutionView
from pyromind_runtime.domain.versions import SaveVersion, SnapshotSource, VersionParent
from pyromind_runtime.infrastructure.file_artifact_snapshots import (
    FileArtifactSnapshots,
)
from pyromind_runtime.infrastructure.sqlite_version_store import SQLiteVersionStore


@pytest.fixture
def dev_delivery(tmp_path):
    context = RequestContext(user_id="42")
    cid = uuid4().hex
    snapshots = FileArtifactSnapshots(tmp_path / "storage")
    versions = Versions(SQLiteVersionStore(tmp_path / "versions.db"), snapshots)
    ledger = versions.project(cid, context)
    assert ledger
    run = ExperimentExecutionView(
        project_id=str(uuid4()),
        run_id="run1",
        plan_sequence=1,
        stage_id="dataset",
        task_id="prepare",
        task_name="prepare",
        role_id="main",
        state="succeeded",
        report_state="pending",
        platform_task_id="1379",
    )
    binding: JsonObject = {"plan_execution": [run.plan_sequence, run.run_id]}
    parents = []
    uris = {
        "train_messages": f"/.pyromind-agent/{cid}/run/train.jsonl",
        "val_messages": f"/.pyromind-agent/{cid}/run/val.jsonl",
        "candidate_model": f"/.pyromind-agent/{cid}/run/merged",
        "fixed_validation": "/datasets/shared/val.jsonl",
        "foreign_data": f"/.pyromind-agent/{uuid4().hex}/data.jsonl",
        "old_attempt": f"/.pyromind-agent/{cid}/old/train.jsonl",
    }
    for role, uri in uris.items():
        local = snapshots.path(uri, context)
        local.parent.mkdir(parents=True, exist_ok=True)
        if role == "candidate_model":
            local.mkdir()
        else:
            local.write_text('{"messages": []}\n')
        version = versions.save(
            ledger,
            f"output:{role}",
            SaveVersion(
                kind="model" if role == "candidate_model" else "dataset",
                logical_key=role,
                source=SnapshotSource(storage_ref=uri, reference_only=True),
                summary={"plan_execution": [0, "older"]}
                if role == "old_attempt"
                else binding,
                output_role=role,
            ),
            context,
        )
        parents.append(VersionParent(relation=role, version_id=version.id))
    report = versions.save(
        ledger,
        delivery_version_key(run, "report"),
        SaveVersion(
            kind="report",
            logical_key="prepare/report",
            source=SnapshotSource(text="{}", filename="report.json"),
            parents=parents,
            summary=binding,
        ),
        context,
    )
    return cid, versions, with_plan_report(run, report), report, uris


def test_registered_outputs_are_bounded_to_delivery_and_archive_individual_files(
    dev_delivery, monkeypatch
):
    cid, versions, run, report, uris = dev_delivery
    writer = Mock()
    dev = DevelopmentArchive(lambda *_: writer, versions)
    monkeypatch.setattr(
        versions.store, "list_runs", lambda *_: pytest.fail("full scan")
    )
    monkeypatch.setattr(
        versions.store, "list_versions", lambda *_: pytest.fail("full scan")
    )
    dev.stage("42", cid, run, 5)
    observation = writer.record.call_args.args[1]
    assets = {item["role"]: item for item in observation["registered_outputs"]}
    assert observation["report_version_ids"] == [report.id]
    assert observation["report"]["source_uri"] == run.report_uri
    expected_ids = {p.relation: p.version_id for p in report.manifest.parents}
    for role in ("train_messages", "val_messages"):
        asset = assets[role]
        assert asset["version_id"] == expected_ids[role]
        assert asset["version_no"] == 1 and asset["report_version_id"] == report.id
        assert asset["preservation"] == "capture_requested"
        assert (
            asset["capture_scope"] == "file_only" and asset["source_uri"] == uris[role]
        )
        assert asset["expected_sha256"] is None
    assert assets["candidate_model"]["kind"] == "model"
    assert assets["candidate_model"]["preservation"] == "reference_only"
    assert assets["fixed_validation"]["preservation"] == "reference_only"
    assert assets["foreign_data"]["reason"] == "outside_conversation"
    assert "source_uri" not in assets["foreign_data"]
    assert assets["old_attempt"]["reason"] == "execution_binding_mismatch"
    assert {call.args[1] for call in writer.capture_file.call_args_list} == {
        uris["train_messages"],
        uris["val_messages"],
        run.report_uri,
    }


def test_unregistered_or_different_attempt_cannot_inherit_output_versions(dev_delivery):
    cid, versions, run, _, _ = dev_delivery
    writer = Mock()
    dev = DevelopmentArchive(lambda *_: writer, versions)
    dev.stage("42", cid, run.model_copy(update={"run_id": "different"}), 3)
    assert writer.record.call_args.args[1]["registered_outputs"] == []
    dev.stage(
        "42", cid, run.model_copy(update={"artifacts": ({"artifact_id": "absent"},)}), 4
    )
    assert writer.record.call_args.args[1]["registered_outputs"] == []
