import pytest

from utils.agents.contracts import FeynmanState
from utils.agents.coverage import (
    CoverageConfig,
    apply_coverage_assessment,
    load_coverage_config,
)


def merged_state(base: FeynmanState, patch):
    values = {**base.__dict__, **patch}
    return FeynmanState(**values)


def test_load_coverage_config_uses_safe_defaults_when_legacy_config_has_no_coverage():
    config = load_coverage_config({"feynman_rounds": 5, "student_persona": "curious"}, ["循环边界", "不变量"])

    assert config == CoverageConfig()


def test_load_coverage_config_rejects_more_probes_than_unique_dimensions():
    with pytest.raises(ValueError, match="probe_dimensions"):
        load_coverage_config(
            {
                "feynman_coverage": {
                    "min_coverage": 0.8,
                    "max_probes_per_concept": 3,
                    "probe_dimensions": ["core", "edge_case"],
                }
            },
            ["循环边界"],
        )


def test_covered_concept_completes_immediately_and_advances_to_next_concept():
    state = FeynmanState(session_id=12)
    decision = apply_coverage_assessment(
        state,
        ["循环边界", "不变量"],
        config=CoverageConfig(),
        concept="循环边界",
        dimension="core",
        assessment="covered",
        evidence="我能解释为什么循环条件必须排除越界索引。",
        event_id="evt-1",
    )

    assert decision.concept_status == "covered"
    assert decision.attempts == 1
    assert decision.next_concept == "不变量"
    assert decision.next_dimension == "core"
    assert decision.ready_for_code is False
    assert decision.coverage_score == 0.5
    assert decision.state_patch["pending_probe"] == {
        "concept": "不变量",
        "dimension": "core",
    }
    assert decision.state_patch["unresolved_concepts"] == ["不变量"]
    assert decision.state_patch["concept_coverage"] == [{
        "concept": "循环边界",
        "status": "covered",
        "attempts": 1,
        "used_dimensions": ["core"],
        "attempt_event_ids": ["evt-1"],
        "accepted_evidence_count": 1,
        "evidence_event_ids": ["evt-1"],
        "last_evidence_event_id": "evt-1",
    }, {
        "concept": "不变量",
        "status": "unseen",
        "attempts": 0,
        "used_dimensions": [],
        "attempt_event_ids": [],
        "accepted_evidence_count": 0,
        "evidence_event_ids": [],
        "last_evidence_event_id": None,
    }]


def test_partial_attempts_require_distinct_dimensions_and_stop_after_max_attempts():
    state = FeynmanState(session_id=12)
    first = apply_coverage_assessment(
        state,
        ["循环边界", "不变量"],
        config=CoverageConfig(),
        concept="循环边界",
        dimension="core",
        assessment="partial",
        evidence="我只知道它和索引范围有关，但原因说不完整。",
        event_id="evt-1",
    )
    second_state = merged_state(state, first.state_patch)

    with pytest.raises(ValueError, match="dimension"):
        apply_coverage_assessment(
            second_state,
            ["循环边界", "不变量"],
            config=CoverageConfig(),
            concept="循环边界",
            dimension="core",
            assessment="partial",
            evidence="我还是只会重复上一句。",
            event_id="evt-2",
        )

    second = apply_coverage_assessment(
        second_state,
        ["循环边界", "不变量"],
        config=CoverageConfig(),
        concept="循环边界",
        dimension="edge_case",
        assessment="partial",
        evidence="我能补充空数组时为什么不能访问第一个元素，但还不会迁移到一般情况。",
        event_id="evt-2",
    )
    third_state = merged_state(second_state, second.state_patch)

    assert second.concept_status == "partial"
    assert second.attempts == 2
    assert second.next_concept == "不变量"
    assert second.next_dimension == "core"
    assert second.state_patch["pending_probe"] == {
        "concept": "不变量",
        "dimension": "core",
    }

    with pytest.raises(ValueError, match="max probes"):
        apply_coverage_assessment(
            third_state,
            ["循环边界", "不变量"],
            config=CoverageConfig(),
            concept="循环边界",
            dimension="application",
            assessment="partial",
            evidence="第三次还想继续同一个概念。",
            event_id="evt-3",
        )


def test_off_topic_consumes_attempt_without_marking_covered():
    state = FeynmanState(session_id=12)

    decision = apply_coverage_assessment(
        state,
        ["循环边界", "不变量"],
        config=CoverageConfig(),
        concept="循环边界",
        dimension="core",
        assessment="off_topic",
        evidence="我一直在说变量命名风格，没有解释循环边界。",
        event_id="evt-1",
    )

    assert decision.concept_status == "off_topic"
    assert decision.attempts == 1
    assert decision.coverage_score == 0.0
    assert decision.state_patch["concept_coverage"][0]["accepted_evidence_count"] == 0
    assert decision.state_patch["pending_probe"] == {
        "concept": "循环边界",
        "dimension": "edge_case",
    }


