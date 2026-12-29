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


# --- independent answer keys (review fix round 1, I3) -----------------------------------
#
# Each check parses the prompt text back and recomputes the answer with code that shares
# nothing with the generator, so a generator change that writes a wrong key fails here
# even after the suite is regenerated.

def _cases(family, tiers=None):
    out = [c for c in load_suite(SUITE)[0] if c.tags["family"] == family
           and (tiers is None or c.tags["difficulty"] in tiers)]
    assert out, family
    return [(c, c.messages[0]["content"]) for c in out]


_WORD_OPS = re.compile(
    r"starts the month with (?P<start>\d+) crates"
    r"|On day (?P<d_recv>\d+), a delivery of (?P<recv>\d+) crates arrives"
    r"|On day (?P<d_ship>\d+), (?P<ship>\d+) crates are shipped out"
    r"|On day (?P<d_scale>\d+), a transfer from the north site (?P<scale>doubles|triples)"
    r"|On day (?P<d_pct>\d+), (?P<pct>\d+) percent of the crates on hand are found damaged"
    r"|On day (?P<d_split>\d+), the crates on hand are divided into (?P<split>\d+) equal lots"
    r"|On day (?P<d_ret>\d+), a customer sends back (?P<ret>half|a third) of the crates that "
    r"were shipped out on day (?P<ret_day>\d+)"
    r"|On day (?P<d_cond>\d+), if the depot holds more than (?P<t>\d+) crates, it ships out "
    r"(?P<y>\d+) crates; otherwise it receives (?P<z>\d+) crates")


def test_word_problem_keys_recomputed_from_the_prompt():
    for c, text in _cases("word_problem"):
        matches = list(_WORD_OPS.finditer(text))
        assert len(matches) - 1 == text.count("On day "), c.id   # every operation parsed
        stock, shipped = None, {}
        for m in matches:
            g = {k: v for k, v in m.groupdict().items() if v is not None}
            if "start" in g:
                stock = int(g["start"])
            elif "recv" in g:
                stock += int(g["recv"])
            elif "ship" in g:
                stock -= int(g["ship"])
                shipped[int(g["d_ship"])] = int(g["ship"])
            elif "scale" in g:
                stock *= 2 if g["scale"] == "doubles" else 3
            elif "pct" in g:
                assert stock * int(g["pct"]) % 100 == 0, c.id
                stock -= stock * int(g["pct"]) // 100
            elif "split" in g:
                assert stock % int(g["split"]) == 0, c.id
                lot = stock // int(g["split"])
                stock -= lot
                shipped[int(g["d_split"])] = lot
            elif "ret" in g:
                k = 2 if g["ret"] == "half" else 3
                base = shipped[int(g["ret_day"])]
                assert base % k == 0, c.id
                stock += base // k
            else:
                if stock > int(g["t"]):
                    stock -= int(g["y"])
                    shipped[int(g["d_cond"])] = int(g["y"])
                else:
                    stock += int(g["z"])
            assert stock >= 0, c.id
        want = sum(shipped.values()) if "shipped out during the month in total" in text \
            else stock
        assert str(want) == c.grader.expected, c.id


def test_multihop_keys_recomputed_from_the_prompt():
    for c, text in _cases("multihop"):
        nxt = dict(re.findall(r"Depot (\w+) forwards its pallets to depot (\w+)\.", text))
        for dest, src in re.findall(r"Depot (\w+) is where depot (\w+) forwards", text):
            assert src not in nxt, c.id
            nxt[src] = dest
        pallets = {d: int(n) for d, n in re.findall(r"Depot (\w+) keeps (\d+) pallets", text)}
        assert set(nxt) == set(pallets), c.id            # every depot has one outflow
        start, hops = re.search(r"Start at depot (\w+) and follow the forwarding chain "
                                r"(\d+) times", text).groups()
        route = [start]
        for _ in range(int(hops)):
            route.append(nxt[route[-1]])
        want = (sum(pallets[d] for d in route) if "total number of pallets" in text
                else pallets[route[-1]])
        assert str(want) == c.grader.expected, c.id


