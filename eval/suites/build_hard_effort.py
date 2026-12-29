"""Generate eval/suites/hard_effort.jsonl: a harder suite for B81 (reasoning effort).

    uv run python eval/suites/build_hard_effort.py            # rewrite the suite
    uv run python eval/suites/build_hard_effort.py --check    # fail if the file is stale
    uv run python eval/suites/build_hard_effort.py --seed 7 --per-cell 10 --out /tmp/x.jsonl

What it is for. The B81 pilot (2026-12-28) ran eval/suites/extended.jsonl on one model at
reasoning effort low, medium and xhigh and scored 30/30 at every level: those tasks are
too easy to show whether the effort level changes quality. This suite holds tasks where
more reasoning plausibly helps -- multi-step state tracking, search over constraints,
chained lookups -- so a sweep over effort levels can measure value, not just mechanism.

Six families, each in four difficulty tiers `d1` (easiest) .. `d4`, `PER_CELL` cases per
(family, tier) -- 6 x 4 x 5 = 120 by default:

  family        workload        what grows with the tier
  word_problem  arithmetic      operations (3..9), kinds of operation, distractor facts,
                                back-references to earlier days, conditional steps
  calendar      arithmetic      day counts; weekday lookup; working days with holidays;
                                two working-day phases around a calendar-day pause
  constraint    classification  crews per shift (3..6); clue sets are pruned to minimal,
                                and the direct clues ("X works shift 2") go first
  multihop      reading         hops (2..6), depots and distractor facts, inverted
                                phrasing, summing along the route
  algorithmic   code            program shape: a loop, nested loops / while, list and
                                dict state, a stack machine or recursion
  table_query   extraction      rows (6..18), conditions, products, per-group totals

Workload tags reuse extended.jsonl's slugs, so `scripts/effort_report.py` groups these
rows with the same names and an app's `reasoning_effort_workloads` table applies to them
(a new slug would fall to the deployment `default`, which is null = abstain). `family`
and `difficulty` are separate tags.

Every case is graded by `final_answer` (app/eval/graders.py): the reply may show its
working and must end with `ANSWER: <answer>`. The `numeric` grader reads the *first*
number in a reply, which would score a correct worked answer as wrong, and that would
confound effort (more effort, more visible working) with format.

How difficulty is tuned. Each family's tier parameters sit in one dict near its generator
(`WORD_TIERS`, `CAL_TIERS`, `CON_TIERS`, `HOP_TIERS`, `CODE_TIERS`, `TABLE_TIERS`).
Change a parameter, or `--seed` / `--per-cell`, and rerun. **Cases are never selected
by how a model scores on them.** The only cases dropped are ones the generator's own
solver finds ill-posed: more than one solution (constraint puzzles), a non-integer or
negative intermediate (word problems), a zero answer or empty list, or an answer large
enough to look like an account number to the PII detector. A dropped draw is replaced
by the next draw from the same seeded stream, so the result is a function of the seed
and parameters alone.

Answers are computed by each family's solver at generation time; the algorithmic family
executes the very program text shown in the prompt.

Content. No names of people (crews are trees, depots are birds), no identifiers in SSN,
phone, card or long-account shapes; numbers stay below eight digits and lists are
comma-separated (the regex detector's card pattern joins digits across spaces and
hyphens). The calendar family uses ISO dates (`2027-03-14`), which the regex detector
does not flag; Presidio would tag them DATE_TIME, so run this suite with
`pii_detection: regex` (the pilot app's setting), as every case's app_policy says.
tests/eval/test_hard_effort_suite.py runs the suite text through the regex detector.

Deterministic: the same seed and parameters write the same bytes.
"""
from __future__ import annotations

import argparse
import datetime as dt
import itertools
import json
import random
import sys
from pathlib import Path

SEED = 20261228
PER_CELL = 5
TIERS = ("d1", "d2", "d3", "d4")
OUT = Path(__file__).with_name("hard_effort.jsonl")
MAX_ANSWER = 9_999_999          # 8+ digit runs look like a bank number to the regex detector
MAX_DRAWS = 500                 # per case: a cell that cannot fill is a parameter bug

APP_POLICY = {"pii_detection": "regex", "policy_mode": "enforced", "residency": "onprem_only"}


