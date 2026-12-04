import json
from datetime import timedelta
from hashlib import sha256

import pytest

from pyromind_runtime.application.consolidation_repairs import (
    freeze_repair_reference,
    plan_repair,
    repair_recipe_path,
)
from pyromind_runtime.domain.base import utc_now
from pyromind_runtime.domain.capabilities import HarnessCapabilities
from pyromind_runtime.domain.commands import CommandReceipt
from pyromind_runtime.domain.content import JsonObject, TextContent
from pyromind_runtime.domain.context import RequestContext
from pyromind_runtime.domain.snapshot import (
    ConversationSnapshot,
    TimelineOperation,
)
from pyromind_runtime.domain.storage_paths import to_storage_api_path
from pyromind_runtime.domain.versions import canonical

from .test_versions import versions as versions


def test_repair_waits_for_author_then_reports_persistent_gap():
    snapshot = ConversationSnapshot(
        conversation_id="test", capabilities=HarnessCapabilities()
    )

    def next_repair(*, state=snapshot, receipts=(), revision="", retry=None):
        return plan_repair(
            stage="dataset",
            evidence="sha256:" + "3" * 64,
            facts={"stage": "dataset", "development_task": {"task_id": "1086"}},
            issues=["dataset_sft_export_missing"],
            revision=revision,
            receipts=receipts,
            snapshot=state,
            retry_command_id=retry,
        )

    first, command = next_repair()
    assert first.status == "working" and command
    assert "主会话直接补齐" in command.content[0].model_dump_json()
    assert next_repair()[1] == command
    assert "1086" in command.content[0].model_dump_json()
    assert "verify_pipeline_locally" not in command.content[0].model_dump_json()
    assert "真实输入输出在采用后的 Debug 验证" in command.content[0].model_dump_json()
    assert "submit_workflow" not in command.content[0].model_dump_json()
    permission = snapshot.model_copy(update={"status": "waiting_for_confirmation"})
    assert "待授权" in next_repair(state=permission)[0].message
    active = snapshot.model_copy(update={"status": "running"})
    assert "平台" not in next_repair(state=active)[0].message
    old = CommandReceipt(
        command_id=first.command_id,
        status="completed",
        recorded_at=utc_now() - timedelta(minutes=10),
    )
    child = TimelineOperation(
        item_id="child", started_seq=1, name="dataset", category="subagent"
    )
    pending = snapshot.model_copy(update={"timeline": (child,)})
    assert next_repair(state=pending, receipts=(old,))[0].status == "working"
    user = snapshot.model_copy(update={"status": "waiting_for_input"})
    assert next_repair(state=user, receipts=(old,))[0].status == "needs_input"
    stopped, second = next_repair(receipts=(old,))
    assert stopped.status == "blocked" and second is None
    assert next_repair(receipts=(old,), retry="different")[1] is None
    _, retry = next_repair(receipts=(old,), retry=old.command_id)
    assert retry and retry.command_id != old.command_id
    fixed, patch = next_repair(receipts=(old,), revision="new-patch")
    assert patch and fixed.command_id not in {old.command_id, retry.command_id}


def test_dataset_repair_checks_export_against_accepted_train_fields():
    fields: JsonObject = {"image_field": "images", "assistant_response_field": "gt"}
    _, command = plan_repair(
        stage="dataset",
        evidence="sha256:" + "4" * 64,
        facts={"train_input_fields": fields},
        issues=["dataset_train_fields_missing"],
        revision="",
        receipts=(),
        snapshot=ConversationSnapshot(
            conversation_id="test", capabilities=HarnessCapabilities()
        ),
        retry_command_id=None,
    )
    assert command and isinstance(command.content[0], TextContent)
    guidance, facts = command.content[0].text.rsplit("\n", 1)
    assert json.loads(facts)["train_input_fields"] == fields
    assert "复用 Dataset 成功的一步式配方" in guidance
    assert "Train 的固定验证集保留在 Train" in guidance
    assert "不运行数据处理、模型或两批小样" in guidance
    assert "dataset_local_runs" not in guidance
    assert "dataset_runtime" in guidance
    assert repair_recipe_path("sha256:" + "4" * 64, "dataset") in guidance


def test_repair_reference_freezes_content_and_prompts_only_with_its_pointer(versions):
    service, snapshots, project, context = versions
    assert project
    command_text = "frozen-source-marker\n" * 10000
    reference: JsonObject = {
        "workflow": {
            "nodes": [
                {
                    "id": "train",
                    "data": {"config": {"command": command_text}},
                }
            ],
            "edges": [],
        }
    }
    pointer = freeze_repair_reference(
        service, project.conversation_id, "train", reference, context
    )
    assert pointer == freeze_repair_reference(
        service, project.conversation_id, "train", reference, context
    )
    assert set(pointer) == {"path", "artifact_id", "sha256"}
    assert pointer["sha256"] == sha256(canonical(reference).encode()).hexdigest()
    path = pointer["path"]
    assert isinstance(path, str) and path.startswith("/workspace/")
    stored = snapshots.path(to_storage_api_path(path), context).read_text()
    assert json.loads(stored) == reference
    updated = freeze_repair_reference(
        service,
        project.conversation_id,
        "train",
        {**reference, "revision": 2},
        context,
    )
    assert updated["artifact_id"] != pointer["artifact_id"]
    assert snapshots.path(to_storage_api_path(path), context).read_text() == stored
    graph_pointer = freeze_repair_reference(
        service, project.conversation_id, "graph", reference, context
    )
    assert graph_pointer["artifact_id"] != pointer["artifact_id"]
    _, command = plan_repair(
        stage="train",
        evidence="sha256:" + "5" * 64,
        facts={"workflow_reference": pointer},
        issues=["workflow_binding_required"],
        revision="",
        receipts=(),
        snapshot=ConversationSnapshot(
            conversation_id=project.conversation_id,
            capabilities=HarnessCapabilities(),
        ),
        retry_command_id=None,
    )
    assert command and isinstance(command.content[0], TextContent)
    prompt = command.content[0].text
    artifact_id = pointer["artifact_id"]
    assert isinstance(artifact_id, str) and artifact_id in prompt
    assert path in prompt
    assert "json.loads(Path(workflow_reference['path']).read_text())" in prompt
    assert "frozen-source-marker" not in prompt
    assert context.cookie not in stored + canonical(pointer) + prompt
    assert len(prompt) < 5000


@pytest.mark.parametrize("case", ["foreign_user", "missing_project", "credential"])
def test_repair_reference_refuses_unowned_or_unsafe_snapshots(versions, case):
    service, _, project, context = versions
    assert project
    conversation = project.conversation_id
    request_context = context
    reference: JsonObject = {"workflow": {"nodes": [], "edges": []}}
    if case == "foreign_user":
        request_context = RequestContext(user_id="another-user")
    elif case == "missing_project":
        conversation = "no-version-project"
    else:
        reference["authorization"] = "fixture-credential"
    with pytest.raises((PermissionError, ValueError)):
        freeze_repair_reference(
            service, conversation, "dataset", reference, request_context
        )
    assert service.store.list_versions(project.id) == []
