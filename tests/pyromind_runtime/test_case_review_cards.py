import hashlib
import json
from typing import Any

import pytest

from pyromind_runtime.application.conversation_runtime import ConversationRuntime
from pyromind_runtime.application.reward_reviews import case_review_card
from pyromind_runtime.application.user_input_coordinator import (
    UserInputValidationError,
    validate_answers,
)
from pyromind_runtime.application.versions import Versions
from pyromind_runtime.domain.commands import InputResponseCommand
from pyromind_runtime.domain.context import RequestContext
from pyromind_runtime.domain.events import ProductEvent
from pyromind_runtime.domain.preparation import BaselineInputs, PreparationBaseline
from pyromind_runtime.domain.reward_bundle import START_REWARD_REVIEW
from pyromind_runtime.domain.user_input import PendingUserInput
from pyromind_runtime.infrastructure.file_artifact_snapshots import (
    FileArtifactSnapshots,
)
from pyromind_runtime.infrastructure.sqlite_version_store import SQLiteVersionStore
from pyromind_runtime.ports.harness import DelegatedRole, SessionSpec

from .fake_adapter import FakeAdapter
from .test_preparation import preparation_setup as preparation_setup


def test_four_independent_visual_judgments():
    ids = ["a", "b", "c", "d"]
    baseline = PreparationBaseline(
        predictions_sha256="1" * 64,
        run_id="init",
        sample_ids=tuple(ids),
        cluster="test",
        output_dir="/out",
        request=BaselineInputs(
            source_path="/source",
            dataset_path="/test.jsonl",
            dataset_sha256="a" * 64,
            model_path="base",
            task_prompt="read",
            dataset_mapping={},
        ),
    )
    data = dict(
        baseline_run_id="init",
        predictions_sha256="1" * 64,
        judge_model="visual-judge",
        sample_sha256="a" * 64,
        cases=[
            dict(
                case_id=i,
                overall_score=1,
                html_artifact=dict(path=f"public_data/{i}.html", sha256="2" * 64),
                criteria=[
                    dict(
                        id="value",
                        label="数值",
                        levels=["0", "1"],
                        machine_level="1",
                        reason="数值匹配",
                    )
                ],
            )
            for i in ids
        ],
    )
    raw = json.dumps(data)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    card = case_review_card(raw, digest, baseline).request
    assert card is not None
    pending = PendingUserInput(request_id="review", **card.model_dump())
    answers: list[dict[str, Any]] = [
        dict(question_id=i, option_id="correct") for i in ids
    ]
    answers[1]["option_id"] = "incorrect"

    def command():
        return InputResponseCommand.model_validate(
            dict(
                request_id="review",
                command_id="response",
                status="answered",
                answers=answers,
            )
        )

    with pytest.raises(UserInputValidationError):
        validate_answers(pending, command())
    answers[1]["corrections"] = [
        dict(field_id="value", expected_level="0", feedback="漏了直径符号")
    ]
    validate_answers(pending, command())
    assert (
        command().model_dump()["answers"][1]["corrections"][0]["feedback"]
        == "漏了直径符号"
    )
    with pytest.raises(ValueError, match="changed"):
        case_review_card(raw + " ", digest, baseline)


