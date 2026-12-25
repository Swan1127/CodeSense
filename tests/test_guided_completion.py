"""Real guided routes, storage and client. No debug jumps or injected pass records."""
import json
import os
from threading import Thread
from unittest.mock import patch

import pytest

from models import (
    AIChatTurn, Assignment, AssignmentThinkingPreset, LearningAttempt, LearningStageInterval,
    Submission, ThinkingSession, ThinkingStageLog, User, db,
)
from services.llm_client import SharedLLMClient
from tests.demo_test_utils import create_test_app, destroy_test_app
from utils.agents.memory import MemoryStore, SqlAlchemyEventStore


REFERENCE = "int main() { int sum=0; for(int i=1; i<=3; ++i) sum+=i; return 0; }"
EXPLANATION = "因为循环边界是 3，所以 i 从 1 循环到 3，包含最后一项才能得到正确的和。"
LOGIN = {"username": "guided-student", "password": "test-password"}


@pytest.fixture
def guided(monkeypatch):
    monkeypatch.setenv("STAGE3_AGENT_FRAMEWORK", "native")
    monkeypatch.setattr(SharedLLMClient, "is_available", lambda self: False)
    app = create_test_app()
    with app.app_context():
        student = User(student_id=LOGIN["username"], username=LOGIN["username"], usertype="学生")
        student.password = LOGIN["password"]
        assignment = Assignment(title="循环求和", description="计算 1 到 3 的和", creator_id=student.student_id)
        preset = AssignmentThinkingPreset(
            assignment=assignment, status="ready", reference_code=REFERENCE,
            algorithm_summary="用循环计算累加和。", key_steps=json.dumps(["循环边界"]),
            difficulty_config=json.dumps({"guided_questions": ["循环什么时候停止？"]}),
            quiz_steps=json.dumps([{
                "step_id": 1, "type": "fill", "question": "循环的上界条件",
                "correct_answer": "i<=3", "context_before": "for(int i=1;", "context_after": ";++i) sum+=i;",
            }]),
        )
        db.session.add_all([student, assignment, preset])
        db.session.commit()
        aid = assignment.id
    try:
        yield app, aid
    finally:
        destroy_test_app(app)


def through_review(app, aid):
    client = app.test_client()
    client.post("/login", data=LOGIN)

    def post(path, **kwargs):
        return client.post("/thinking/api/" + path, json={"session_id": sid, **kwargs})

    sid = client.post("/thinking/api/start_session", json={"assignment_id": aid}).json["session_id"]
    assert post("stage1/submit", description="【回答】：" + EXPLANATION).json["passed"]
    assert post("stage1/submit", description="【回答】：" + EXPLANATION).status_code == 409
    assert post("stage2/verify", quiz_answers={"1": "i<=3"}).json["passed"]
    assert post("stage2/verify", quiz_answers={"1": "i<=3"}).status_code == 409
    assert post("complete_session").status_code == 409
    assert not post("stage3/write_code").json["success"]
    post("stage3/forum/message", message="请小明先问我。", target_role="student_agent")
    result = post("stage3/forum/message", message=EXPLANATION, target_role="student_agent").json
    assert result["primary"]["buggy_code"] != REFERENCE
    assert result["forum_state"]["coverage_summary"]["coverage_score"] == 1
    return post, sid


