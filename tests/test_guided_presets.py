"""Exercise the production preset producer instead of assuming a pre-seeded demo."""
import json
from unittest.mock import patch

import pytest

from models import AssignmentThinkingPreset, ThinkingSession, User, db
from services.thinking_preset import apply_generated_preset, student_status
from tests.test_guided_completion import LOGIN, REFERENCE, SharedLLMClient, guided, through_review
from utils.async_tasks import AsyncTaskManager
from utils.thinking_ai import generate_preset

STEP = dict(step_id=1, type="fill_blank", question="循环的上界条件", correct_answer="i<=3")


def generated():
    replies = [REFERENCE, json.dumps({"key_steps": ["循环边界"], "guided_questions": ["循环何时结束？"]}),
               json.dumps([STEP])]
    with patch.object(SharedLLMClient, "is_available", return_value=True), patch.object(
        SharedLLMClient, "chat", side_effect=replies,
    ) as chat:
        result = generate_preset("求和", "从1到3")
        prompt = chat.call_args_list[-1].args[0][1]["content"]
        assert json.loads(prompt.split("期望输出：")[1].split("## 题目信息")[0])[0]["step_id"] == 1
        return result


@pytest.mark.parametrize("steps", [
    [], None, [STEP, STEP], [dict(STEP, type="unknown")], [dict(STEP, step_id="x")],
    [dict(STEP, correct_answer="")], [dict(STEP, type="choice", options=["a", "b"])],
])
def test_incomplete_sets_cannot_replace_valid_preset(steps):
    p = AssignmentThinkingPreset()
    result = generated()
    apply_generated_preset(p, result)
    with pytest.raises(ValueError):
        apply_generated_preset(p, dict(result, quiz_steps=steps, reference_code="changed"))
    assert p.reference_code == REFERENCE and student_status(p) == "ready"


def test_generated_preset_survives_worker_failure_and_finishes(guided):
    app, aid = guided
    worker = AsyncTaskManager()
    worker.app = app
    task = dict(type="generate_thinking_preset", data={"assignment_id": aid, "force": True})
    result = generated()
    with patch("utils.thinking_ai.generate_preset", return_value=result):
        worker._handle_generate_preset(task)
    with patch("utils.thinking_ai.generate_preset", return_value=dict(result, key_steps=[])):
        with pytest.raises(ValueError):
            worker._handle_generate_preset(task)
        worker._mark_task_failed(task)
    with app.app_context():
        p = AssignmentThinkingPreset.query.one()
        assert p.status == "ready" and p.get_key_steps() == ["循环边界"]
        assert p.error_message and p.get_quiz_steps() == [STEP]
    post, _ = through_review(app, aid)
    assert post("stage3/fix_code", fixed_code=REFERENCE, request_id="finish").json["correct"]


def test_legacy_missing_targets_and_empty_quiz(guided):
    app, aid = guided
    client = app.test_client()
    client.post("/login", data=LOGIN)
    with app.app_context():
        p = AssignmentThinkingPreset.query.one()
        p.key_steps = "[]"
        assert p.get_key_steps() == ["循环什么时候停止？"]
        assert p.key_steps == "[]" and student_status(p) == "ready"
        p.quiz_steps = "[]"
        db.session.commit()
    assert client.get(f"/thinking/api/preset_status/{aid}").json["status"] == "failed"
    assert client.post("/thinking/api/start_session", json={"assignment_id": aid}).status_code == 503
    with app.app_context():
        assert not ThinkingSession.query.count()
        assert AssignmentThinkingPreset.query.one().status == "ready"


def test_teacher_retries_invalid_preset_and_protects_valid_data(guided):
    app, aid = guided
    client = app.test_client()
    with app.app_context():
        User.query.filter_by(student_id=LOGIN["username"]).one().usertype = "教师"
        p = AssignmentThinkingPreset.query.one()
        p.quiz_steps = "[]"
        db.session.commit()
    client.post("/login", data=LOGIN)
    page = client.get("/teacher")
    assert page.status_code == 200 and "重新生成学习数据" in page.get_data(as_text=True)
    path = f"/thinking/api/retry_preset/{aid}"
    with patch("utils.async_tasks.task_manager.is_running", True), patch(
        "utils.async_tasks.add_generate_preset_task", return_value=None,
    ):
        assert client.post(path).status_code == 503
    with app.app_context():
        assert AssignmentThinkingPreset.query.one().status == "failed"
    with patch("utils.async_tasks.task_manager.is_running", True), patch(
        "utils.async_tasks.add_generate_preset_task", return_value="queued",
    ):
        assert client.post(path, data={"from_teacher_list": "1"}).status_code == 302
    endpoint = "/thinking/api/generate_preset"
    with patch("routes.thinking.generate_preset", return_value=generated()):
        assert client.post(endpoint, json={"assignment_id": aid}).json["success"]
    with patch("routes.thinking.generate_preset", return_value={}):
        response = client.post(endpoint, json={"assignment_id": aid})
        assert not response.json["success"] and response.json["status"] == "ready"
    with app.app_context():
        assert AssignmentThinkingPreset.query.one().reference_code == REFERENCE


def test_choice_and_fill_from_generated_preset_hide_solutions(guided):
    app, aid = guided
    result = generated()
    result["quiz_steps"] = [
        dict(STEP, correct_answer="for(int i=1;i<=3;++i)", code_line="for(int i=1;i<=3;++i)",
             context_before="for(int i=1;", context_after=";++i)"),
        dict(step_id=2, type="choice", question="如何累加？", options=["sum+=i;", "sum=i;"],
             correct_answer="sum+=i;"),
    ]
    with app.app_context():
        apply_generated_preset(AssignmentThinkingPreset.query.one(), result)
        db.session.commit()
    client = app.test_client()
    client.post("/login", data=LOGIN)
    start = client.post("/thinking/api/start_session", json={"assignment_id": aid}).json
    preset = start["preset"]
    assert not {"blocks", "parts", "reference_code"} & preset.keys()
    assert "i<=3" not in json.dumps(preset)
    assert len(preset["quiz_steps"]) == 2
    def post(path, **data):
        return client.post("/thinking/api/" + path, json={"session_id": start["session_id"], **data}).json
    assert post("stage1/submit", description="【回答】：循环边界为3，累加时需要包含最后一个数。")["passed"]
    values = {"1": "i<=3", "2": "sum=i;"}
    assert post("stage2/verify", quiz_answers=values)["wrong_steps"] == ["2"]
    values["2"] = "sum+=i;"
    assert post("stage2/verify", quiz_answers=values, quiz_version=preset["quiz_version"])["passed"]