def test_table_query_keys_recomputed_from_the_prompt():
    for c, text in _cases("table_query"):
        rows = [dict(zip(("region", "status", "weight", "qty", "price"),
                         (m[0], m[1], int(m[2]), int(m[3]), int(m[4]))))
                for m in re.findall(r"^SH-\d+ \| (\w+) \| ([a-z ]+?) \| (\d+) \| (\d+) \| "
                                    r"(\d+)$", text, re.MULTILINE)]
        assert len(rows) == text.count("\nSH-"), c.id
        if m := re.search(r"total quantity of all shipments to the (\w+) region", text):
            want = sum(r["qty"] for r in rows if r["region"] == m[1])
        elif m := re.search(r"shipments to the (\w+) region\. How many of them either have "
                            r"status \"([a-z ]+)\" or weigh more than (\d+) kilograms "
                            r"\(or both\)", text):
            want = sum(r["region"] == m[1] and (r["status"] == m[2] or r["weight"] > int(m[3]))
                       for r in rows)
        elif m := re.search(r"status is not \"([a-z ]+)\" and that weigh at least (\d+) "
                            r"kilograms", text):
            want = sum(r["qty"] * r["price"] for r in rows
                       if r["status"] != m[1] and r["weight"] >= int(m[2]))
        else:
            m = re.search(r"status \"([a-z ]+)\" that weigh more than (\d+) kilograms", text)
            totals = collections.Counter({g: 0 for g in ("north", "south", "east", "west")})
            for r in rows:
                if r["status"] == m[1] and r["weight"] > int(m[2]):
                    totals[r["region"]] += r["qty"]
            want = max(totals.values()) - min(totals.values())
        assert str(want) == c.grader.expected, c.id


def test_multi_count_wording_selects_one_reading():
    """I2: the d2 question names the region filter alone, then an inclusive either/or.
    The other natural parse, (region AND status) OR weight, would give another number
    on these tables, so the wording -- not luck -- is what makes the key the only one."""
    differs = 0
    for c, text in _cases("table_query", {"d2"}):
        assert re.search(r"Consider only the shipments to the \w+ region\. How many of them "
                         r"either have status \"[a-z ]+\" or weigh more than \d+ kilograms "
                         r"\(or both\)\?", text), c.id
        region, status, w = re.search(r"to the (\w+) region\..*status \"([a-z ]+)\" or weigh "
                                      r"more than (\d+)", text).groups()
        rows = re.findall(r"^SH-\d+ \| (\w+) \| ([a-z ]+?) \| (\d+) \|", text, re.MULTILINE)
        keyed = sum(g == region and (s == status or int(x) > int(w)) for g, s, x in rows)
        other = sum((g == region and s == status) or int(x) > int(w) for g, s, x in rows)
        assert str(keyed) == c.grader.expected, c.id
        differs += keyed != other
    assert differs > 0   # the test would catch a key computed under the other reading


def _workdays_forward(d: dt.date, n: int, holidays: set) -> dt.date:
    # an independent count: list the qualifying days, take the n-th
    days = (d + dt.timedelta(days=i) for i in range(1, 10 * n + 30))
    good = [x for x in days if x.isoweekday() <= 5 and x not in holidays]
    return good[n - 1]


def test_calendar_working_day_keys_recomputed_from_the_prompt():
    for c, text in _cases("calendar", {"d3", "d4"}):
        hol_text = re.search(r"The holidays are ([\d\-, ]+)\.", text).group(1)
        hols = {dt.date.fromisoformat(h.strip()) for h in hol_text.split(",")}
        if c.tags["difficulty"] == "d3":
            n, start = re.search(r"What date is (\d+) working days after "
                                 r"(\d{4}-\d{2}-\d{2})\?", text).groups()
            want = _workdays_forward(dt.date.fromisoformat(start), int(n), hols)
        else:
            start = dt.date.fromisoformat(
                re.search(r"A project starts on (\d{4}-\d{2}-\d{2})", text).group(1))
            a = int(re.search(r"Phase one ends on the date (\d+) working days", text).group(1))
            pause = int(re.search(r"starts on the date (\d+) calendar days", text).group(1))
            b = int(re.search(r"Phase two ends on the date (\d+) working days", text).group(1))
            p1 = _workdays_forward(start, a, hols)
            want = _workdays_forward(p1 + dt.timedelta(days=pause), b, hols)
        assert want.isoformat() == c.grader.expected, c.id
