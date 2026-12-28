"""The generated B81 hard effort suite (eval/suites/build_hard_effort.py): the checked-in
file is what the generator writes, the generator is seeded, every answer is unique and
passes its own grader, and the text is free of anything the regex detector flags."""
import collections
import datetime as dt
import importlib.util
import json
import re
from pathlib import Path

import pytest

from app.eval.cases import load_suite
from app.eval.graders import GraderSpec, compile_grader, grade
from app.policy.detectors import make_detector

SUITE = "eval/suites/hard_effort.jsonl"
EXTENDED = "eval/suites/extended.jsonl"


@pytest.fixture(scope="module")
def gen():
    spec = importlib.util.spec_from_file_location(
        "build_hard_effort", "eval/suites/build_hard_effort.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def generated(gen):
    return gen.generate()


def test_checked_in_suite_is_what_the_generator_writes(gen):
    assert Path(SUITE).read_text() == gen.render()


def test_generator_is_deterministic_by_seed(gen):
    assert gen.render(seed=7, per_cell=2) == gen.render(seed=7, per_cell=2)
    assert gen.render(seed=7, per_cell=2) != gen.render(seed=8, per_cell=2)


def test_cells_are_independent_streams(gen):
    """A larger cell extends, never reshuffles, the cases before it."""
    small = {c["id"]: c for c in gen.build(per_cell=2)}
    large = {c["id"]: c for c in gen.build(per_cell=3)}
    assert all(large[i] == c for i, c in small.items())


def test_suite_loads_with_unique_ids_and_full_cells():
    cases, _ = load_suite(SUITE)
    assert len(cases) == 120 and len({c.id for c in cases}) == 120
    cells = collections.Counter((c.tags["family"], c.tags["difficulty"]) for c in cases)
    assert len(cells) == 24 and set(cells.values()) == {5}
    assert all(c.grader.kind == "final_answer" for c in cases)


def test_workload_tags_reuse_the_extended_suite_slugs():
    ours = {c.tags["workload"] for c in load_suite(SUITE)[0]}
    theirs = {c.tags["workload"] for c in load_suite(EXTENDED)[0]}
    assert ours <= theirs, ours - theirs


def test_reference_answers_round_trip_through_the_grader():
    """The reference answer, bare or as a worked reply, scores 1.0; a wrong or empty
    answer does not."""
    for c in load_suite(SUITE)[0]:
        want = c.grader.expected
        assert grade(c.grader, want) == 1.0, c.id
        assert grade(c.grader, f"Some working.\nANSWER: {want}") == 1.0, c.id
        assert grade(c.grader, "I cannot determine that.") == 0.0, c.id
        assert grade(c.grader, "ANSWER: ") == 0.0, c.id


def test_constraint_puzzles_have_exactly_one_solution(gen, generated):
    for c in generated:
        if c["tags"]["family"] != "constraint":
            continue
        meta = c["_meta"]
        clues = [tuple(x) for x in meta["clues"]]
        sols = gen.constraint_solutions(tuple(meta["names"]), clues)
        assert len(sols) == 1, c["id"]
        assert ", ".join(sols[0]) == c["grader"]["expected"], c["id"]
        # minimal: every clue is needed
        for clue in clues:
            rest = [x for x in clues if x != clue]
            assert len(gen.constraint_solutions(tuple(meta["names"]), rest)) > 1, c["id"]


def test_code_answers_are_what_the_shown_program_returns(gen, generated):
    for c in generated:
        if c["tags"]["family"] != "algorithmic":
            continue
        text = c["messages"][0]["content"]
        src = re.search(r"```python\n(.*?)```", text, re.DOTALL).group(1)
        call = re.search(r"What does `(.*?)` return\?", text).group(1)
        assert src == c["_meta"]["source"] and call == c["_meta"]["call"], c["id"]
        value = gen.run_program(src, call)
        expected = c["grader"]["expected"]
        assert (repr(value) if isinstance(value, list) else str(value)) == expected, c["id"]


def test_calendar_answers_recomputed_independently(generated):
    """d1/d2 are plain day arithmetic and weekday lookup; recompute them here."""
    for c in generated:
        if c["tags"]["family"] != "calendar" or c["tags"]["difficulty"] not in ("d1", "d2"):
            continue
        text = c["messages"][0]["content"]
        m = re.search(r"date (\d+) days after (\d{4}-\d{2}-\d{2})", text)
        if m:
            got = dt.date.fromisoformat(m.group(2)) + dt.timedelta(days=int(m.group(1)))
            assert got.isoformat() == c["grader"]["expected"], c["id"]
            continue
        target = re.search(r"does (\d{4}-\d{2}-\d{2}) fall", text).group(1)
        assert dt.date.fromisoformat(target).strftime("%A") == c["grader"]["expected"]


def test_anchor_weekdays_in_the_prompt_are_true(generated):
    for c in generated:
        for iso, day in re.findall(r"(\d{4}-\d{2}-\d{2}),? (?:which )?is a (\w+day)",
                                   c["messages"][0]["content"]):
            assert dt.date.fromisoformat(iso).strftime("%A") == day, c["id"]


def test_suite_text_is_free_of_regex_detected_entities():
    """The pilot app runs `pii_detection: regex`. Nothing in a prompt or a reference
    answer may be flagged -- not even the ISO dates of the calendar family, which the
    regex detector leaves alone (Presidio would not; hence regex in every app_policy)."""
    det = make_detector("regex")
    flagged = []
    for line in Path(SUITE).read_text().splitlines():
        c = json.loads(line)
        assert c["app_policy"]["pii_detection"] == "regex"
        for text in (c["messages"][0]["content"], c["grader"]["expected"]):
            ents = det.analyze(text)
            if ents:
                flagged.append((c["id"], [(e.type, e.value) for e in ents]))
    assert flagged == []


def test_detector_check_is_not_vacuous():
    det = make_detector("regex")
    assert det.analyze("ref 123-45-6789")
    assert det.analyze("numbers 1 2 3 4 5 6 7 8 9 1 2 3 4")   # why lists use commas
    assert not det.analyze("2027-03-14, 2027-03-15, 2027-03-16")


def test_numbers_stay_below_account_number_length():
    for line in Path(SUITE).read_text().splitlines():
        for digits in re.findall(r"\d+", line):
            assert len(digits) < 8, digits


def test_unparseable_grader_does_not_load():
    with pytest.raises(ValueError):
        compile_grader(GraderSpec(kind="final_answer", expected={"a": 1}))
