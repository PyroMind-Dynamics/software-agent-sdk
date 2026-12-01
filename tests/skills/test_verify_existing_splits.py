import json
import subprocess
import sys
from pathlib import Path

import pytest


VERIFIER = (
    Path(__file__).resolve().parents[2]
    / ".agents/skills/data-processing/scripts/preparation/verify_training_splits.py"
)


@pytest.mark.parametrize("problem", [None, "overlap", "missing"])
def test_verify_existing_splits_reads_relative_media_in_place(tmp_path, problem):
    command = [
        sys.executable,
        "-S",
        str(VERIFIER),
        "existing-splits",
        "--mount-root",
        str(tmp_path),
    ]
    originals = {}
    for split in ("train", "val", "test"):
        directory = tmp_path / split
        directory.mkdir()
        image = directory / "sample.jpg"
        if not (split == "test" and problem == "missing"):
            content = "train" if split == "test" and problem == "overlap" else split
            image.write_bytes(content.encode())
        manifest = directory / "messages.jsonl"
        manifest.write_text(
            json.dumps({"images": ["sample.jpg"], "user_prompt": "Choose", "gt": "A"})
            + "\n"
        )
        originals[manifest] = manifest.read_bytes()
        command.extend([f"--{split}", str(manifest)])

    result = subprocess.run(command, capture_output=True, text=True, check=False)

    assert all(path.read_bytes() == content for path, content in originals.items())
    if problem is not None:
        assert result.returncode == 1
        assert "test (messages.jsonl) row 1" in result.stderr
        if problem == "overlap":
            assert "also appears in train" in result.stderr
        else:
            assert "sample.jpg" in result.stderr
        return

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert report["schema_version"] == 1
    assert {split: row["n_records"] for split, row in report["splits"].items()} == {
        "train": 1,
        "val": 1,
        "test": 1,
    }