async def test_only_reviewed_candidate_can_be_frozen(preparation_setup, tmp_path):
    store, owner, policy = preparation_setup
    context = RequestContext(
        user_id=owner.user_id, profile_id=owner.profile_id, x_cluster="test"
    )
    scope = owner.conversation_id
    root = tmp_path / "conversations"
    adapter = FakeAdapter()
    adapter.capabilities = adapter.capabilities.model_copy(
        update={"user_input_reply": True}
    )
    runtime = ConversationRuntime(
        root,
        adapter,
        preparation_store=store,
        versions=Versions(
            SQLiteVersionStore(tmp_path / "versions.db"),
            FileArtifactSnapshots(tmp_path / "artifacts"),
        ),
    )
    try:
        await runtime.create_conversation(
            SessionSpec(
                conversation_id=scope,
                user_id=owner.user_id,
                profile_id=owner.profile_id,
                workspace_root=str(root / scope),
                preparation_policy=policy,
                user_input_enabled=True,
                delegated_roles=(DelegatedRole(name="eval"),),
                tool_allowlist=("review_reward_cases",),
            ),
            context,
        )
        await runtime._ensure_active(scope, context)
        baseline = PreparationBaseline(
            predictions_sha256="1" * 64,
            run_id="init",
            sample_ids=("a",),
            status="completed",
            cluster="test",
            output_dir="/out",
            request=BaselineInputs(
                source_path="/source",
                dataset_path="/test.jsonl",
                dataset_sha256="a" * 64,
                model_path="base",
                task_prompt="read",
                dataset_mapping={},
            ),
        )
        current = store.get(owner)
        store.save(
            owner, current.model_copy(update={"baseline": baseline}), current.revision
        )
        prefix = "public_data/rubric_work"
        directory = root / scope / prefix / "candidate"
        directory.mkdir(parents=True)
        files = {
            "task_prompt.md": "read",
            "reward.py": (
                "def studio_reward(completions, **kwargs): return []\n"
                "def parse_record(row): return row\n"
                "def score_case(case,response): return 1.0"
            ),
            "rubric.json": json.dumps(
                {"items": [{"criterion": "value"}], "aggregation": "mean"}
            ),
            "calibration_review.json": json.dumps(
                [
                    {
                        "case_id": "a",
                        "predictions_sha256": "1" * 64,
                        "score": 1,
                        "summary": "数值",
                    }
                ]
            ),
        }
        for name, content in files.items():
            (directory / name).write_text(content)
        html = "<!doctype html><p>preview</p>"
        (directory.parent / "a.html").write_text(html)
        case = {
            "case_id": "a",
            "overall_score": 1,
            "criteria": [
                dict(
                    id="value",
                    label="数值",
                    levels=["0", "1"],
                    machine_level="1",
                    reason="匹配",
                )
            ],
            "html_artifact": {
                "path": prefix + "/a.html",
                "sha256": hashlib.sha256(html.encode()).hexdigest(),
            },
        }

        def batch():
            raw = json.dumps(
                dict(baseline_run_id="init", predictions_sha256="1" * 64, cases=[case])
            )
            (directory.parent / "batch.json").write_text(raw)
            return dict(
                batch_path=prefix + "/batch.json",
                batch_sha256=hashlib.sha256(raw.encode()).hexdigest(),
                candidate_directory="candidate",
                judge_kind="code",
            )

        freeze = dict(
            candidate_directory="candidate", judge_kind="code", requirements="Python"
        )

        async def review(tool, args, request_id):
            return await runtime.preparation_review(
                scope, tool, args, request_id, context
            )

        with pytest.raises(PermissionError, match="not enabled"):
            await review(START_REWARD_REVIEW, freeze, "freeze")
        calibration_path = directory / "calibration_review.json"
        calibration_path.unlink()
        initial = await review("review_reward_cases", batch(), "initial")
        assert initial.request and initial.request.presentation
        assert [q.id for q in initial.request.questions] == ["a"]
        assert initial.request.questions[0].evidence
        assert not initial.accepted_result
        assert store.get(owner).reward_review is None
        calibration_path.write_text(files["calibration_review.json"])
        product = runtime._store(scope)
        for request_id, verdict in (("r1", "incorrect"), ("r2", "correct")):
            card = await review("review_reward_cases", batch(), request_id)
            assert card.request is not None
            if request_id == "r2":
                assert card.request.questions[0].previous_score == 1
                assert card.request.questions[0].review_fields[0].previous_level == "1"
            product.append(
                ProductEvent(
                    event_id=request_id,
                    conversation_id=scope,
                    type="input.requested",
                    payload={
                        "request_id": request_id,
                        **card.request.model_dump(mode="json"),
                    },
                )
            )
            assert (
                await runtime.read_input_html(scope, request_id, context, "a") == html
            )
            with pytest.raises(FileNotFoundError):
                await runtime.read_input_html(scope, request_id, context, "other")
            answers: list[dict[str, Any]] = [dict(question_id="a", option_id=verdict)]
            if verdict == "incorrect":
                answers[0]["corrections"] = [
                    dict(field_id="value", expected_level="0", feedback="漏读 Ø")
                ]
            action = card.request.questions[-1]
            assert action.submit_if_all == "correct"
            answers.append(
                dict(
                    question_id=action.id,
                    option_id="approve" if verdict == "correct" else "revise",
                )
            )
            if verdict == "incorrect":
                with pytest.raises(UserInputValidationError):
                    await runtime.submit_command(
                        scope,
                        InputResponseCommand.model_validate(
                            dict(
                                request_id=request_id,
                                command_id="mixed-approve",
                                status="answered",
                                answers=[
                                    answers[0],
                                    dict(question_id=action.id, option_id="approve"),
                                ],
                            )
                        ),
                        context,
                    )
            if verdict == "correct":
                (directory / "reward.py").write_text(files["reward.py"] + "\n# revised")
                with pytest.raises(ValueError, match="different scored batch"):
                    await review("review_reward_cases", batch(), request_id)
            await runtime.submit_command(
                scope,
                InputResponseCommand.model_validate(
                    dict(
                        request_id=request_id,
                        command_id=request_id + "-answer",
                        status="answered",
                        answers=answers,
                    )
                ),
                context,
            )
            if verdict == "incorrect":
                assert store.get(owner).approved_reward is None
                case["criteria"][0].update(machine_level="0", reason="漏读 Ø")
                case["overall_score"] = 0
                with pytest.raises(ValueError, match="reviewed scores"):
                    await review("review_reward_cases", batch(), "mismatched")
                record = json.loads(files["calibration_review.json"])
                record[0]["score"] = 0
                (directory / "calibration_review.json").write_text(json.dumps(record))
        assert store.get(owner).case_review.previous_request_ids == ("initial", "r1")
        approved = store.get(owner).approved_reward
        assert approved and approved.approval_result() == card.accepted_result
        assert product.load_snapshot().pending_inputs == ()
    finally:
        await runtime.close()


def test_review_evidence_accepts_task_specific_html_and_rejects_changed_content():
    from pyromind_runtime.application.reward_reviews import verify_case_html
    from pyromind_runtime.domain.user_input import InputHtmlArtifact

    def artifact(html):
        return InputHtmlArtifact(
            path="public_data/case.html",
            sha256=hashlib.sha256(html.encode()).hexdigest(),
        )

    text = "<table><tr><td>输入文本</td><td>预测结果</td></tr></table>"
    verify_case_html(text, artifact(text), "case")
    image = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lE"
        "QVR42mP8/x8AAwMCAO+jGQAAAABJRU5ErkJggg=="
    )
    html = f'<img src="data:image/png;base64,{image}">'
    verify_case_html(html, artifact(html), "case")
    with pytest.raises(ValueError, match="changed"):
        verify_case_html(html + " ", artifact(html), "case")
