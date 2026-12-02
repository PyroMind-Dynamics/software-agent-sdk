from __future__ import annotations

import hashlib
import secrets
from collections.abc import Awaitable, Callable
from pathlib import PurePosixPath

from pydantic import ConfigDict, Field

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


def verify_case_html(
    html: str | None, artifact: InputHtmlArtifact, case_id: str
) -> None:
    if not html or hashlib.sha256(html.encode()).hexdigest() != artifact.sha256:
        raise ValueError(f"Missing or changed case evidence: {case_id}")


class ScoredCase(ContractModel):
    case_id: str
    html_artifact: InputHtmlArtifact
    overall_score: float = Field(ge=0, le=1, allow_inf_nan=False)
    criteria: tuple[ReviewField, ...] = Field(min_length=1)


class ScoredBatch(ContractModel):
    # Producers may attach provenance such as judge version and sample digest.
    model_config = ConfigDict(extra="ignore")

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
    request: StartRewardReview,
    read: Callable[[str], Awaitable[str | None]],
    *,
    allow_incomplete: bool = False,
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
            if allow_incomplete:
                return {}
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


def combined_reward_review(
    cases: UserInputRequest, confirmation: UserInputRequest
) -> UserInputRequest:
    action = confirmation.questions[0]
    ids = {q.id for q in cases.questions}
    action_id = action.id
    while action_id in ids:
        action_id += "_"
    action = action.model_copy(
        update={
            "id": action_id,
            "submit_if_all": "correct",
            "options": (
                UserInputOption(id=APPROVE_REWARD, label="确认并冻结此版 Reward"),
                UserInputOption(id="revise", label="提交反馈"),
            ),
        }
    )
    assert confirmation.presentation
    presentation = confirmation.presentation.model_copy(
        update={"title": "逐条复核 Reward 评分"}
    )
    return UserInputRequest(
        questions=(*cases.questions, action), presentation=presentation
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
