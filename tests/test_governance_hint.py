"""B95: the `x-routeforge-governance` header grammar (app/policy/governance.py).

Strict by design: anything off-grammar raises `GovernanceHintError` (the
route maps it to a 422 in the B49 envelope). Nothing is ever dropped or
ignored -- a client that asked for a narrowing and was silently not given it
would believe it is protected when it is not."""
from __future__ import annotations

import pytest
from hypothesis import given, settings as hsettings, strategies as st

from app.policy.governance import (
    GovernanceHint, GovernanceHintError, MAX_HEADER_LEN, NARROWINGS, parse_governance,
    permitted_or_raise)


def test_state_only():
    h = parse_governance(["state=M"])
    assert h == GovernanceHint(state="M")
    assert h.narrowing == ()


def test_every_narrowing_in_canonical_order():
    h = parse_governance(
        ["no_cache, max_tier=cheap ,state=meta.cog-2, require_verification,"
         " placement=onprem_only"])
    assert h.state == "meta.cog-2"
    assert h.onprem_only and h.require_verification and h.no_cache
    assert h.max_tier == "cheap"
    assert h.narrowing == ("placement=onprem_only", "max_tier=cheap",
                           "require_verification", "no_cache")
    assert h.names == frozenset(NARROWINGS)


def test_absent_header_is_none():
    assert parse_governance([]) is None


@pytest.mark.parametrize("raw", [
    "",                                   # present but empty
    "   ",
    "placement=onprem_only",              # no state
    "state=",                             # valued key without value
    "state",                              # valued key as a flag
    "state=1abc",                         # must start with a letter
    "state=482-73-1946",                  # an SSN-shaped label is refused
    "state=a482-73-1946",                 # ... even behind a letter: > 4 digits (M1)
    "state=s12345",                       # at most 4 digits in total
    "state=a1.2.3.4.5",
    "state=card4111-1111",
    "state=has space",
    "state=" + "a" * 65,                  # label too long
    "state=M, state=R",                   # duplicate key
    "state=M, placement=any",             # placement can only narrow to onprem_only
    "state=M, placement=private_cloud_ok",
    "state=M, placement",
    "state=M, max_tier=strong",           # no such tier
    "state=M, max_tier=CHEAP",            # case-sensitive vocabulary
    "state=M, max_tier",
    "state=M, require_verification=true", # a flag carries no value
    "state=M, no_cache=1",
    "state=M, hold",                      # unknown narrowing (no hold state here)
    "state=M, widen=any",
    "state=M,,no_cache",                  # empty member
    "state=M, no_cache,",
    'state="M"',                          # no quoted strings
    "state=M; no_cache",                  # no parameters
    "State=M",                            # keys are lower case
    "state=M, " + "no_cache, " * 40,      # duplicates / too long
])
def test_off_grammar_fails_closed(raw):
    with pytest.raises(GovernanceHintError):
        parse_governance([raw])


@pytest.mark.parametrize("label", ["s1234", "a1.2.3.4", "phase2:v10", "M"])
def test_up_to_four_digits_is_accepted(label):
    assert parse_governance([f"state={label}"]).state == label


def test_too_long_header_fails_closed():
    raw = "state=" + "a" * 60 + ", no_cache" + " " * (MAX_HEADER_LEN)
    with pytest.raises(GovernanceHintError):
        parse_governance([raw])


def test_two_header_instances_fail_closed():
    with pytest.raises(GovernanceHintError):
        parse_governance(["state=M", "no_cache"])


def test_error_message_never_echoes_the_value():
    with pytest.raises(GovernanceHintError) as e:
        parse_governance(["state=M, secretword=abc"])
    assert "secretword" not in str(e.value) and "abc" not in str(e.value)


# --- the per-app opt-in --------------------------------------------------------

def test_not_opted_in_refuses_any_header():
    with pytest.raises(GovernanceHintError) as e:
        permitted_or_raise(parse_governance(["state=M"]), None)
    assert e.value.code == "governance_hint_not_permitted"


def test_empty_opt_in_records_state_but_refuses_narrowings():
    permitted_or_raise(parse_governance(["state=M"]), frozenset())
    with pytest.raises(GovernanceHintError) as e:
        permitted_or_raise(parse_governance(["state=M, no_cache"]), frozenset())
    assert "no_cache" in str(e.value)


def test_opt_in_subset():
    allowed = frozenset({"placement", "max_tier"})
    permitted_or_raise(parse_governance(["state=M, placement=onprem_only, max_tier=mid"]),
                       allowed)
    with pytest.raises(GovernanceHintError) as e:
        permitted_or_raise(parse_governance(["state=M, require_verification"]), allowed)
    assert e.value.code == "governance_hint_not_permitted"


def test_absent_header_is_always_permitted():
    permitted_or_raise(None, None)


# --- properties ------------------------------------------------------------------

_MEMBERS = ["placement=onprem_only", "max_tier=cheap", "max_tier=mid",
            "max_tier=frontier", "require_verification", "no_cache"]


@hsettings(max_examples=300, deadline=None)
@given(st.text(max_size=120))
def test_any_text_parses_or_raises_never_invents(raw):
    try:
        h = parse_governance([raw])
    except GovernanceHintError:
        return
    assert h is not None
    for token in h.narrowing:
        key = token.split("=", 1)[0]
        assert key in raw          # never a narrowing the client did not send
    # canonical rendering round-trips
    assert parse_governance([h.render()]) == h


@hsettings(max_examples=200, deadline=None)
@given(st.lists(st.sampled_from(_MEMBERS), unique_by=lambda m: m.split("=")[0]),
       st.permutations(range(6)))
def test_valid_members_in_any_order_round_trip(members, perm):
    ordered = ["state=S1"] + [members[i] for i in perm if i < len(members)]
    h = parse_governance([", ".join(ordered)])
    assert set(h.narrowing) == set(members)
    assert parse_governance([h.render()]) == h