class IllPosed(Exception):
    """A draw the solver rejects (not unique, not integral, too large)."""


def ask(body: str, hint: str) -> str:
    return (f"{body}\n\nYou may show your working. End your reply with one line of the "
            f"form ANSWER: <answer>, where <answer> is {hint}.")


def _check_size(value: int) -> int:
    if abs(value) > MAX_ANSWER:
        raise IllPosed("answer too large")
    return value


# --- word problems (workload: arithmetic) ------------------------------------------------

WORD_TIERS = {
    "d1": {"ops": 3, "distractors": 0, "kinds": ("receive", "ship"), "ask_shipped": False},
    "d2": {"ops": 5, "distractors": 1, "kinds": ("receive", "ship", "scale", "percent"),
           "ask_shipped": False},
    "d3": {"ops": 7, "distractors": 2,
           "kinds": ("receive", "ship", "scale", "percent", "split", "return"),
           "ask_shipped": False},
    "d4": {"ops": 9, "distractors": 4,
           "kinds": ("receive", "ship", "scale", "percent", "split", "return", "cond"),
           "ask_shipped": True},
}

DISTRACTORS = (
    "The depot's loading dock has {n} doors.",
    "Each crate weighs {n} kilograms.",
    "The delivery trucks are {n} years old on average.",
    "{n} people work the morning shift.",
    "The depot's yard is {n} metres long.",
    "The depot has kept records for {n} years.",
)


