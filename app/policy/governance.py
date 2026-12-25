"""B95: the per-call raise-only governance narrowing (`x-routeforge-governance`).

A client -- typically a harness whose own controller has left its stable
state -- sends a STATE LABEL and the narrowings it requests from a fixed
vocabulary. RouteForge records the label (it does not verify the controller's
state) and folds the narrowings into the policy context at step 3, as a
declared, raise-only cross-axis input (CLAUDE.md rule 2a). A hint can only
narrow, so a client that lies can only restrict itself.

Grammar (strict; a subset modelled on an RFC 8941 dictionary -- no quoted
strings, no parameters, lower-case keys)::

    x-routeforge-governance: state=<label>[, <narrowing>]*
    narrowing = placement=onprem_only | max_tier=(cheap|mid|frontier)
              | require_verification | no_cache
    label     = ALPHA *63( ALPHA / DIGIT / "." / "_" / ":" / "-" )

`state` is required and every key appears at most once; member order is
free. Anything else -- an empty value, an unknown or duplicate key, a bad
value, a flag with a value, a valued key without one, an over-long value, two
header instances -- raises `GovernanceHintError` (422, B49 envelope). It is
never dropped and never ignored. Error messages name the fault, never the
offending value: a header is client input and may carry anything.

There is no "hold" narrowing: a task the harness has stopped simply does not
call. Holds, approvals and tool gating are the harness's job.

This module is pure -- no I/O, nothing external -- so parsing it in the route
before the gate leaves rule 1's ordering untouched.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field, replace

from app.policy.enums import TIERS

#: The narrowing NAMES an app may opt into (`AppPolicy.governance_narrowings`),
#: in canonical order -- the order `GovernanceHint.narrowing` renders in.
NARROWINGS: tuple[str, ...] = ("placement", "max_tier", "require_verification", "no_cache")

MAX_HEADER_LEN = 256
HEADER = "x-routeforge-governance"

CODE_INVALID = "invalid_governance_hint"
CODE_NOT_PERMITTED = "governance_hint_not_permitted"

_LABEL = re.compile(r"[A-Za-z][A-Za-z0-9._:-]{0,63}")
# At most this many digits in a label, in total: enough for "s1", "v2.10" or a
# year, too few for an SSN, a phone number, a card or an account number. A
# label is a state NAME, never an identifier.
MAX_LABEL_DIGITS = 4
# The recorded label's width: `routing_outcomes.governance_state` is
# VARCHAR(64), and a redaction placeholder (`<CUSTOMER_NUMBER_1>`) can make
# the redacted label longer than the 64 characters the grammar admits.
MAX_RECORDED_LEN = 64
_KEY = re.compile(r"[a-z][a-z0-9_]*")
_VALUED = {"state", "placement", "max_tier"}
_FLAGS = {"require_verification", "no_cache"}


class GovernanceHintError(Exception):
    """An unparseable or unpermitted hint. `code` is the B49 error code."""

    def __init__(self, message: str, code: str = CODE_INVALID) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class GovernanceHint:
    """One accepted hint. Content-free: a validated label and enums."""

    state: str
    onprem_only: bool = False
    max_tier: str | None = None
    require_verification: bool = False
    no_cache: bool = False
    # The label as every sink records it, set once by the gate
    # (`recorded_with`). None = no detector ran for this request: the label is
    # then recorded as the grammar admitted it (client metadata). Not part of
    # equality -- two hints that asked for the same thing are the same hint.
    recorded: str | None = field(default=None, compare=False)

    @property
    def narrowing(self) -> tuple[str, ...]:
        """The canonical record of what was requested, in vocabulary order.
        What `sp.governance_narrowing` and `routing_outcomes` store, and what
        B97 replays."""
        out: list[str] = []
        if self.onprem_only:
            out.append("placement=onprem_only")
        if self.max_tier is not None:
            out.append(f"max_tier={self.max_tier}")
        if self.require_verification:
            out.append("require_verification")
        if self.no_cache:
            out.append("no_cache")
        return tuple(out)

    @property
    def names(self) -> frozenset[str]:
        """The narrowing NAMES requested -- what the app's opt-in is checked
        against."""
        return frozenset(t.split("=", 1)[0] for t in self.narrowing)

    @property
    def recorded_state(self) -> str:
        """The ONE label value the response block, the outcome row, the trace
        and `version()` all carry: the gate's redaction (`recorded_with`) when
        a detector ran, else the grammar-checked label as sent."""
        return self.recorded if self.recorded is not None else self.state

    def recorded_with(self, detector, recognizers=None) -> "GovernanceHint":
        """This hint with its label redacted by the request's OWN effective
        detector -- the detector the gate just ran, the app's custom
        recognizers included -- through the same `redacted_copy` path the
        trace exporter uses for request content, then cut to the column width.

        Called inside `Gate.evaluate`, which the pipeline already runs on the
        detector executor when the detector needs it -- never on the event
        loop for a Presidio detector. When no detector ran (the NullDetector:
        detection off and no consumer needs one) the label stays as the
        grammar admitted it: letter-first, at most 4 digits.

        `recognizers` are the app's custom recognizers, passed to
        `redacted_copy` exactly as the exporter passes them, so a type the
        app exempts at intake is still redacted here: the label is never
        redacted less strictly than telemetry."""
        from app.obs.redact import redacted_copy
        from app.policy.detectors import detection_ran
        if detector is None or not detection_ran(detector):
            return replace(self, recorded=None)
        return replace(self, recorded=redacted_copy(self.state, detector, recognizers)[:MAX_RECORDED_LEN])

    def render(self) -> str:
        """The canonical header value (re-parses to an equal hint)."""
        return ", ".join((f"state={self.state}",) + self.narrowing)

    def version(self, app_policy_version: str) -> str:
        """The per-request policy version: the app's version with this hint
        folded in. NOT `app_policy_version`, which is per-app."""
        blob = json.dumps({"app_policy_version": app_policy_version,
                           "governance_state": self.recorded_state,
                           "governance_narrowing": list(self.narrowing)},
                          sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


def parse_governance(values: list[str]) -> GovernanceHint | None:
    """Parse every instance of the header (`request.headers.getlist`).

    `[]` (no header) is `None`: no hint, no change. Anything else is either a
    `GovernanceHint` or a `GovernanceHintError`."""
    if not values:
        return None
    if len(values) > 1:
        raise GovernanceHintError(f"{HEADER}: send the header once")
    raw = values[0]
    if len(raw) > MAX_HEADER_LEN:
        raise GovernanceHintError(f"{HEADER}: longer than {MAX_HEADER_LEN} characters")
    if not raw.strip():
        raise GovernanceHintError(f"{HEADER}: empty value")
    seen: dict[str, str | None] = {}
    for i, member in enumerate(raw.split(",")):
        member = member.strip(" \t")
        if not member:
            raise GovernanceHintError(f"{HEADER}: empty member at position {i}")
        key, eq, value = member.partition("=")
        if not _KEY.fullmatch(key) or key not in _VALUED | _FLAGS:
            raise GovernanceHintError(
                f"{HEADER}: unknown key at position {i}; allowed: "
                f"state, {', '.join(NARROWINGS)}")
        if key in seen:
            raise GovernanceHintError(f"{HEADER}: duplicate key {key!r}")
        if key in _FLAGS:
            if eq:
                raise GovernanceHintError(f"{HEADER}: {key!r} is a flag and takes no value")
            seen[key] = None
            continue
        if not eq or not value:
            raise GovernanceHintError(f"{HEADER}: {key!r} needs a value")
        seen[key] = value
    state = seen.get("state")
    if state is None:
        raise GovernanceHintError(f"{HEADER}: 'state' is required")
    if not _LABEL.fullmatch(state) or sum(ch.isdigit() for ch in state) > MAX_LABEL_DIGITS:
        raise GovernanceHintError(
            f"{HEADER}: 'state' must be 1-64 characters, start with a letter, use "
            f"only letters, digits and . _ : -, and contain at most {MAX_LABEL_DIGITS} "
            "digits")
    placement = seen.get("placement")
    if "placement" in seen and placement != "onprem_only":
        raise GovernanceHintError(
            f"{HEADER}: 'placement' can only narrow, to 'onprem_only'")
    max_tier = seen.get("max_tier")
    if "max_tier" in seen and max_tier not in TIERS:
        raise GovernanceHintError(
            f"{HEADER}: 'max_tier' must be one of {', '.join(TIERS)}")
    return GovernanceHint(
        state=state,
        onprem_only="placement" in seen,
        max_tier=max_tier,
        require_verification="require_verification" in seen,
        no_cache="no_cache" in seen)


def permitted_or_raise(hint: GovernanceHint | None,
                       allowed: frozenset[str] | None) -> None:
    """The per-app opt-in. `allowed is None`: the app has not opted in, so a
    header is refused (a client must learn it is not protected; an app that
    does not opt in and sends no header sees no change). An empty set records
    the state but refuses every narrowing. Otherwise every requested name must
    be in the set -- an unpermitted narrowing is refused, never dropped."""
    if hint is None:
        return
    if allowed is None:
        raise GovernanceHintError(
            f"{HEADER}: this application has not opted in to governance hints "
            "(an administrator sets governance_narrowings on its policy)",
            code=CODE_NOT_PERMITTED)
    refused = sorted(hint.names - allowed, key=NARROWINGS.index)
    if refused:
        raise GovernanceHintError(
            f"{HEADER}: narrowing(s) {', '.join(refused)} not permitted for this "
            f"application (permitted: {', '.join(sorted(allowed, key=NARROWINGS.index)) or 'none'})",
            code=CODE_NOT_PERMITTED)


def resolve_opt_in(value) -> tuple[frozenset[str] | None, bool]:
    """A stored `governance_narrowings` column -> `(allowed, parsed)`.
    `None` is "not opted in". Anything unparseable denies to the protective
    end for THIS feature -- not opted in, so every header is refused -- and
    reports `parsed=False` so a validator can refuse the write."""
    if value is None:
        return None, True
    if not isinstance(value, (list, tuple, frozenset, set)):
        return None, False
    names = list(value)
    if not all(isinstance(n, str) and n in NARROWINGS for n in names) \
            or len(set(names)) != len(names):
        return None, False
    return frozenset(names), True


def hint_from_record(state: str, narrowing) -> GovernanceHint:
    """A hint rebuilt from what the outcome row (or a B97 scenario) RECORDS:
    a label and a canonical narrowing list. Strict -- the narrowings go
    through `parse_governance`, so an unknown, duplicate or malformed one
    raises `GovernanceHintError`. The label is NOT re-validated against the
    grammar: a recorded label was already redacted by the gate and may carry a
    placeholder (`<CUSTOMER_NUMBER_1>`)."""
    if not isinstance(narrowing, (list, tuple)) or not all(isinstance(t, str) for t in narrowing):
        raise GovernanceHintError("governance narrowing must be a list of strings")
    if any("," in t or ";" in t for t in narrowing):
        raise GovernanceHintError("governance narrowing items must be one token each")
    hint = parse_governance([", ".join(("state=x", *narrowing))])
    return replace(hint, state=state)


def merge_hints(base: GovernanceHint | None, extra: GovernanceHint) -> GovernanceHint:
    """`base` (what a call recorded) with `extra` (what a forecast adds): the
    union of the narrowings, the tighter `max_tier`, `base`'s label. Raise-only,
    like the live fold -- `extra` can never loosen what `base` asked for."""
    if base is None:
        return extra
    tiers = [t for t in (base.max_tier, extra.max_tier) if t is not None]
    return replace(base,
                   onprem_only=base.onprem_only or extra.onprem_only,
                   max_tier=min(tiers, key=TIERS.index) if tiers else None,
                   require_verification=base.require_verification or extra.require_verification,
                   no_cache=base.no_cache or extra.no_cache)
