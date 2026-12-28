"""The `final_answer` grader (app/eval/graders.py): reads the answer a reply commits to,
so a reply may show its working. Deterministic, no model judge."""
import pytest

from app.eval.cases import Case
from app.eval.graders import (GraderSpec, compile_grader, final_answer_text, grade,
                              normalize_answer)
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