def check_results(app, sid):
    with app.app_context():
        ts = db.session.get(ThinkingSession, sid)
        assert ts.status == "completed" and ts.completed_at and ts.current_stage == 3
        assert ts.stage2_completed and ts.stage3_completed
        assert ts.stage1_score >= 50 and EXPLANATION in ts.stage1_description
        assert json.loads(ts.stage2_block_order) == {"1": "i<=3"}
        logs = ThinkingStageLog.query.filter_by(session_id=sid)
        passes = logs.filter_by(event_type="stage_pass").order_by(ThinkingStageLog.stage).all()
        assert [row.stage for row in passes] == [1, 2, 3]
        assert passes[-1].get_metadata()["validated"] is True
        assert logs.filter_by(event_type="verify_attempt").one().get_metadata()["annotation_revision_id"]
        state = MemoryStore(SqlAlchemyEventStore()).load(sid).state
        assert state.learning_evidence[0]["evidence"] == EXPLANATION
        assert state.code_review_status == "passed" and state.status == "complete"
        turn = AIChatTurn.query.filter_by(channel="feynman_fix", status="completed").one()
        assert turn.code_version.source_code == REFERENCE and turn.response
        assert turn.attempt_id == ts.attempt_id
        assert LearningAttempt.query.one().closed_at is None  # coding uses the same attempt
        assert not LearningStageInterval.query.filter_by(attempt_id=ts.attempt_id, ended_at=None).count()
        assert not Submission.query.count()


def test_fix_failure_recovery_and_replayed_completion(guided):
    app, aid = guided
    post, sid = through_review(app, aid)
    with patch("utils.thinking_ai.evaluate_feynman_code_fix", side_effect=TimeoutError):
        failure = post("stage3/fix_code", fixed_code="return 42;", request_id="timeout").json
    assert not failure["success"] and failure["error_code"] == "FIX_EVALUATION_FAILED"
    assert failure["session_lifecycle"]["persisted_status"] == "in_progress"
    with app.app_context():
        assert AIChatTurn.query.filter_by(request_id="timeout").one().status == "failed"
    args = dict(fixed_code=REFERENCE, request_id="fix", total_time_seconds=47)
    result = post("stage3/fix_code", **args).json
    assert result["correct"] and result["session_lifecycle"]["progress_percent"] == 100
    assert result["user_goal"]["status"] == "complete"
    assert post("stage3/fix_code", **args).json["correct"]
    assert post("stage3/fix_code", fixed_code="other", request_id="fix").status_code == 409
    for seconds in [1, 500]:
        confirmed = post("complete_session", total_time_seconds=seconds).json["session_lifecycle"]
        assert confirmed["elapsed_seconds"] == 47 and confirmed["completed_at"] == result["session_lifecycle"]["completed_at"]
    restored = post("start_session", assignment_id=aid).json
    assert restored["session_id"] == sid and restored["session_lifecycle"]["status"] == "completed"
    check_results(app, sid)