def test_empty_evidence_is_rejected_before_state_changes():
    state = FeynmanState(session_id=12)

    with pytest.raises(ValueError, match="evidence"):
        apply_coverage_assessment(
            state,
            ["循环边界"],
            config=CoverageConfig(),
            concept="循环边界",
            dimension="core",
            assessment="covered",
            evidence="   ",
            event_id="evt-1",
        )

    assert state.concept_coverage == []
    assert state.coverage_score == 0.0
    assert state.pending_probe is None


@pytest.mark.parametrize("text", [
    "好的，我懂了",
    "嗯嗯",
    "yes",
    "ok thanks",
    "收到",
    "I understand",
    "明白了，谢谢老师",
])
def test_non_explanatory_acknowledgements_cannot_create_covered_or_partial_evidence(text):
    state = FeynmanState(session_id=12)

    for assessment in ("covered", "partial"):
        with pytest.raises(ValueError, match="concrete evidence"):
            apply_coverage_assessment(
                state,
                ["循环边界"],
                config=CoverageConfig(),
                concept="循环边界",
                dimension="core",
                assessment=assessment,
                evidence=text,
                event_id=f"evt-{assessment}",
            )


@pytest.mark.parametrize("text", [
    "这个知识点很重要。",
    "跟题目有关。",
    "It makes sense now.",
    "这个我会了。",
    "需要注意细节。",
])
def test_non_explanatory_statements_cannot_mark_concept_as_covered(text):
    state = FeynmanState(session_id=12)

    with pytest.raises(ValueError, match="concrete evidence"):
        apply_coverage_assessment(
            state,
            ["循环边界"],
            config=CoverageConfig(),
            concept="循环边界",
            dimension="core",
            assessment="covered",
            evidence=text,
            event_id="evt-1",
        )


@pytest.mark.parametrize("text", [
    "if",
    "because",
    "1",
    "=",
    "ok because",
    "谢谢，因为",
    "I understand if",
    "because this causes",
    "因为因为因为",
    "if if if",
    "because because therefore if then",
    "12345",
    "!!! === +++",
    "causes",
    "because 1 = 1",
    "if x = y",
    "this causes 2 changes",
])
def test_marker_only_digit_only_and_ack_with_marker_are_not_concrete_evidence(text):
    state = FeynmanState(session_id=12)

    for assessment in ("covered", "partial"):
        with pytest.raises(ValueError, match="concrete evidence"):
            apply_coverage_assessment(
                state,
                ["循环边界"],
                config=CoverageConfig(),
                concept="循环边界",
                dimension="core",
                assessment=assessment,
                evidence=text,
                event_id=f"evt-{assessment}",
            )


@pytest.mark.parametrize("assessment", ["covered", "partial"])
def test_unrelated_ui_description_with_bare_position_characters_is_rejected(assessment):
    state = FeynmanState(session_id=12)

    with pytest.raises(ValueError, match="concrete evidence"):
        apply_coverage_assessment(
            state,
            ["循环边界"],
            config=CoverageConfig(),
            concept="循环边界",
            dimension="core",
            assessment=assessment,
            evidence="前端按钮颜色更亮，页面布局也更整齐",
            event_id=f"evt-{assessment}",
        )


def test_concrete_boundary_explanation_is_accepted_for_covered():
    state = FeynmanState(session_id=12)

    decision = apply_coverage_assessment(
        state,
        ["循环边界"],
        config=CoverageConfig(min_coverage=1.0),
        concept="循环边界",
        dimension="core",
        assessment="covered",
        evidence="因为循环条件写成 i < n，所以最后一次合法访问是 nums[n - 1]，如果写成 i <= n 就会多访问一次越界位置。",
        event_id="evt-1",
    )

    assert decision.concept_status == "covered"
    assert decision.attempts == 1
    assert decision.coverage_score == 1.0
    assert decision.ready_for_code is True


def test_multi_clause_code_explanation_without_explicit_causal_words_is_accepted():
    state = FeynmanState(session_id=12)

    decision = apply_coverage_assessment(
        state,
        ["循环边界"],
        config=CoverageConfig(min_coverage=1.0),
        concept="循环边界",
        dimension="core",
        assessment="covered",
        evidence="我会先读入 N；N=0 没有项，N=1 只有 0，从 i=2 循环到 i<n，用前两项相加得到下一项。",
        event_id="evt-1",
    )

    assert decision.concept_status == "covered"
    assert decision.ready_for_code is True


