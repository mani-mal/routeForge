"""The `final_answer` grader (app/eval/graders.py): reads the answer a reply commits to,
so a reply may show its working. Deterministic, no model judge."""
import pytest

from app.eval.cases import Case
from app.eval.graders import (
    TRUNCATED_OUTPUT,
    TRUNCATED_REASONING,
    GraderSpec,
    compile_grader,
    final_answer_text,
    grade,
    grade_reply,
    normalize_answer,
)
from app.eval.simulated import _expected_answer


def _spec(expected: str) -> GraderSpec:
    spec = GraderSpec(kind="final_answer", expected=expected)
    compile_grader(spec)
    return spec


@pytest.mark.parametrize("reply", [
    "142",
    "ANSWER: 142",
    "Start 168, minus 155 is 13, plus 92 is 105, plus 37 is 142.\nANSWER: 142",
    "**ANSWER:** 142",
    "**Final answer**: 142 crates",
    "answer: $142.",
    "ANSWER: 142.0",
    "ANSWER: \\boxed{142}",
    "<think>maybe 150</think>\nANSWER: 142",
    "ANSWER: 150\nOn reflection I made an error.\nANSWER: 142",
    "Working: 13 + 92 + 37\n142",
])
def test_numeric_answers_that_pass(reply):
    assert grade(_spec("142"), reply) == 1.0


@pytest.mark.parametrize("reply", [
    "",
    "I cannot determine that.",
    "ANSWER: 141",
    "ANSWER: 142\nWait, no.\nANSWER: 143",
    "ANSWER: 142 or 143",
    "ANSWER: day 142",
    "142\nIs my final thought.",          # no ANSWER line: the last line is what counts
    "<think>ANSWER: 142</think>\nANSWER: 7",
])
def test_numeric_answers_that_fail(reply):
    assert grade(_spec("142"), reply) == 0.0


def test_thousands_separator_is_accepted():
    assert grade(_spec("4116"), "ANSWER: 4,116") == 1.0


def test_text_answers_ignore_case_spacing_and_wrapping():
    spec = _spec("Spruce, Maple, Willow")
    for reply in ("ANSWER: Spruce, Maple, Willow", "ANSWER: spruce,maple,willow.",
                  "ANSWER: `Spruce, Maple,  Willow`", "ANSWER: <Spruce, Maple, Willow>"):
        assert grade(spec, reply) == 1.0, reply
    for reply in ("ANSWER: Maple, Spruce, Willow", "ANSWER: Spruce, Maple",
                  "ANSWER: Spruce Maple Willow"):
        assert grade(spec, reply) == 0.0, reply


def test_dates_weekdays_and_python_values():
    assert grade(_spec("2028-09-20"), "ANSWER: 2028-09-20") == 1.0
    assert grade(_spec("2028-09-20"), "ANSWER: 2028-09-21") == 0.0
    assert grade(_spec("Monday"), "ANSWER: monday") == 1.0
    assert grade(_spec("[3, 8, 12]"), "ANSWER: [3,8,12]") == 1.0
    assert grade(_spec("[3, 8, 12]"), "ANSWER: [3, 12, 8]") == 0.0
    assert grade(_spec("b4"), "ANSWER: 'b4'") == 1.0


def test_helpers():
    assert final_answer_text("a\nANSWER: x\nb") == "x"
    assert final_answer_text("a\n\nb\n") == "b"
    assert final_answer_text("") == ""
    assert normalize_answer("  **Alder ,  Birch.** ") == "alder,birch"


def test_expected_must_be_a_string():
    with pytest.raises(ValueError):
        compile_grader(GraderSpec(kind="final_answer", expected=3.0))


def test_simulated_backend_answers_with_the_expected_value():
    case = Case(id="c", messages=[{"role": "user", "content": "q"}],
                grader={"kind": "final_answer", "expected": "2027-03-14"})
    compile_grader(case.grader)
    assert grade(case.grader, _expected_answer(case)) == 1.0


# --- review fix round 1 ------------------------------------------------------------------


def test_unclosed_think_with_a_draft_answer_never_passes():
    """I1: a reply cut off inside its reasoning commits to nothing, even when a draft
    ANSWER line inside the reasoning is right."""
    spec = _spec("142")
    for reply in ("<think>\nlet me try\nAnswer: 142\nhmm ...",
                  "<think>first pass</think>\n<think>ANSWER: 142",
                  "ANSWER: 142\n<think>rechecking"):
        assert grade_reply(spec, reply) == (0.0, TRUNCATED_REASONING), reply
        assert grade(spec, reply) == 0.0, reply


def test_closed_think_followed_by_the_answer_passes():
    spec = _spec("142")
    assert grade_reply(spec, "<think>maybe 150\nANSWER: 150</think>\nANSWER: 142") == (1.0, None)
    # a chat template that drops the opening tag: only what follows </think> counts
    assert grade_reply(spec, "maybe ANSWER: 150\nANSWER: 150</think>\nANSWER: 142") == (1.0, None)
    assert grade_reply(spec, "ANSWER: 142\n</think>\nANSWER: 150") == (0.0, None)


def test_no_think_block_is_graded_normally():
    spec = _spec("142")
    assert grade_reply(spec, "Working.\nANSWER: 142") == (1.0, None)
    assert grade_reply(spec, "Working.\nANSWER: 143") == (0.0, None)


def test_finish_reason_length_fails_whatever_the_text():
    spec = _spec("142")
    assert grade_reply(spec, "ANSWER: 142", finish_reason="length") == (0.0, TRUNCATED_OUTPUT)
    assert grade_reply(spec, "ANSWER: 142", finish_reason="stop") == (1.0, None)


@pytest.mark.parametrize("reply", [
    "ANSWER: 142 is wrong", "ANSWER: 14,2", "ANSWER: 1,42", "ANSWER: 1, 42",
    "ANSWER: 142 crates or so",
])
def test_loose_numbers_no_longer_pass(reply):
    """M1: one trailing unit word at most, and commas only in groups of three."""
    assert grade(_spec("142"), reply) == 0.0
    assert grade(_spec("1250"), "ANSWER: 12,50") == 0.0
    assert grade(_spec("1250"), "ANSWER: 1,25,0") == 0.0
    assert grade(_spec("1250"), "ANSWER: 1,250") == 1.0


@pytest.mark.parametrize("reply", [
    "ANSWER:\n142", "Final answer:\n**142**", "ANSWER: \\boxed{\\text{142}}",
    "ANSWER: \\boxed{100} then \\boxed{142}", "ANSWER: 142 kg",
])
def test_formatting_that_now_passes(reply):
    """M2: value on the next line, \\text inside \\boxed, the last of several boxes."""
    assert grade(_spec("142"), reply) == 1.0


def test_unicode_minus():
    assert grade(_spec("-5"), "ANSWER: \u22125") == 1.0
    assert grade(_spec("-5"), "ANSWER: 5") == 0.0