def word_problem(rng: random.Random, p: dict) -> tuple[str, str]:
    stock = rng.randint(40, 300)
    lines = [f"A depot starts the month with {stock} crates."]
    shipped: dict[int, int] = {}
    scaled = False          # one stock transfer per problem: repeats only inflate numbers
    day = 0
    for _ in range(p["ops"]):
        day += rng.randint(1, 3)
        for _attempt in range(30):
            kind = rng.choice(p["kinds"])
            if kind == "receive":
                x = rng.randint(10, 200)
                stock += x
                lines.append(f"On day {day}, a delivery of {x} crates arrives.")
                break
            if kind == "ship" and stock >= 10:
                x = rng.randint(5, stock)
                stock -= x
                shipped[day] = x
                lines.append(f"On day {day}, {x} crates are shipped out.")
                break
            if kind == "scale" and not scaled and stock * 3 <= 20000:
                scaled = True
                k = rng.choice((2, 3))
                stock *= k
                word = {2: "doubles", 3: "triples"}[k]
                lines.append(f"On day {day}, a transfer from the north site {word} the "
                             "number of crates on hand.")
                break
            if kind == "percent":
                pct = rng.choice((10, 20, 25, 50))
                if stock * pct % 100 == 0 and stock > 0:
                    stock -= stock * pct // 100
                    lines.append(f"On day {day}, {pct} percent of the crates on hand are "
                                 "found damaged and thrown away.")
                    break
            if kind == "split":
                k = rng.choice((3, 4, 5))
                if stock % k == 0 and stock > 0:
                    lot = stock // k
                    stock -= lot
                    shipped[day] = lot
                    lines.append(f"On day {day}, the crates on hand are divided into {k} "
                                 "equal lots and one lot is shipped out.")
                    break
            if kind == "return":
                k = rng.choice((2, 3))
                days = [d for d, q in shipped.items() if q % k == 0]
                if days:
                    d = rng.choice(days)
                    stock += shipped[d] // k
                    frac = {2: "half", 3: "a third"}[k]
                    lines.append(f"On day {day}, a customer sends back {frac} of the crates "
                                 f"that were shipped out on day {d}, and they go back into "
                                 "stock.")
                    break
            if kind == "cond":
                t = max(1, stock + rng.choice((-1, 1)) * rng.randint(5, 40))
                y, z = rng.randint(5, max(5, stock // 2)), rng.randint(10, 150)
                if stock > t and y <= stock:
                    stock -= y
                    shipped[day] = y
                elif stock <= t:
                    stock += z
                else:
                    continue
                lines.append(f"On day {day}, if the depot holds more than {t} crates, it "
                             f"ships out {y} crates; otherwise it receives {z} crates.")
                break
        else:
            raise IllPosed("no applicable operation")
    picks = rng.sample(DISTRACTORS, p["distractors"])
    for text in picks:
        lines.insert(rng.randint(1, len(lines)), text.format(n=rng.randint(3, 60)))
    if p["ask_shipped"] and rng.random() < 0.5:
        question = ("How many crates were shipped out during the month in total? Count every "
                    "shipment, including conditional ones, and do not subtract crates sent "
                    "back.")
        answer = sum(shipped.values())
        if answer == 0:
            raise IllPosed("nothing shipped")
    else:
        question = "How many crates does the depot hold at the end of the month?"
        answer = stock
    body = " ".join(lines) + "\n\n" + question
    return ask(body, "a whole number"), str(_check_size(answer))


# --- calendar (workload: arithmetic) -----------------------------------------------------

CAL_TIERS = {
    "d1": {"mode": "add", "days": (15, 75)},
    "d2": {"mode": "add_or_weekday", "days": (200, 900)},
    "d3": {"mode": "workdays", "days": (10, 30), "holidays": 2},
    "d4": {"mode": "phases", "days": (8, 20), "pause": (3, 12), "holidays": 3},
}

WORKDAY_RULE = ("Here, \"N working days after a date\" means: step forward one day at a time "
                "from that date, count each Monday-to-Friday day that is not a holiday, and "
                "stop on the N-th day counted. The date itself is never counted.")


def _day(d: dt.date) -> str:
    return d.strftime("%A")


def _iso(d: dt.date) -> str:
    return d.isoformat()


def _workdays_after(start: dt.date, n: int, holidays: set[dt.date]) -> dt.date:
    d, counted = start, 0
    while counted < n:
        d += dt.timedelta(days=1)
        if d.weekday() < 5 and d not in holidays:
            counted += 1
    return d


def _pick_holidays(rng: random.Random, lo: dt.date, hi: dt.date, k: int) -> set[dt.date]:
    weekdays = [lo + dt.timedelta(days=i) for i in range(1, (hi - lo).days + 1)
                if (lo + dt.timedelta(days=i)).weekday() < 5]
    if len(weekdays) < k:
        raise IllPosed("window too short for holidays")
    return set(rng.sample(weekdays, k))


def calendar(rng: random.Random, p: dict) -> tuple[str, str]:
    start = dt.date(2027, 1, 1) + dt.timedelta(days=rng.randint(0, 5 * 365))
    lo, hi = p["days"]
    n = rng.randint(lo, hi)
    mode = p["mode"]
    if mode == "add_or_weekday":
        mode = rng.choice(("add", "weekday"))
    if mode == "add":
        body = (f"{_iso(start)} is a {_day(start)}. What is the date {n} days after "
                f"{_iso(start)}?")
        return ask(body, "the date in YYYY-MM-DD form"), _iso(start + dt.timedelta(days=n))
    if mode == "weekday":
        target = start + dt.timedelta(days=n * rng.choice((-1, 1)))
        body = (f"{_iso(start)} is a {_day(start)}. On which day of the week does "
                f"{_iso(target)} fall?")
        return ask(body, "the name of the weekday"), _day(target)
    if mode == "workdays":
        # Holidays come from the window the unholidayed count would cover, so each one
        # matters; the answer is then recomputed with them.
        plain = _workdays_after(start, n, set())
        hols = _pick_holidays(rng, start, plain, p["holidays"])
        end = _workdays_after(start, n, hols)
        hol_text = ", ".join(_iso(h) for h in sorted(hols))
        body = (f"{_iso(start)} is a {_day(start)}. {WORKDAY_RULE} The holidays are "
                f"{hol_text}.\n\nWhat date is {n} working days after {_iso(start)}?")
        return ask(body, "the date in YYYY-MM-DD form"), _iso(end)
    # phases
    a, c = rng.randint(lo, hi), rng.randint(lo, hi)
    pause = rng.randint(*p["pause"])
    plain_end = _workdays_after(_workdays_after(start, a, set()) + dt.timedelta(days=pause),
                                c, set())
    hols = _pick_holidays(rng, start, plain_end, p["holidays"] - 1)
    # one more holiday after the project ends: listed, irrelevant
    hols.add(plain_end + dt.timedelta(days=rng.randint(10, 40)))
    p1_end = _workdays_after(start, a, hols)
    p2_start = p1_end + dt.timedelta(days=pause)
    p2_end = _workdays_after(p2_start, c, hols)
    hol_text = ", ".join(_iso(h) for h in sorted(hols))
    body = (f"A project starts on {_iso(start)}, which is a {_day(start)}. {WORKDAY_RULE} "
            f"The holidays are {hol_text}.\n\n"
            f"Phase one ends on the date {a} working days after the project's start date. "
            f"Phase two starts on the date {pause} calendar days after phase one ends. "
            f"Phase two ends on the date {c} working days after phase two starts. "
            "On what date does phase two end?")
    return ask(body, "the date in YYYY-MM-DD form"), _iso(p2_end)


# --- constraint puzzles (workload: classification) ---------------------------------------

CREWS = ("Alder", "Birch", "Cedar", "Elm", "Hazel", "Larch", "Maple", "Rowan", "Spruce",
         "Willow")

CON_TIERS = {
    "d1": {"n": 3, "kinds": ("at", "not_at", "before", "next", "adjacent", "edge")},
    "d2": {"n": 4, "kinds": ("at", "not_at", "before", "next", "adjacent", "apart", "edge",
                             "parity")},
    "d3": {"n": 5, "kinds": ("not_at", "before", "next", "adjacent", "apart", "gap", "edge",
                             "parity")},
    "d4": {"n": 6, "kinds": ("not_at", "before", "adjacent", "apart", "gap", "edge",
                             "parity")},
}


def _clues(names: tuple[str, ...], kinds: tuple[str, ...]) -> list[tuple]:
    n = len(names)
    out: list[tuple] = []
    for x in names:
        for k in range(1, n + 1):
            out += [("at", x, k), ("not_at", x, k)]
        out += [("edge", x), ("parity", x, "even"), ("parity", x, "odd")]
    for x, y in itertools.permutations(names, 2):
        out += [("before", x, y), ("next", x, y)]
        for g in range(1, n - 1):
            out.append(("gap", x, y, g))
    for x, y in itertools.combinations(names, 2):
        out += [("adjacent", x, y), ("apart", x, y)]
    return [c for c in out if c[0] in kinds]


def _holds(clue: tuple, pos: dict[str, int], n: int) -> bool:
    kind = clue[0]
    if kind == "at":
        return pos[clue[1]] == clue[2]
    if kind == "not_at":
        return pos[clue[1]] != clue[2]
    if kind == "edge":
        return pos[clue[1]] in (1, n)
    if kind == "parity":
        return (pos[clue[1]] % 2 == 0) == (clue[2] == "even")
    if kind == "before":
        return pos[clue[1]] < pos[clue[2]]
    if kind == "next":
        return pos[clue[2]] == pos[clue[1]] + 1
    if kind == "adjacent":
        return abs(pos[clue[1]] - pos[clue[2]]) == 1
    if kind == "apart":
        return abs(pos[clue[1]] - pos[clue[2]]) != 1
    if kind == "gap":
        return pos[clue[2]] - pos[clue[1]] == clue[3] + 1
    raise ValueError(kind)


def constraint_solutions(names: tuple[str, ...], clues: list[tuple]) -> list[tuple[str, ...]]:
    """Every shift order (slot 1 first) that satisfies all `clues`: brute force."""
    n = len(names)
    sols = []
    for order in itertools.permutations(names):
        pos = {name: i + 1 for i, name in enumerate(order)}
        if all(_holds(c, pos, n) for c in clues):
            sols.append(order)
    return sols


def _say(clue: tuple) -> str:
    kind = clue[0]
    if kind == "at":
        return f"{clue[1]} works shift {clue[2]}."
    if kind == "not_at":
        return f"{clue[1]} does not work shift {clue[2]}."
    if kind == "edge":
        return f"{clue[1]} works either the first or the last shift."
    if kind == "parity":
        return f"{clue[1]} works an {clue[2]}-numbered shift."
    if kind == "before":
        return f"{clue[1]} works an earlier shift than {clue[2]}."
    if kind == "next":
        return f"{clue[2]} works the shift immediately after {clue[1]}."
    if kind == "adjacent":
        return f"{clue[1]} and {clue[2]} work neighbouring shifts."
    if kind == "apart":
        return f"{clue[1]} and {clue[2]} do not work neighbouring shifts."
    if kind == "gap":
        g = clue[3]
        return (f"{clue[2]} works a later shift than {clue[1]}, with exactly {g} "
                f"shift{'s' if g > 1 else ''} between them.")
    raise ValueError(kind)


def constraint(rng: random.Random, p: dict) -> tuple[str, str, dict]:
    n = p["n"]
    names = tuple(sorted(rng.sample(CREWS, n)))
    hidden = list(names)
    rng.shuffle(hidden)
    pos = {name: i + 1 for i, name in enumerate(hidden)}
    pool = [c for c in _clues(names, p["kinds"]) if _holds(c, pos, n)]
    rng.shuffle(pool)
    alive = list(itertools.permutations(names))
    chosen: list[tuple] = []
    for clue in pool:
        if len(alive) == 1:
            break
        kept = [o for o in alive if _holds(clue, {m: i + 1 for i, m in enumerate(o)}, n)]
        if len(kept) < len(alive):
            chosen.append(clue)
            alive = kept
    if len(alive) != 1:
        raise IllPosed("clue pool does not pin the order")
    # prune to a minimal set: drop any clue the rest still imply
    for clue in list(chosen):
        rest = [c for c in chosen if c != clue]
        if len(constraint_solutions(names, rest)) == 1:
            chosen = rest
    sols = constraint_solutions(names, chosen)
    if len(sols) != 1:
        raise IllPosed("not unique")
    rng.shuffle(chosen)
    clue_text = "\n".join(f"- {_say(c)}" for c in chosen)
    body = (f"{n} crews -- {', '.join(names)} -- each work exactly one of {n} shifts, "
            f"numbered 1 to {n} in time order, and no two crews share a shift.\n\n"
            f"Clues:\n{clue_text}\n\nWhich crew works each shift?")
    hint = (f"the {n} crew names in shift order from shift 1 to shift {n}, separated by "
            "commas")
    return ask(body, hint), ", ".join(sols[0]), {"names": list(names),
                                                 "clues": [list(c) for c in chosen]}


# --- multi-hop reading (workload: reading) -----------------------------------------------

DEPOTS = ("Heron", "Kestrel", "Osprey", "Plover", "Raven", "Swift", "Tern", "Wren", "Finch",
          "Egret", "Gannet", "Ibis", "Lark", "Merlin", "Petrel", "Stork", "Curlew", "Dunlin")

HOP_TIERS = {
    "d1": {"hops": 2, "depots": 5, "invert": 0.0, "sum": False, "noise": 0},
    "d2": {"hops": 3, "depots": 8, "invert": 0.0, "sum": False, "noise": 2},
    "d3": {"hops": 4, "depots": 11, "invert": 0.5, "sum": False, "noise": 4},
    "d4": {"hops": 6, "depots": 15, "invert": 0.5, "sum": True, "noise": 6},
}


def multihop(rng: random.Random, p: dict) -> tuple[str, str]:
    names = rng.sample(DEPOTS, p["depots"])
    route = names[: p["hops"] + 1]
    nxt = {route[i]: route[i + 1] for i in range(p["hops"])}
    for d in names:
        if d not in nxt:
            nxt[d] = rng.choice([o for o in names if o != d])
    pallets = {d: rng.randint(10, 99) for d in names}
    facts = []
    for d in names:
        if rng.random() < p["invert"]:
            facts.append(f"Depot {nxt[d]} is where depot {d} forwards its pallets.")
        else:
            facts.append(f"Depot {d} forwards its pallets to depot {nxt[d]}.")
        facts.append(f"Depot {d} keeps {pallets[d]} pallets.")
    for d in rng.sample(names, p["noise"]):
        facts.append(f"Depot {d} opened {rng.randint(2, 40)} years ago.")
    rng.shuffle(facts)
    start = route[0]
    if p["sum"]:
        q = (f"Start at depot {start} and follow the forwarding chain {p['hops']} times. "
             "What is the total number of pallets kept at all the depots on that route, "
             "counting the start and the end?")
        answer = sum(pallets[d] for d in route)
    else:
        q = (f"Start at depot {start} and follow the forwarding chain {p['hops']} times. "
             "How many pallets does the depot you end at keep?")
        answer = pallets[route[-1]]
    body = "Facts:\n" + "\n".join(facts) + "\n\n" + q
    return ask(body, "a whole number"), str(answer)


# --- short algorithms (workload: code) ---------------------------------------------------

CODE_TIERS = {
    "d1": {"templates": ("accumulate", "recur_linear")},
    "d2": {"templates": ("nested_count", "collatz")},
    "d3": {"templates": ("filter_map", "mode_letter", "window")},
    "d4": {"templates": ("stack", "recursion")},
}


def _code_accumulate(rng):
    a, k, n = rng.randint(1, 30), rng.randint(2, 9), rng.randint(4, 9)
    src = (f"def f(n):\n    total = {a}\n    for i in range(1, n + 1):\n"
           f"        total += i * {k}\n    return total\n")
    return src, f"f({n})"


def _code_recur_linear(rng):
    a, k, n = rng.randint(5, 20), rng.randint(1, 4), rng.randint(3, 6)
    src = (f"def f(n):\n    x = {a}\n    for _ in range(n):\n        x = x * 2 - {k}\n"
           "    return x\n")
    return src, f"f({n})"


def _code_nested_count(rng):
    m, n = rng.randint(3, 5), rng.randint(5, 8)
    r = rng.randint(0, m - 1)
    src = (f"def f(n):\n    count = 0\n    for i in range(n):\n        for j in range(i, n):\n"
           f"            if (i + j) % {m} == {r}:\n                count += 1\n"
           "    return count\n")
    return src, f"f({n})"


def _code_collatz(rng):
    n = rng.randint(6, 40)
    if run_program(_COLLATZ, f"f({n})") > CODE_MAX_STEPS:
        raise IllPosed("too many steps to trace at this tier")
    return _COLLATZ, f"f({n})"


CODE_MAX_STEPS = 30   # longest collatz trace the d2 tier asks for
_COLLATZ = ("def f(n):\n    steps = 0\n    while n != 1:\n        if n % 2 == 0:\n"
           "            n = n // 2\n        else:\n            n = 3 * n + 1\n"
           "        steps += 1\n    return steps\n")


def _code_filter_map(rng):
    m, k, t = rng.randint(3, 5), rng.randint(2, 4), rng.randint(20, 40)
    r = rng.randint(0, m - 1)
    xs = [rng.randint(1, 60) for _ in range(8)]
    s = rng.randint(1, 3)
    src = (f"def f(xs):\n    out = []\n    for x in xs:\n        if x % {m} == {r}:\n"
           f"            out.append(x * {k})\n        elif x > {t}:\n"
           f"            out.append(x - {t})\n    return sorted(out)[{s}:]\n")
    return src, f"f({xs!r})"


def _code_mode_letter(rng):
    s = "".join(rng.choice("abcd") for _ in range(rng.randint(10, 14)))
    src = ("def f(s):\n    counts = {}\n    best = s[0]\n    for ch in s:\n"
           "        counts[ch] = counts.get(ch, 0) + 1\n"
           "        if counts[ch] > counts[best]:\n            best = ch\n"
           "    return best + str(counts[best])\n")
    return src, f"f({s!r})"


def _code_window(rng):
    xs = [rng.randint(-9, 20) for _ in range(9)]
    w = rng.randint(2, 4)
    src = (f"def f(xs):\n    best = None\n    for i in range(len(xs) - {w} + 1):\n"
           f"        s = sum(xs[i:i + {w}])\n        if best is None or s > best:\n"
           "            best = s\n            at = i\n    return best * 10 + at\n")
    return src, f"f({xs!r})"


def _code_stack(rng):
    ops: list[str] = []
    depth = 0
    for _ in range(rng.randint(10, 13)):
        choices = ["push"] + (["dup"] if depth >= 1 else []) + (
            ["add", "mul", "sub", "swap"] if depth >= 2 else [])
        op = rng.choice(choices)
        if op == "push":
            ops.append(str(rng.randint(1, 9)))
            depth += 1
        else:
            ops.append(op)
            depth += {"dup": 1, "add": -1, "mul": -1, "sub": -1, "swap": 0}[op]
    src = ("def f(ops):\n    stack = []\n    for op in ops:\n        if op == \"dup\":\n"
           "            stack.append(stack[-1])\n        elif op == \"swap\":\n"
           "            stack[-1], stack[-2] = stack[-2], stack[-1]\n"
           "        elif op in (\"add\", \"sub\", \"mul\"):\n"
           "            b = stack.pop()\n            a = stack.pop()\n"
           "            if op == \"add\":\n                stack.append(a + b)\n"
           "            elif op == \"sub\":\n                stack.append(a - b)\n"
           "            else:\n                stack.append(a * b)\n"
           "        else:\n            stack.append(int(op))\n    return stack\n")
    return src, f"f({ops!r})"


def _code_recursion(rng):
    b, c, n = rng.randint(2, 3), rng.randint(2, 3), rng.randint(7, 10)
    src = (f"def f(n):\n    if n < {b}:\n        return n + 1\n"
           f"    return f(n - 1) + f(n - {c}) - n % 3\n")
    return src, f"f({n})"


CODE_TEMPLATES = {"accumulate": _code_accumulate, "recur_linear": _code_recur_linear,
                  "nested_count": _code_nested_count, "collatz": _code_collatz,
                  "filter_map": _code_filter_map, "mode_letter": _code_mode_letter,
                  "window": _code_window, "stack": _code_stack, "recursion": _code_recursion}


def run_program(src: str, call: str):
    """The solver for the code family: execute the generated program (our own text,
    never input) and evaluate the call."""
    scope: dict = {}
    exec(compile(src, "<hard_effort>", "exec"), scope)  # noqa: S102 - our own generated text
    return eval(call, scope)


def _render_value(v) -> str:
    if isinstance(v, bool) or not isinstance(v, (int, str, list)):
        raise IllPosed("unsupported return type")
    if isinstance(v, list):
        for x in v:
            _check_size(x)
        return repr(v)
    if isinstance(v, int):
        return str(_check_size(v))
    return v


def algorithmic(rng: random.Random, p: dict) -> tuple[str, str, dict]:
    name = rng.choice(p["templates"])
    src, call = CODE_TEMPLATES[name](rng)
    value = run_program(src, call)
    if (isinstance(value, list) and not value) or value == 0:
        raise IllPosed("empty or zero answer")
    body = f"```python\n{src}```\n\nWhat does `{call}` return?"
    hint = ("the returned value exactly as Python would print it (a list in square "
            "brackets, a string without quotes)")
    return ask(body, hint), _render_value(value), {"source": src, "call": call,
                                                   "template": name}


# --- table queries (workload: extraction) ------------------------------------------------

REGIONS = ("north", "south", "east", "west")
STATUSES = ("delivered", "in transit", "returned")

TABLE_TIERS = {
    "d1": {"rows": 6, "query": "region_total"},
    "d2": {"rows": 10, "query": "multi_count"},
    "d3": {"rows": 14, "query": "value_sum"},
    "d4": {"rows": 18, "query": "group_spread"},
}


def table_query(rng: random.Random, p: dict) -> tuple[str, str]:
    ids = rng.sample(range(1000, 10000), p["rows"])
    rows = [{"id": f"SH-{i}", "region": rng.choice(REGIONS), "status": rng.choice(STATUSES),
             "weight": rng.randint(1, 60), "qty": rng.randint(1, 400),
             "price": rng.randint(2, 30)} for i in ids]
    head = "id | region | status | weight_kg | quantity | unit_price_usd"
    table = "\n".join(f"{r['id']} | {r['region']} | {r['status']} | {r['weight']} | "
                      f"{r['qty']} | {r['price']}" for r in rows)
    region, status = rng.choice(REGIONS), rng.choice(STATUSES)
    w = rng.randint(15, 45)
    q = p["query"]
    if q == "region_total":
        question = f"What is the total quantity of all shipments to the {region} region?"
        answer = sum(r["qty"] for r in rows if r["region"] == region)
    elif q == "multi_count":
        # The region filter is stated first and alone, so only one reading is
        # natural: region AND (status OR weight), with an inclusive "or".
        question = (f"Consider only the shipments to the {region} region. How many of them "
                    f"either have status \"{status}\" or weigh more than {w} kilograms "
                    "(or both)?")
        answer = sum(1 for r in rows if r["region"] == region
                     and (r["status"] == status or r["weight"] > w))
    elif q == "value_sum":
        question = (f"For the shipments whose status is not \"{status}\" and that weigh at "
                    f"least {w} kilograms, what is the sum of quantity times unit price?")
        answer = sum(r["qty"] * r["price"] for r in rows
                     if r["status"] != status and r["weight"] >= w)
    else:
        totals = {g: sum(r["qty"] for r in rows if r["region"] == g and r["status"] == status
                         and r["weight"] > w) for g in REGIONS}
        question = (f"Consider only shipments with status \"{status}\" that weigh more than {w} "
                    "kilograms. Add up their quantity for each region; a region with no such "
                    "shipment has a total of 0. What is the largest region total minus the "
                    "smallest region total?")
        answer = max(totals.values()) - min(totals.values())
    if answer == 0:
        raise IllPosed("zero answer")
    body = f"Shipments:\n{head}\n{table}\n\n{question}"
    return ask(body, "a whole number"), str(_check_size(answer))


# --- assembly ----------------------------------------------------------------------------

FAMILIES = {  # family -> (workload, generator, tier parameters)
    "word_problem": ("arithmetic", word_problem, WORD_TIERS),
    "calendar": ("arithmetic", calendar, CAL_TIERS),
    "constraint": ("classification", constraint, CON_TIERS),
    "multihop": ("reading", multihop, HOP_TIERS),
    "algorithmic": ("code", algorithmic, CODE_TIERS),
    "table_query": ("extraction", table_query, TABLE_TIERS),
}


def generate(seed: int = SEED, per_cell: int = PER_CELL) -> list[dict]:
    """Cases with a private `_meta` (the solver's inputs, for tests); `build` strips it.
    Each (family, tier) cell draws from its own stream, seeded by name, so tuning one
    cell's parameters never changes another cell's cases."""
    cases = []
    for family, (workload, make, tiers) in FAMILIES.items():
        for tier in TIERS:
            rng = random.Random(f"{seed}:{family}:{tier}")
            made = 0
            draws = 0
            while made < per_cell:
                draws += 1
                if draws > MAX_DRAWS * per_cell:
                    raise RuntimeError(f"{family}/{tier}: cannot fill the cell; "
                                       "check its parameters")
                try:
                    out = make(rng, tiers[tier])
                except IllPosed:
                    continue
                prompt, answer = out[0], out[1]
                meta = out[2] if len(out) > 2 else {}
                made += 1
                cases.append({
                    "_meta": meta,
                    "app_policy": dict(APP_POLICY),
                    "expect_empty": False,
                    "grader": {"expected": answer, "kind": "final_answer"},
                    "id": f"h-{family}-{tier}-{made:02d}",
                    "messages": [{"content": prompt, "role": "user"}],
                    "tags": {"difficulty": tier, "family": family,
                             "placement": "onprem_only", "protection": "enforced",
                             "synthetic": True, "workload": workload},
                })
    return cases


def build(seed: int = SEED, per_cell: int = PER_CELL) -> list[dict]:
    return [{k: v for k, v in c.items() if k != "_meta"} for c in generate(seed, per_cell)]


def render(seed: int = SEED, per_cell: int = PER_CELL) -> str:
    return "".join(json.dumps(c, sort_keys=True, ensure_ascii=False) + "\n"
                   for c in build(seed, per_cell))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--seed", type=int, default=SEED)
    ap.add_argument("--per-cell", type=int, default=PER_CELL)
    ap.add_argument("--out", type=Path, default=OUT)
    ap.add_argument("--check", action="store_true", help="fail if --out is stale")
    a = ap.parse_args(argv)
    text = render(a.seed, a.per_cell)
    if a.check:
        if a.out.exists() and a.out.read_text() == text:
            return 0
        print(f"{a.out} is stale: run eval/suites/build_hard_effort.py", file=sys.stderr)
        return 1
    a.out.write_text(text)
    print(f"wrote {a.out} ({text.count(chr(10))} cases)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
