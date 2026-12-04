import json
import subprocess
import sys
from pathlib import Path
from runpy import run_path

import pytest
from PIL import Image

from pyromind_common.platform.preparation import _verify_local_train_splits


VERIFIER = (
    Path(__file__).resolve().parents[2]
    / ".agents/skills/data-processing/scripts/preparation/verify_training_splits.py"
)


@pytest.mark.parametrize(
    ("problem", "error"),
    [
        (None, None),
        ("filtered", None),
        ("missing_optional_val", None),
        ("fixed_filtered", None),
        ("fixed_overlap", "Fixed validation overlaps with this batch"),
        ("empty", "Empty training split"),
        ("duplicate", "Sample duplicated"),
        ("split_overlap", "Sample duplicated"),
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
    if problem in {"filtered", "fixed_filtered"}:
        Image.new("RGB", (2, 2), "green").save(source / "unconsumed.png")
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
    rows = [] if problem == "empty" else [row, row] if problem == "duplicate" else [row]
    (output / "train_messages.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in rows)
    )
    validation = (
        {**row, "media": [str(source / "unconsumed.png")]}
        if problem == "fixed_filtered"
        else row
    )
    val_path = output / "val_messages.jsonl"
    if problem != "missing_optional_val":
        val_path.write_text(
            json.dumps(validation) + "\n"
            if problem in {"split_overlap", "fixed_filtered", "fixed_overlap"}
            else ""
        )
    fields = {
        "image_field": "media",
        "user_prompt_field": "prompt",
        "assistant_response_field": "answer",
    }
    fixed_args = []
    if problem in {"fixed_filtered", "fixed_overlap"}:
        fixed_path = mount / "fixed.jsonl"
        fixed_path.write_bytes(val_path.read_bytes())
        fixed_args = ["--fixed-validation", str(fixed_path)]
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
            json.dumps(fields),
            *fixed_args,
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
    assert receipt["val_rows"] == (1 if problem == "fixed_filtered" else 0)
    if problem in {None, "missing_optional_val"}:
        _verify_local_train_splits(output, uses_validation=False, fields=fields)
        with pytest.raises(ValueError, match="val_messages.jsonl must be nonempty"):
            _verify_local_train_splits(output, uses_validation=True, fields=fields)
    if problem == "filtered":
        assert (
            "PYROMIND_DATASET_COUNTS source=2 retained=1 train=1 val=0 unconsumed=1"
            in result.stderr
        )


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
