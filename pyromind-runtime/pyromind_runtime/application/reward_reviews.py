from __future__ import annotations

import base64
import binascii
import hashlib
import secrets
from collections.abc import Awaitable, Callable
from html.parser import HTMLParser
from pathlib import PurePosixPath

from pydantic import Field

from pyromind_runtime.domain.base import ContractModel
from pyromind_runtime.domain.content import TextContent
from pyromind_runtime.domain.preparation import PreparationBaseline
from pyromind_runtime.domain.reward_bundle import (
    APPROVE_REWARD,
    MAX_REWARD_FILE_BYTES,
    REWARD_QUESTION_ID,
    REWARD_WORKDIR,
    RewardBundle,
    RewardManifest,
    Rubric,
    StartRewardReview,
    freeze_reward_files,
)
from pyromind_runtime.domain.user_input import (
    InputHtmlArtifact,
    PreparedUserInput,
    ReviewField,
    UserInputOption,
    UserInputPresentation,
    UserInputQuestion,
    UserInputRequest,
)
from pyromind_runtime.domain.versions import SnapshotSource, fingerprint


class _EvidenceImages(HTMLParser):
    """Inspect only images the user-input renderer can actually show."""

    found = False

    def handle_starttag(self, tag, attrs):
        if tag != "img" or self.found:
            return
        src = dict(attrs).get("src") or ""
        prefix, _, payload = src.partition(",")
        if not prefix.startswith("data:image/") or not prefix.endswith(";base64"):
            return
        try:
            raw = base64.b64decode(payload, validate=True)
        except (ValueError, binascii.Error):
            return
        self.found = raw.startswith(
            (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a")
        ) or (raw.startswith(b"RIFF") and raw[8:12] == b"WEBP")


def verify_case_html(
    html: str | None, artifact: InputHtmlArtifact, case_id: str, visual: bool
) -> None:
    if not html or hashlib.sha256(html.encode()).hexdigest() != artifact.sha256:
        raise ValueError(f"Missing or changed case evidence: {case_id}")
    if visual:
        images = _EvidenceImages()
        images.feed(html)
        images.close()
        if not images.found:
            raise ValueError(f"Visual case {case_id} requires an embedded input image")


class ScoredCase(ContractModel):
    case_id: str
    html_artifact: InputHtmlArtifact
    overall_score: float = Field(ge=0, le=1, allow_inf_nan=False)
    criteria: tuple[ReviewField, ...] = Field(min_length=1)


class ScoredBatch(ContractModel):
    baseline_run_id: str
    predictions_sha256: str
    cases: tuple[ScoredCase, ...] = Field(min_length=1, max_length=12)


def case_review_card(
    raw: str,
    digest: str,
    baseline: PreparationBaseline,
    prior: UserInputRequest | None = None,
) -> PreparedUserInput:
    if hashlib.sha256(raw.encode()).hexdigest() != digest:
        raise ValueError("Scored batch changed")
    batch = ScoredBatch.model_validate_json(raw)
    if (
        batch.predictions_sha256 != baseline.predictions_sha256
        or batch.baseline_run_id != baseline.run_id
    ):
        raise ValueError("Scored batch must reference this baseline")
    questions = []
    previous = {q.id: q for q in prior.questions} if prior else {}
    for case in batch.cases:
        if (
            case.case_id not in baseline.sample_ids
            or len({field.id for field in case.criteria}) != len(case.criteria)
            or any(field.machine_level not in field.levels for field in case.criteria)
        ):
            raise ValueError("Unknown baseline case or invalid criteria")
        old = previous.get(case.case_id)
        levels = (
            {field.id: field.machine_level for field in old.review_fields}
            if old
            else {}
        )
        fields = tuple(
            f.model_copy(update={"previous_level": levels.get(f.id)})
            for f in case.criteria
        )
        questions.append(
            UserInputQuestion(
                id=case.case_id,
                prompt=f"{case.case_id} · 这条样本的 Reward 评分判得对吗？",
                evidence=case.html_artifact,
                overall_score=case.overall_score,
                review_fields=fields,
                previous_score=old.overall_score if old else None,
                review_revision=digest,
                options=(
                    UserInputOption(id="correct", label="正确"),
                    UserInputOption(id="incorrect", label="错误"),
                    UserInputOption(id="needs_evidence", label="证据不足，待补"),
                ),
            )
        )
    return PreparedUserInput(request=UserInputRequest(questions=tuple(questions)))


async def load_reward_candidate(
    request: StartRewardReview, read: Callable[[str], Awaitable[str | None]]
) -> dict[str, str]:
    directory = PurePosixPath(request.candidate_directory)
    if (
        directory.is_absolute()
        or ".." in directory.parts
        or "\\" in request.candidate_directory
        or len(request.candidate_directory) > 256
        or "\x00" in request.candidate_directory
    ):
        raise ValueError("candidate must be a directory inside the rubric workspace")
    names = ["task_prompt.md", "rubric.json", "reward.py", "calibration_review.json"]
    if request.judge_kind != "code":
        names.append("calibration.json")
    files = {}
    for name in names:
        text = await read(str(PurePosixPath(REWARD_WORKDIR) / directory / name))
        if text is None:
            raise ValueError(f"Reward candidate is missing {name}")
        if len(text.encode("utf-8")) > MAX_REWARD_FILE_BYTES:
            raise ValueError(f"Reward candidate file exceeds 64 KiB: {name}")
        files[name] = text
    return files


def reward_confirmation(
    manifest: RewardManifest, rubric: Rubric, task_prompt: str, manifest_digest: str
) -> UserInputRequest:
    items = "\n".join(
        f"- {item.criterion} (权重 {item.weight:g}"
        f"{'，硬约束' if item.hard_constraint else ''})"
        for item in rubric.items
    )
    evidence = "\n".join(
        f"- {case.case_id} · {case.score:g} · {case.summary}"
        for case in manifest.calibration
    )
    return UserInputRequest(
        presentation=UserInputPresentation(
            title="确认并冻结 Reward 包",
            content=(
                TextContent(text=f"### 任务描述\n\n{task_prompt}"),
                TextContent(
                    text=f"### Checklist\n\n{items}\n\n"
                    f"**聚合方式**\n\n{rubric.aggregation}"
                ),
                TextContent(
                    text=f"### 校准依据\n\n{evidence}\n\n"
                    f"评分类型 `{manifest.judge_kind}`\n\n"
                    f"运行要求 {manifest.requirements}\n\n"
                    f"版本 `{manifest_digest}`"
                ),
            ),
        ),
        questions=(
            UserInputQuestion(
                id=REWARD_QUESTION_ID,
                prompt="Project 创建后将固定使用这版评分标准。确认这份 Reward 包吗？",
                options=(
                    UserInputOption(id=APPROVE_REWARD, label="确认并冻结"),
                    UserInputOption(id="revise", label="继续修改"),
                ),
            ),
        ),
    )


def prepare_reward_snapshot(
    request: StartRewardReview, files: dict[str, str]
) -> tuple[SnapshotSource, str, UserInputRequest]:
    frozen, manifest, rubric, prompt = freeze_reward_files(request, files)
    digest = hashlib.sha256(frozen["manifest.json"].encode("utf-8")).hexdigest()
    return (
        SnapshotSource(files=frozen),
        digest,
        reward_confirmation(manifest, rubric, prompt, digest),
    )


def reward_target(conversation_id: str, cluster: str, digest: str) -> str:
    return (
        f"/.pyromind-agent/{conversation_id}/prepared/{fingerprint([cluster, digest])}"
    )


def new_approval_id() -> str:
    return "reward-" + secrets.token_hex(16)


def same_reward(bundle: RewardBundle | None, cluster: str, digest: str) -> bool:
    return (
        bundle is not None
        and bundle.cluster == cluster
        and bundle.manifest_digest == digest
    )
