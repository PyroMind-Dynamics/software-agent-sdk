import hashlib
import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest

from pyromind_agent_server.echomind_lineage_storage import ArchiveOutbox, _deliver
from pyromind_agent_server.echomind_projects import ProjectStore
from pyromind_runtime.domain.experiment_plans import PlanRevision, WorkflowPlan
from pyromind_runtime.infrastructure.mounted_lineage import MountedLineageWriter
from pyromind_runtime.ports.lineage_storage import ArchiveConflict, ArchiveRejected


@pytest.fixture
def archive(tmp_path):
    pid, cid = str(uuid4()), uuid4().hex
    root, mount = tmp_path / "projects", tmp_path / "mount"
    mount.mkdir()
    ProjectStore(root).bind_plan(
        PlanRevision(
            project_id=pid,
            revision=1,
            confirmed_by="42",
            plan=WorkflowPlan.model_validate(
                {
                    "skill": "experiment-planning",
                    "name": "Evidence",
                    "goal": "Retain evidence",
                    "resources": [],
                    "stages": [{"id": "dataset", "name": "Dataset"}],
                    "edges": [],
                }
            ),
        ),
        conversation_id=cid,
        cluster="cn-east-1",
        owner_user_id="42",
    )

    def remote(argv):
        return subprocess.check_output([sys.executable, *argv[1:]], text=True)

    return (
        ArchiveOutbox(root, pid),
        MountedLineageWriter(remote, str(mount), pid, cid),
        mount,
        cid,
    )


def test_archive_restores_files_and_keeps_immutable_revision_chain(archive):
    box, writer, mount, cid = archive
    prefix = "runs/one"
    source = Path(".pyromind-agent", cid, "echomind-runs/one/train.jsonl")
    path = mount / source
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"label":"PASS"}\n')
    assert box.status(prefix) == "historical"
    box.record(prefix + "/manifest.json", {"revisions": "revisions"})
    box.capture_file(
        prefix + "/files/train.jsonl",
        "/workspace/" + str(source),
        expected_sha256="sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
    )
    rev = box.revision(prefix, {"state": "active"})
    assert box.revision(prefix, {"state": "active"}) == rev
    rev2 = box.revision(prefix, {"state": "succeeded"})
    assert box.status(prefix) == "pending"
    fresh = ArchiveOutbox(box.root, box.project_id)
    fresh.flush(writer)
    assert fresh.status(prefix) == "verified"
    out = mount / ".pyromind-agent" / "projects" / box.project_id
    assert (out / prefix / "files/train.jsonl").read_bytes() == path.read_bytes()
    proof = json.loads((out / prefix / "files/train.jsonl.proof.json").read_bytes())
    assert proof["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert json.loads((out / rev2).read_bytes())["previous_sha256"] == (
        hashlib.sha256((out / rev).read_bytes()).hexdigest()
    )
    entry = fresh.entry(rev)
    assert entry and entry["storage_uri"].endswith(rev)
    assert not fresh.due()


def test_archive_write_conflict_after_timeout_and_local_key_race(archive):
    box, writer, *_ = archive
    path = "dev/train/attempt/receipt.json"

    def record(number):
        try:
            box.record(path, {"number": number})
        except ArchiveConflict:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(record, (1, 2))) == [False, True]
    assert box.entry(path)["status"] == "conflict"
    box.record("runs/one/task.json", {"accepted": True})

    class LostResponse:
        def put(self, relative_path, payload):
            writer.put(relative_path, payload)
            raise TimeoutError

        def copy(self, relative_path, source, expected_sha256):
            pytest.fail("unexpected file copy")

    box.flush(LostResponse())
    assert box.entry("runs/one/task.json")["status"] == "pending"
    with sqlite3.connect(box.db) as db:
        db.execute("UPDATE objects SET next_try=0")
    ArchiveOutbox(box.root, box.project_id).flush(writer)
    assert box.entry("runs/one/task.json")["status"] == "verified"
    with pytest.raises(ArchiveConflict):
        writer.put("runs/one/task.json", b"different")


def test_archive_scopes_secrets_symlinks_content_and_transport_size(archive):
    box, writer, mount, cid = archive
    with pytest.raises(ArchiveRejected):
        box.capture_file("x.json", "/workspace/.pyromind-agent/other/x.json")
    with pytest.raises(ValueError):
        box.record("../escape.json", {})
    with pytest.raises(ValueError):
        box.record("dev/script.json", {"cmd": "FAKE_API_KEY=abcdefghijklmnopqrstuv"})
    client = mount / ".pyromind-agent" / cid
    client.mkdir(parents=True)
    (client / "script.py").write_text('API_KEY="abcdefghijklmnopqrstuv"')
    with pytest.raises(ArchiveRejected):
        writer.copy(
            "dev/script.py",
            f"/.pyromind-agent/{cid}/script.py",
            None,
        )
    (client / "link").symlink_to(mount.parent, target_is_directory=True)
    with pytest.raises(ArchiveRejected):
        writer.copy("dev/key", f"/.pyromind-agent/{cid}/link/secret", None)
    large = b"a" * (100 * 1024)
    assert writer.put("dev/config.json", large) == (
        hashlib.sha256(large).hexdigest(),
        len(large),
    )


