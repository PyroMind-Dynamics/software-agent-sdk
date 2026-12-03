import json
import subprocess
import sys
from pathlib import Path
from runpy import run_path

import pytest
from PIL import Image


VERIFIER = (
    Path(__file__).resolve().parents[2]
    / ".agents/skills/data-processing/scripts/preparation/verify_training_splits.py"
)


@pytest.mark.parametrize(
    ("problem", "error"),
    [
        (None, None),
        ("duplicate", "Sample duplicated"),
        ("other_source", "does not identify one source"),
        ("symlink", "without symlinks"),
        ("outside", "Media resolves outside Storage"),
    ],
)
def test_flat_vision_verifier_keeps_storage_and_lineage_checks(
    tmp_path, problem, error
):
    mount = tmp_path / "mount"
    source = mount / "source"
    source.mkdir(parents=True)
    image = source / "sample.png"
    Image.new("RGB", (2, 2), "red").save(image)
    output = mount / "output"
    output.mkdir()
    media = image
    if problem == "other_source":
        media = mount / "unrelated.png"
        Image.new("RGB", (2, 2), "blue").save(media)
    elif problem == "symlink":
        media = mount / "link.png"
        media.symlink_to(image)
    elif problem == "outside":
        media = tmp_path / "outside.png"
        Image.new("RGB", (2, 2), "blue").save(media)
    row = {"media": [str(media)], "prompt": "Inspect", "answer": "Defect"}
    rows = [row, row] if problem == "duplicate" else [row]
    (output / "train_messages.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows)
    )
    (output / "val_messages.jsonl").write_text("")
    result = subprocess.run(
        [
            sys.executable,
            str(VERIFIER),
            "--source-batch",
            str(source),
            "--output-dir",
            str(output),
            "--mount-root",
            str(mount),
            "--train-fields",
            json.dumps(
                {
                    "image_field": "media",
                    "user_prompt_field": "prompt",
                    "assistant_response_field": "answer",
                }
            ),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if error:
        assert result.returncode != 0
        assert error in result.stderr
        assert not (output / "verification.json").exists()
        return
    assert result.returncode == 0, result.stderr
    receipt = json.loads((output / "verification.json").read_text())
    assert receipt["train_rows"] == 1
    assert receipt["val_rows"] == 0


def test_message_reader_uses_its_configured_column_and_still_requires_messages(
    tmp_path,
):
    read = run_path(str(VERIFIER))["read_training_row"]
    row = {
        "dialogue": [
            {"role": "user", "content": "Inspect"},
            {"role": "assistant", "content": "Defect"},
        ]
    }
    assert read(
        row, tmp_path, None, lambda path: path.name, {"messages_field": "dialogue"}
    )
    with pytest.raises(ValueError, match="Missing messages"):
        read(row, tmp_path, None, lambda path: path.name, {})