@pytest.mark.parametrize("drop_response", [False, True], ids=["normal", "lost_done"])
def test_guided_browser_recovery(guided, drop_response):
    """Optional real Chrome E2E, run with Playwright and a local Chrome installation."""
    playwright = pytest.importorskip("playwright.sync_api")
    from werkzeug.serving import make_server

    app, aid = guided
    server = make_server("127.0.0.1", 0, app, threaded=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    try:
        with playwright.sync_playwright() as pw:
            browser = pw.chromium.launch(channel=os.getenv("GUIDED_BROWSER_CHANNEL", "chrome"))
            page = browser.new_page(viewport={"width": 390, "height": 844} if drop_response else None)
            errors = []
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.set_default_timeout(10000)
            page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(base) else route.abort())
            page.request.post(base + "/login", form=LOGIN)
            page.goto(f"{base}/thinking/{aid}")
            page.locator("#stage-1.active .qa-answer-textarea").first.wait_for()
            for box in page.locator(".qa-answer-textarea").all():
                box.fill(EXPLANATION)
            page.locator("#stage1-submit").click()
            answer = page.locator("#stage-2.active .quiz-fill-input")
            answer.fill("i<=3")
            assert "for(int i=1;i<=3;++i) sum+=i;" in page.locator("#code-preview").text_content()
            page.reload()
            assert answer.input_value() == "i<=3"
            def verify(route):
                # Keep the response in flight while checking the visible form.
                assert answer.is_disabled()
                assert page.locator("#stage-2 .arena-btn-outline").is_disabled()
                route.continue_()
            page.route("**/thinking/api/stage2/verify", verify, times=1)
            page.locator("#stage-2 .arena-btn-success").click()
            page.locator("#stage-3.active #forum-target-student").click()
            page.locator("#forum-input").fill("请小明先问我。")
            page.locator("#forum-send").click()
            page.locator("#forum-input").fill(EXPLANATION)
            page.locator("#forum-send").click()
            fix = page.locator("#code-fix-input")
            fix.wait_for()
            assert fix.input_value() != REFERENCE
            fix.fill(REFERENCE)
            page.reload()
            assert fix.input_value() == REFERENCE
            button = page.locator("#code-review-section button")
            path = "**/thinking/api/stage3/fix_code"
            page.route(path, lambda route: route.abort(), times=1)
            button.click()
            page.locator("#fix-feedback", has_text="重试").wait_for()
            assert fix.input_value() == REFERENCE and button.is_enabled()
            assert not page.locator("#stage-4").is_visible()
            requests = []

            def deliver_final_response(route):
                requests.append(route.request)
                response = route.fetch()
                assert b'"correct":true' in response.body()
                if drop_response:
                    route.fulfill(response=response, body='data: {"type":"start"}\n\n')
                else:
                    route.fulfill(response=response)

            page.route(path, deliver_final_response)
            button.dblclick()
            page.locator("#stage-4.active").wait_for()
            if not drop_response:
                page.locator(".celebration-card button").click()
                assert not page.locator(".celebration-overlay").count()
            assert len(requests) == 1
            assert not fix.count() and not page.locator("#stage-3").is_visible()
            assert page.locator("#session-lifecycle-progress").get_attribute("aria-valuenow") == "100"
            page.reload()
            page.locator("#stage-4.active").wait_for()
            assert page.locator("#stage-4 a").is_visible()
            assert not page.locator("#right-panel").is_visible()
            assert not page.locator("#arena-mobile-tabs").is_visible()
            assert not errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    with app.app_context():
        sid = ThinkingSession.query.one().id
    check_results(app, sid)


def test_unavailable_evaluation_does_not_mislabel_student(guided):
    app, aid = guided
    client = app.test_client()
    client.post("/login", data=LOGIN)
    start = "/thinking/api/start_session"
    sid = client.post(start, json={"assignment_id": aid}).json["session_id"]
    data = {"session_id": sid, "description": "尚未完成算法说明"}
    with patch("routes.thinking.evaluate_description", return_value=(49, "继续补充")):
        assert not client.post("/thinking/api/stage1/submit", json=data).json["passed"]
    lifecycle = client.get(f"/thinking/api/session/{sid}/status").json["session"]
    assert lifecycle["progress_percent"] == 0 and lifecycle["stages"][0]["status"] == "current"
    data["description"] = "【回答】：" + EXPLANATION
    assert client.post("/thinking/api/stage1/submit", json=data).json["passed"]
    answers = {"1": "i<4"}
    failure = client.post("/thinking/api/stage2/verify", json={"session_id": sid, "quiz_answers": answers})
    assert not failure.json["success"]
    restored = client.post(start, json={"assignment_id": aid}).json
    assert restored["current_stage"] == 2 and restored["stage2_block_order"] == answers
    with app.app_context():
        assert not ThinkingStageLog.query.filter_by(session_id=sid, event_type="verify_fail").count()


def test_end_transaction_rollback_preserves_review_and_allows_retry(guided):
    app, aid = guided
    post, sid = through_review(app, aid)
    with patch("routes.thinking._record_demo_guided_submission", side_effect=RuntimeError("db failure")):
        response = post("stage3/fix_code", fixed_code=REFERENCE, request_id="commit-fails")
    assert response.status_code == 500
    with app.app_context():
        ts = db.session.get(ThinkingSession, sid)
        assert ts.status == "in_progress" and not ts.stage3_completed and not ts.completed_at
        assert not ThinkingStageLog.query.filter_by(session_id=sid, stage=3, event_type="stage_pass").count()
        assert MemoryStore(SqlAlchemyEventStore()).load(sid).state.code_review_status == "pending"
        assert AIChatTurn.query.filter_by(request_id="commit-fails").one().status == "failed"
    assert post("stage3/fix_code", fixed_code=REFERENCE, request_id="retry").json["correct"]
    check_results(app, sid)