def test_rejected_script_leaves_gap_and_preserves_remaining_run_evidence(archive):
    box, writer, mount, cid = archive
    path = "runs/one/files/workflow.json"
    src = mount / ".pyromind-agent" / cid / "workflow.json"
    src.parent.mkdir(parents=True)
    src.write_text(json.dumps({"nodes": [{"config": {"wandb_api_key": "abc"}}]}))
    box.capture_file(path, f"/workspace/.pyromind-agent/{cid}/workflow.json")
    manifest = box.revision("runs/one", {"execution_status": "succeeded"})
    box.flush(writer)
    out = mount / ".pyromind-agent" / "projects" / box.project_id
    assert not (out / path).exists()
    proof = json.loads((out / (path + ".proof.json")).read_bytes())
    assert proof["status"] == "unarchivable"
    assert (out / manifest).is_file()
    assert box.status("runs/one") == "partial"


def test_delivery_worker_checks_project_and_recovers_new_files(archive, monkeypatch):
    box, writer, mount, cid = archive
    monkeypatch.setenv("PYROMIND_PROJECT_LINEAGE_ENABLED", "1")
    monkeypatch.delenv("PYROMIND_PROJECT_LINEAGE_PROJECT_IDS", raising=False)
    path = "runs/two/files/later.txt"
    uri = f"/workspace/.pyromind-agent/{cid}/later.txt"
    box.capture_file(path, uri)
    rev = box.revision("runs/two", {"execution_status": "succeeded"})

    def recorded(conversation, context, project_id):
        assert conversation == cid and context.user_id == "42"
        assert context.x_cluster == "cn-east-1" and project_id == box.project_id
        return writer

    _deliver(box.root, None, recorded, lambda: False)
    result = box.entry(rev)
    assert result and result["status"] == "verified"
    assert box.status("runs/two") == "partial"
    source = mount / ".pyromind-agent" / cid / "later.txt"
    source.parent.mkdir(parents=True)
    source.write_text("late evidence")
    with sqlite3.connect(box.db) as db:
        db.execute("UPDATE objects SET next_try=0")
    _deliver(box.root, None, recorded, lambda: False)
    assert box.status("runs/two") == "verified"


def test_delivery_does_not_publish_to_another_project_binding(archive):
    box, writer, mount, cid = archive
    box.record("dev/research.json", {"stage": "research"})
    box.flush(writer, bound_scope=("42", "another-cluster", cid))
    assert box.status() == "pending"
    assert not (mount / ".pyromind-agent" / "projects").exists()


def test_verified_proof_tracks_project_binding_without_rewriting_history(
    archive, monkeypatch
):
    box, writer, *_ = archive
    path = "runs/first/manifest.json"
    box.record(path, {"run": "first"})
    box.revision("runs/first", {"state": "succeeded"})
    box.flush(writer)
    box.record("runs/waiting/result.json", {"state": "succeeded"})
    store = ProjectStore(box.root)
    original = store.load(box.project_id, owner_user_id="42")
    loads = 0
    scope = box._scope

    def count_load():
        nonlocal loads
        loads += 1
        return scope()

    monkeypatch.setattr(box, "_scope", count_load)
    assert box.status("runs/first") == "verified"
    assert box.entry(path)["status"] == "verified"
    assert loads == 1
    store.save(
        original.model_copy(
            update={
                "project": original.project.model_copy(update={"cluster": "us-west-2"})
            }
        )
    )
    before = box.db.read_bytes()
    assert box.status("runs/first") == "error"
    assert box.entry(path) is None
    assert not box.due()
    assert loads == 2
    assert box.db.read_bytes() == before
    with pytest.raises(ArchiveConflict):
        box.record(path, {"run": "first"})
    with pytest.raises(ArchiveConflict):
        box.revision("runs/first", {"state": "succeeded"})
    box.flush(writer)
    store.save(original)
    assert box.status("runs/first") == "verified"
    assert box.entry(path)["storage_uri"].endswith(path)
    assert box.due()
    assert box.entry("runs/waiting/result.json")["status"] == "pending"
