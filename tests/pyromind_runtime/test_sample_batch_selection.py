import subprocess
from pathlib import Path

import pytest

from pyromind_common.platform.sample_batch import (
    sample_batch_command,
    sampled_source_path,
)


def _select(mount: Path, source: str, *, offset: int = 0, limit: int = 1) -> str:
    target = "/project-batches/request"
    result = subprocess.run(
        sample_batch_command(str(mount), source, target, offset, limit),
        capture_output=True,
        text=True,
        check=True,
        timeout=15,
    )
    return sampled_source_path(
        result.stdout,
        source_path="/workspace" + source,
        output_root="/workspace" + target,
    )


def test_directory_samples_keep_complete_groups_and_names(tmp_path: Path) -> None:
    source = tmp_path / "samples"
    source.mkdir()
    (source / "01.txt").write_bytes(b"first")
    (source / "02").mkdir()
    (source / "02" / "payload.bin").write_bytes(b"opaque")
    (source / "03.txt").write_bytes(b"third")
    (source / ".metadata").write_bytes(b"ignored")

    assert _select(tmp_path, "/samples", offset=1, limit=2).endswith("/data")
    result = tmp_path / "project-batches" / "request" / "data"
    assert sorted(p.name for p in result.iterdir()) == ["02", "03.txt"]
    assert (result / "02" / "payload.bin").read_bytes() == b"opaque"

    (source / "03.txt").write_bytes(b"changed")
    _select(tmp_path, "/samples", offset=1, limit=2)
    assert (result / "03.txt").read_bytes() == b"third"
    with pytest.raises(ValueError, match="已关联其他采集范围"):
        _select(tmp_path, "/samples", offset=0, limit=1)


def test_jsonl_preserves_original_rows_and_filename(tmp_path: Path) -> None:
    src = tmp_path / "observations.jsonl"
    src.write_bytes(b'{"id":1}\n\n{"id":2}\n{"id":3}\n')
    assert _select(tmp_path, "/observations.jsonl", offset=1, limit=2).endswith(
        "/data/observations.jsonl"
    )
    selected = tmp_path / "project-batches" / "request" / "data" / src.name
    assert selected.read_bytes() == b'{"id":2}\n{"id":3}\n'


@pytest.mark.parametrize(
    ("limit", "link", "message"), [(2, False, "样本不足"), (1, True, "链接")]
)
def test_invalid_range_or_link_never_commits_a_batch(
    tmp_path: Path, limit: int, link: bool, message: str
) -> None:
    src = tmp_path / "samples"
    src.mkdir()
    outside = tmp_path / "other"
    outside.write_bytes(b"content")
    if link:
        (src / "item").symlink_to(outside)
    else:
        (src / "item").write_bytes(b"content")
    with pytest.raises(ValueError, match=message):
        _select(tmp_path, "/samples", limit=limit)
    assert not (tmp_path / "project-batches" / "request").exists()