def test_concurrent_submits_only_evaluate_once(guided):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from utils.agents import tools

    app, aid = guided
    post, sid = through_review(app, aid)
    second = app.test_client()
    second.post("/login", data=LOGIN)
    started, resume = Event(), Event()
    evaluator = tools._default_fix_evaluator

    def paused(context, code):
        started.set()
        assert resume.wait(10)
        return evaluator(context, code)

    with patch.object(tools, "_default_fix_evaluator", side_effect=paused) as evaluate:
        with ThreadPoolExecutor(max_workers=1) as pool:
            first = pool.submit(post, "stage3/fix_code", fixed_code=REFERENCE, request_id="first")
            try:
                assert started.wait(10)
                duplicate = second.post("/thinking/api/stage3/fix_code", json={
                    "session_id": sid, "fixed_code": REFERENCE, "request_id": "different-click",
                })
                assert duplicate.status_code == 409
            finally:
                resume.set()
            assert first.result(timeout=10).json["correct"]
        assert evaluate.call_count == 1
    check_results(app, sid)


def test_demo_real_flow_writes_one_result_and_triggers_analysis_once(guided):
    from services.demo_database import activate_demo_run
    from services.demo_experience import get_demo_assignment_id

    app, _ = guided
    client = app.test_client()
    client.get("/demo-login/student")
    with client.session_transaction() as session:
        run = session["demo_run_id"]
    with app.app_context():
        assert activate_demo_run(run)
        aid = get_demo_assignment_id(run, "guided_fibonacci")
        preset = AssignmentThinkingPreset.query.filter_by(assignment_id=aid).one()
        answers = {str(item["step_id"]): item["correct_answer"] for item in preset.get_quiz_steps()}
        reference = preset.reference_code
    sid = client.post("/thinking/api/start_session", json={"assignment_id": aid}).json["session_id"]

    def post(path, **fields):
        return client.post("/thinking/api/" + path, json={"session_id": sid, **fields}).json

    statements = [
        "因为要输出前 N 项斐波那契数列，所以先读入 N，才能确定要输出多少个数。",
        "因为下一项是前两项之和，所以用两个变量保存相邻两项，在循环中滚动计算下一项。",
        "因为 N 为 0 或 1 是边界，所以先判断是否需要输出首项，再计算新项并更新两个变量。",
    ]
    assert post("stage1/submit", description="【回答】：" + "".join(statements))["passed"]
    assert post("stage2/verify", quiz_answers=answers)["passed"]
    post("stage3/forum/message", target_role="student_agent", message="请小明先问我。")
    with patch("utils.thinking_ai.student_agent_write_code", side_effect=TimeoutError):
        for explanation in statements:
            result = post("stage3/forum/message", target_role="student_agent", message=explanation)
    assert result["primary"]["buggy_code"] != reference
    with patch("tasks.ability_analysis.trigger_analysis_if_needed") as refresh:
        assert post("stage3/fix_code", fixed_code=reference, total_time_seconds=25)["correct"]
        with app.app_context():
            assert activate_demo_run(run)
            saved = Submission.query.filter(Submission.code.like(f"/* codesense-demo-guided-session:{sid} */%")).one()
            assert saved.score == round(db.session.get(ThinkingSession, sid).stage1_score)
            assert json.loads(saved.ai_feedback)["source"] == "guided_demo_completion"
        for seconds in (25, 41):
            assert post("complete_session", total_time_seconds=seconds)["session_lifecycle"]["elapsed_seconds"] == 25
        refresh.assert_called_once()
    with app.app_context():
        assert not Submission.query.count()