@pytest.mark.parametrize("assessment", ["covered", "partial"])
def test_valid_paraphrase_without_old_marker_vocabulary_is_accepted(assessment):
    state = FeynmanState(session_id=12)

    decision = apply_coverage_assessment(
        state,
        ["循环边界"],
        config=CoverageConfig(min_coverage=1.0),
        concept="循环边界",
        dimension="core",
        assessment=assessment,
        evidence="循环停在 length 前一格，末尾元素只能用 length - 1 取到，再往后走一步就会碰到数组外面的位置。",
        event_id="evt-1",
    )

    assert decision.concept_status == assessment
    assert decision.attempts == 1
    assert decision.coverage_score == (1.0 if assessment == "covered" else pytest.approx(0.5))


@pytest.mark.parametrize("assessment", ["covered", "partial"])
def test_valid_causal_or_conditional_explanation_outside_current_regex_lists_is_accepted(assessment):
    state = FeynmanState(session_id=12)

    decision = apply_coverage_assessment(
        state,
        ["循环边界"],
        config=CoverageConfig(min_coverage=1.0),
        concept="循环边界",
        dimension="core",
        assessment=assessment,
        evidence="The loop halts before the array limit, and an extra step would read past the final slot, so the last safe cell stays at length minus one.",
        event_id="evt-1",
    )

    assert decision.concept_status == assessment
    assert decision.attempts == 1
    assert decision.coverage_score == (1.0 if assessment == "covered" else pytest.approx(0.5))


@pytest.mark.parametrize("text", [
    "The boundary guard compares index with length, so the loop exits before the first invalid address.",
    "When the pointer reaches the limit, the loop stops; the prior position is the final readable slot.",
])
def test_valid_structural_explanation_does_not_depend_on_old_marker_vocabulary(text):
    state = FeynmanState(session_id=12)

    decision = apply_coverage_assessment(
        state,
        ["循环边界"],
        config=CoverageConfig(min_coverage=1.0),
        concept="循环边界",
        dimension="core",
        assessment="covered",
        evidence=text,
        event_id="evt-1",
    )

    assert decision.concept_status == "covered"
    assert decision.attempts == 1
    assert decision.coverage_score == 1.0


def test_ready_for_code_requires_minimum_score_and_no_pending_probe():
    config = CoverageConfig(min_coverage=1.0)
    state = FeynmanState(session_id=12)

    first = apply_coverage_assessment(
        state,
        ["循环边界", "不变量"],
        config=config,
        concept="循环边界",
        dimension="core",
        assessment="covered",
        evidence="我能解释索引上界为什么是开区间。",
        event_id="evt-1",
    )
    second = apply_coverage_assessment(
        merged_state(state, first.state_patch),
        ["循环边界", "不变量"],
        config=config,
        concept="不变量",
        dimension="core",
        assessment="covered",
        evidence="我能说明每轮循环前后都保持的条件。",
        event_id="evt-2",
    )

    assert first.ready_for_code is False
    assert second.ready_for_code is True
    assert second.coverage_score == 1.0
    assert second.state_patch["pending_probe"] is None
    assert second.state_patch["unresolved_concepts"] == []


def test_coverage_score_uses_deterministic_equal_weights_and_stays_bounded():
    config = CoverageConfig(min_coverage=0.34)
    state = FeynmanState(session_id=12)

    first = apply_coverage_assessment(
        state,
        ["循环边界", "不变量", "终止条件"],
        config=config,
        concept="循环边界",
        dimension="core",
        assessment="covered",
        evidence="我能解释为什么最后一个有效索引是 n - 1。",
        event_id="evt-1",
    )
    second = apply_coverage_assessment(
        merged_state(state, first.state_patch),
        ["循环边界", "不变量", "终止条件"],
        config=config,
        concept="不变量",
        dimension="core",
        assessment="partial",
        evidence="我知道它每轮都要成立，但还说不清具体内容。",
        event_id="evt-2",
    )

    assert first.coverage_score == pytest.approx(1 / 3)
    assert second.coverage_score == pytest.approx(0.5)
    assert 0.0 <= second.coverage_score <= 1.0


def test_partial_credit_without_evidence_keeps_revision_open_even_at_low_threshold():
    config = CoverageConfig(min_coverage=0.5, max_probes_per_concept=1)
    state = FeynmanState(session_id=12)
    first = apply_coverage_assessment(
        state, ["循环边界"], config=config, concept="循环边界", dimension="core",
        assessment="partial", evidence="因为要统计数量，所以使用变量保存当前的统计值。", event_id="partial",
    )
    assert first.coverage_score == 0.5 and not first.ready_for_code
    corrected = apply_coverage_assessment(
        merged_state(state, first.state_patch), ["循环边界"], config=config, concept="循环边界",
        dimension="core", assessment="covered", evidence="循环边界是 n，所以 i < n 时继续，避免数组越界。",
        event_id="correction",
    )
    assert corrected.ready_for_code and corrected.attempts == 1
