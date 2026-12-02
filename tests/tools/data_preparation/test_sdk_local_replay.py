import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from pyromind_sdk.client.studio import StudioClient

from pyromind_common.platform.preparation import (
    LocalFiles,
    StagingDirectory,
    run_pipeline_locally,
    verify_pipeline_locally,
)
from pyromind_common.platform.recipe import read_prepared_dataset_recipe
from pyromind_common.platform.scene_options import PipelineOptions


@pytest.mark.parametrize(
    ("sample_count", "uses_validation", "field", "original_task", "error"),
    [
        (2, True, "messages", "1547", None),
        (1, False, "messages", "1547", None),
        (1, True, "messages", "1547", "at least 2 rows"),
        (6, True, "messages", "1547", "1-5 manifest rows"),
        (2, True, "training_messages", "1547", "cannot read training_messages"),
        (2, True, "messages", None, None),
        (6, True, "messages", None, "1-5 manifest rows"),
    ],
)
def test_local_replay_executes_frozen_recipe_and_only_marks_success(
    tmp_path,
    sdk_run_id,
    processing_scripts,
    sdk_model_profiles,
    monkeypatch,
    sample_count,
    uses_validation,
    field,
    original_task,
    error,
):
    mount = tmp_path.resolve()
    root = mount / "conversation"
    root.mkdir()
    staging = StagingDirectory(
        root / str(sdk_run_id), f"/workspace/conversation/{sdk_run_id}"
    )
    # Map the two production mount spellings into this test's isolated filesystem.
    monkeypatch.setattr(StagingDirectory, "mounted", lambda path: staging)
    source = mount / "input.jsonl"
    source.write_text(
        "".join(
            json.dumps({"id": number, "text": f"prompt {number}"}) + "\n"
            for number in range(sample_count)
        )
    )
    copy_script = (
        "import sys\nfrom pathlib import Path\n"
        "source, destination = map(Path, sys.argv[1:]); "
        "destination.write_bytes(source.read_bytes())\n"
    )
    (root / "prepare.py").write_text(copy_script)
    (root / "pipeline.py").write_text(
        "import os\nassert os.environ.get('DF_API_KEY')\n" + copy_script
    )
    (root / "export.py").write_text(
        "import json, sys\n"
        "from pathlib import Path\n"
        "source, output = map(Path, sys.argv[1:])\n"
        "rows = []\n"
        "for line in source.read_text().splitlines():\n"
        "    row = json.loads(line)\n"
        '    row["messages"] = [{"role": "user", "content": row["text"]},\n'
        '                       {"role": "assistant", "content": "answer"}]\n'
        "    rows.append(json.dumps(row) + '\\n')\n"
        "(output / 'train_messages.jsonl').write_text(rows[0])\n"
        "(output / 'val_messages.jsonl').write_text(''.join(rows[1:]))\n"
    )
    real_run = subprocess.run

    def run_in_test_mount(command, **kwargs):
        if command[-1] == "--prepare":
            assert "param" not in kwargs["env"]
            return subprocess.CompletedProcess(
                command,
                0,
                json.dumps({"ready": True, "interpreter": sys.executable}),
                "",
            )
        assert command[:2] == ["sh", "-c"]
        key = sdk_model_profiles["text"]["DF_API_KEY"]
        assert kwargs["env"]["param"] == key and key not in command[2]
        assert "PYROMIND_DATAFLOW_PROFILES" not in kwargs["env"]
        assert " -m venv " not in command[2]
        return real_run(
            [*command[:2], command[2].replace("/workspace", str(mount))], **kwargs
        )

    monkeypatch.setattr(subprocess, "run", run_in_test_mount)

    def forbidden(*args, **kwargs):
        pytest.fail("Local proof must not call Studio or a platform validator")

    monkeypatch.setattr(httpx.Client, "send", forbidden)
    monkeypatch.setattr(StudioClient, "create", forbidden)
    options = PipelineOptions(
        script_path="pipeline.py",
        prepare_script_path="prepare.py",
        sft_export_script_path="export.py",
        input_path="/workspace/input.jsonl",
        model_profile="text",
        batch_label_source="dataset",
        replay_of_task_id=original_task,
    )

    def execute(replay: bool = bool(original_task)):
        run = verify_pipeline_locally if replay else run_pipeline_locally
        return run(
            options,
            files=LocalFiles(root),
            staging=staging,
            runtime_dir=processing_scripts / "preparation",
            run_id=sdk_run_id,
            train_uses_validation=uses_validation,
            train_fields={"messages_field": field},
        )

    marker = staging.local / "local-replay.json"
    if original_task is None:
        with pytest.raises(ValueError, match="requires an original task"):
            execute(replay=True)
        assert not staging.local.exists()
    if error:
        with pytest.raises(ValueError, match=error):
            execute()
        assert not marker.exists()
        if error.endswith("rows"):
            assert not (staging.local / "processed.jsonl").exists()
        return
    outcome = execute()
    if original_task is None:
        assert isinstance(outcome, dict)
        assert not marker.exists()
        assert Path(outcome["output_dir"]) == staging.local
        assert Path(outcome["train_path"]).is_file()
        assert outcome["validation_path"] and Path(outcome["validation_path"]).is_file()
        persisted = json.dumps(outcome)
    else:
        assert isinstance(outcome, str) and Path(outcome) == marker
        persisted = marker.read_text()
    assert sdk_model_profiles["text"]["DF_API_KEY"] not in persisted
    result = json.loads(persisted)
    config = result["workflow"]["nodes"][0]["data"]["config"]
    if original_task:
        assert result["schema_version"] == 1
        assert result["run_id"] == str(sdk_run_id)
        assert config["param"] == "DF_API_KEY"
    else:
        assert config["param"].startswith("{{pyromind.dataset-key:")
        assert "Replay requires 1-5 manifest rows" not in config["command"]
    assert "/target-workspace" in config["command"]
    recipe = read_prepared_dataset_recipe(config["command"])
    assert recipe is not None and result["recipe"] == recipe.model_dump(mode="json")
    assert recipe.replay_of_task_id == original_task
    proof = json.loads((staging.local / "verification.json").read_text())
    assert proof["train_rows"] == 1 and proof["val_rows"] == sample_count - 1
    with pytest.raises(FileExistsError):
        execute()
