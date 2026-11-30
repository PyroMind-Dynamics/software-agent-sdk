import base64
import io
import json
import runpy
from pathlib import Path

import pytest


TEMPLATE = (
    Path(__file__).resolve().parents[2]
    / ".agents/skills/rubric-elicitation/references/visual_reward.py"
)


def test_visual_judge_request_and_train_eval_consume_same_evidence(
    tmp_path, monkeypatch
):
    script = tmp_path / "reward.py"
    script.write_bytes(TEMPLATE.read_bytes())
    (tmp_path / "task_prompt.md").write_text("Locate the marked dimension")
    (tmp_path / "rubric.json").write_text(
        json.dumps({"items": [{"criterion": "diameter"}]})
    )
    (tmp_path / "calibration.json").write_text(
        json.dumps(
            [
                {"judge_model": "test-vision"},
                {"case_id": "other", "feedback": "Preserve Ø"},
            ]
        )
    )
    image = tmp_path / "input.png"
    image.write_bytes(
        base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jGQAAAABJRU5ErkJggg=="
        )
    )
    monkeypatch.setenv("DF_MODEL_NAME", "test-vision")
    monkeypatch.setenv("DF_API_URL", "http://localhost/v1")
    verdict = "partial"
    requests = []

    def judge(request, *, timeout):
        body = json.loads(request.data)
        requests.append(body)
        parts = body["messages"][1]["content"]
        assert (
            base64.b64decode(parts[0]["image_url"]["url"].split(",")[1])
            == image.read_bytes()
        )
        instructions = json.loads(parts[1]["text"])
        assert instructions["confirmed_examples"][0]["case_id"] == "other"
        assert instructions["criteria_in_order"][0]["options"] == [
            "fail",
            "partial",
            "pass",
        ]
        assert instructions["prediction"] == "7 mm"
        assert "reference_answer" not in instructions
        content = json.dumps(
            {
                "judgments": [
                    {
                        "criterion": "diameter",
                        "level": verdict,
                        "reason": "diameter symbol missing",
                    }
                ]
            }
        )
        return io.BytesIO(
            json.dumps({"choices": [{"message": {"content": content}}]}).encode()
        )

    monkeypatch.setattr("urllib.request.urlopen", judge)
    reward = runpy.run_path(str(script))
    case = reward["parse_record"](
        {"images": [str(image)], "reference_answer": "never send"}
    )
    assert reward["score_case"](case, "7 mm")["overall_score"] == 0.5
    assert reward["studio_reward"](["7 mm"], images=[[str(image)]]) == [0.5]
    assert requests[0] == requests[1]
    verdict = "insufficient"
    with pytest.raises(ValueError, match="judgment"):
        reward["score_case"](case, "7 mm")
    monkeypatch.setenv("DF_MODEL_NAME", "different")
    with pytest.raises(ValueError, match="reviewed model"):
        reward["score_case"](case, "7 mm")
