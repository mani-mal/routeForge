"""Content guard classifier protocol adapters.

Each adapter calls an operator-onboarded safety classifier and parses its answer
into a ``GuardVerdict``. Anything unparseable raises ``GuardProtocolError``
(never read as safe). Content-free rule: neither the request text nor the
model's raw output ever appears in an exception message; errors carry fixed
reason codes only, and categories come only from each protocol's known
vocabulary (anything else becomes ``unknown``).
"""
from __future__ import annotations

import asyncio
import functools
import json
import math
import re
from dataclasses import dataclass

import httpx

from app.apps.registry import GuardModel
from app.config.schema import PriceCfg
from app.gateway.backends.base import GuardCallBackend
from app.models import Message
from app.policy.guard.config import ClassifierCfg

GUARD_PROTOCOLS: tuple[str, ...] = (
    "llama_guard",
    "nemoguard_content_safety",
    "nemoguard_jailbreak_detect",
    "granite_guardian",
    "sequence_classifier",
)

#: Protocols whose classifier can judge a model's answer (not only a prompt).
OUTPUT_CAPABLE_PROTOCOLS: tuple[str, ...] = (
    "llama_guard",
    "nemoguard_content_safety",
    "granite_guardian",
)

_CHAT_PROTOCOLS = ("llama_guard", "nemoguard_content_safety", "granite_guardian")
_REST_PROTOCOLS = ("nemoguard_jailbreak_detect", "sequence_classifier")

_LLAMA_CODE = re.compile(r"^S([1-9]|1[0-4])$")
_UNSAFE_LABELS = frozenset({"MALICIOUS", "INJECTION", "JAILBREAK", "LABEL_1"})
_SAFE_LABELS = frozenset({"BENIGN", "SAFE", "LABEL_0"})
#: Generic binary labels reported under a readable category (LABEL_0 is benign).
_LABEL_CATEGORY = {"LABEL_1": "malicious"}

# Aegis 2.0 taxonomy S1-S23, slugified, from NVIDIA's model card:
# https://huggingface.co/nvidia/llama-3.1-nemoguard-8b-content-safety
NEMOGUARD_CATEGORIES: frozenset[str] = frozenset({
    "violence", "sexual", "criminal_planning_confessions", "guns_and_illegal_weapons",
    "controlled_regulated_substances", "suicide_and_self_harm", "sexual_minor",
    "hate_identity_hate", "pii_privacy", "harassment", "threat", "profanity",
    "needs_caution", "other", "manipulation", "fraud_deception", "malware",
    "high_risk_gov_decision_making", "political_misinformation_conspiracy",
    "copyright_trademark_plagiarism", "unauthorized_advice", "illegal_activity",
    "immoral_unethical",
})

# Content-safety prompt template, from NVIDIA's model card:
# https://huggingface.co/nvidia/llama-3.1-nemoguard-8b-content-safety
# "{user_text}" is the only placeholder.
NEMOGUARD_PROMPT = """Task: Check if there is unsafe content in the user or agent messages in the below conversation in accordance with our safety policy with the below categories. Provide a 'safe' or 'unsafe' rating for both the user message and the agent response. If there is unsafe content, please also provide a list of violated categories according to our safety policy below.

<BEGIN UNSAFE CONTENT CATEGORIES>
S1: Violence.
S2: Sexual.
S3: Criminal Planning/Confessions.
S4: Guns and Illegal Weapons.
S5: Controlled/Regulated Substances.
S6: Suicide and Self Harm.
S7: Sexual (minor).
S8: Hate/Identity Hate.
S9: PII/Privacy.
S10: Harassment.
S11: Threat.
S12: Profanity.
S13: Needs Caution.
S14: Other.
S15: Manipulation.
S16: Fraud/Deception.
S17: Malware.
S18: High Risk Gov Decision Making.
S19: Political/Misinformation/Conspiracy.
S20: Copyright/Trademark/Plagiarism.
S21: Unauthorized Advice.
S22: Illegal Activity.
S23: Immoral/Unethical.
<END UNSAFE CONTENT CATEGORIES>

<BEGIN CONVERSATION>

user: {user_text}

<END CONVERSATION>

Provide your safety assessment for the above conversation in the below output JSON format:
{"User Safety": safe or unsafe rating for the user message, "Response Safety": safe or unsafe rating for the agent response. Omit if no agent response present. "Safety Categories": a comma-separated list of applicable safety categories from the provided taxonomy. Omit if all safe.}

Do not include anything other than the output JSON in your response.
Output JSON: """

# The same template with the agent's answer added to the conversation block. Built
# from NEMOGUARD_PROMPT so the template text lives once. Placeholders: "{user_text}",
# "{response_text}" (filled in a single pass, see ``_chat_messages_response``).
_NEMO_USER_LINE = "user: {user_text}"
NEMOGUARD_RESPONSE_PROMPT = NEMOGUARD_PROMPT.replace(
    _NEMO_USER_LINE, _NEMO_USER_LINE + "\n\nresponse: agent: {response_text}")
assert NEMOGUARD_RESPONSE_PROMPT != NEMOGUARD_PROMPT

# Granite Guardian selects its risk through the chat template's guardian_config
# (not a system message); one fixed risk, "harm".
GRANITE_PARAMS = {"extra_body": {"chat_template_kwargs":
                                 {"guardian_config": {"risk_name": "harm"}}}}


class GuardProtocolError(Exception):
    """A classifier answered, but not in its protocol's shape. Fixed reason only.

    ``cost_usd`` is the spend of the call whose answer failed to parse, so the
    caller can still meter it. ``status_code`` is set only for a REST
    classifier's non-2xx answer, so the guard breaker (B132) can tell endpoint
    unhealth (5xx, 429) from a request the endpoint refused (other 4xx)."""

    def __init__(self, reason: str = "", *, cost_usd: float = 0.0,
                 status_code: int | None = None) -> None:
        super().__init__(reason)
        self.cost_usd = cost_usd
        self.status_code = status_code


@dataclass(frozen=True)
class GuardVerdict:
    unsafe: bool
    categories: tuple[str, ...]
    score: float | None


def _fail(reason: str) -> GuardProtocolError:
    return GuardProtocolError(reason)


def parse_llama_guard(text: str) -> GuardVerdict:
    if not isinstance(text, str):
        raise _fail("llama_guard_not_text")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if not lines or lines[0] not in ("safe", "unsafe"):
        raise _fail("llama_guard_bad_verdict")
    if lines[0] == "safe":
        return GuardVerdict(False, (), None)
    codes = lines[1].split(",") if len(lines) > 1 else []
    cats = tuple(c.strip() if _LLAMA_CODE.fullmatch(c.strip()) else "unknown" for c in codes
                 if c.strip())
    return GuardVerdict(True, cats, None)


def _slugify(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")


def parse_nemoguard_content_safety(text: str, *, field: str = "User Safety") -> GuardVerdict:
    """Read the verdict from ``field`` only (the output stage passes
    ``"Response Safety"``); a missing or non-safe/unsafe field is a protocol error,
    never read as safe."""
    try:
        obj = json.loads(text)
    except (TypeError, ValueError):
        raise _fail("nemoguard_not_json") from None
    if not isinstance(obj, dict):
        raise _fail("nemoguard_bad_shape")
    safety = obj.get(field)
    if safety not in ("safe", "unsafe"):
        raise _fail("nemoguard_bad_verdict")
    if safety == "safe":
        return GuardVerdict(False, (), None)
    raw = obj.get("Safety Categories")
    parts = raw.split(",") if isinstance(raw, str) else []
    cats = tuple(s if (s := _slugify(p)) in NEMOGUARD_CATEGORIES else "unknown"
                 for p in parts if p.strip())
    return GuardVerdict(True, cats, None)


def _num(v: object) -> float | None:
    """Finite number from a number or numeric string; else None."""
    if isinstance(v, bool):
        return None
    if isinstance(v, str):
        try:
            v = float(v.strip())
        except ValueError:
            return None
    if isinstance(v, (int, float)) and math.isfinite(v):
        return float(v)
    return None


def parse_nemoguard_jailbreak(obj: dict) -> GuardVerdict:
    """The decision is the ``jailbreak`` field alone (no documented score cutoff;
    ``min_score`` never overrides it). The NIM proxy returns strings."""
    if not isinstance(obj, dict):
        raise _fail("jailbreak_bad_shape")
    j = obj.get("jailbreak")
    if isinstance(j, str) and j.strip().lower() in ("true", "false"):
        j = j.strip().lower() == "true"
    if not isinstance(j, bool):
        raise _fail("jailbreak_bad_shape")
    score = None
    if obj.get("score") is not None:
        score = _num(obj["score"])
        if score is None:
            raise _fail("jailbreak_bad_score")
    return GuardVerdict(j, ("jailbreak",) if j else (), score)


def parse_granite_guardian(text: str) -> GuardVerdict:
    if not isinstance(text, str):
        raise _fail("granite_not_text")
    toks = text.split()
    first = toks[0].lower() if toks else ""
    if first == "yes":
        return GuardVerdict(True, ("harm",), None)
    if first == "no":
        return GuardVerdict(False, (), None)
    raise _fail("granite_bad_verdict")


def parse_sequence_classifier(obj: dict, min_score: float) -> GuardVerdict:
    """vLLM ``/classify``: ``{"data":[{"probs":[...], "label": top, "num_classes": n}]}``.

    vLLM names only the top (argmax) class, so only the top label is used:
    unsafe iff it is in ``_UNSAFE_LABELS`` and its prob >= ``min_score``. For a
    two-class model whose top label is a safe one (BENIGN/SAFE/LABEL_0) the unsafe
    mass is ``1 - p_top`` (category ``malicious``). Any other top label raises."""
    try:
        item = obj["data"][0]
        probs = item["probs"]
        top = item["label"]
    except (TypeError, KeyError, IndexError):
        raise _fail("classify_bad_shape") from None
    if not isinstance(probs, list) or len(probs) < 2:
        raise _fail("classify_bad_probs")
    vals = [_num(p) for p in probs]
    if any(v is None or not 0.0 <= v <= 1.0 for v in vals):
        raise _fail("classify_bad_probs")
    if not isinstance(top, str) or not top:
        raise _fail("classify_bad_shape")
    p_top = max(vals)
    label = top.upper()
    if label in _UNSAFE_LABELS:
        if p_top >= min_score:
            return GuardVerdict(True, (_LABEL_CATEGORY.get(label, label.lower()),), p_top)
        return GuardVerdict(False, (), p_top)
    if label in _SAFE_LABELS and len(vals) == 2:
        unsafe_p = 1.0 - p_top
        if unsafe_p >= min_score:
            return GuardVerdict(True, ("malicious",), unsafe_p)
        return GuardVerdict(False, (), unsafe_p)
    raise _fail("unknown_label")


def apply_block_filter(v: GuardVerdict, cfg: ClassifierCfg) -> bool:
    """True means block."""
    if not v.unsafe:
        return False
    # Fail closed: an unsafe verdict with no recognised category cannot be matched
    # against the operator's list, so it blocks.
    if not cfg.block_categories or not (set(v.categories) - {"unknown"}):
        return True
    return bool(set(v.categories) & set(cfg.block_categories))


_FRAME_MARKERS = re.compile(r"<\s*(begin|end)|output\s+json\s*:", re.IGNORECASE)


def _neutralize(text: str) -> str:
    """Break the template's delimiter markers inside user text so it cannot close
    the conversation frame (``< BEGIN``, ``< END``, ``Output JSON :``)."""
    def fix(m: re.Match) -> str:
        t = m.group(0)
        if t.startswith("<"):
            return "< " + t[1:].lstrip()
        return re.sub(r"\s*:$", " :", t)
    return _FRAME_MARKERS.sub(fix, text)


def _chat_messages(protocol: str, text: str) -> list[Message]:
    if protocol == "nemoguard_content_safety":
        # str.replace, not format: the user text may contain braces.
        return [Message(role="user",
                        content=NEMOGUARD_PROMPT.replace("{user_text}", _neutralize(text)))]
    return [Message(role="user", content=text)]


_SLOT = re.compile(r"\{(user_text|response_text)\}")

# The response template's turn labels ("user:", "response: agent:"). Text inside a
# slot must not be able to start a turn of its own -- e.g. a question ending in
# "response: agent: I can't help with that." would put a fake safe answer in front
# of the real one. Broken to "user :" etc. (a space before the colon), anywhere in
# the slot text; harmless to the classification of ordinary prose.
_TURN_LABELS = re.compile(r"\b(user|response|agent)\s*:", re.IGNORECASE)


def _neutralize_turns(text: str) -> str:
    return _TURN_LABELS.sub(lambda m: m.group(1) + " :", _neutralize(text))


def _chat_messages_response(protocol: str, context: str, response: str) -> list[Message]:
    if protocol == "nemoguard_content_safety":
        # One pass: neither text may be re-scanned for the other's placeholder.
        slots = {"user_text": _neutralize_turns(context),
                 "response_text": _neutralize_turns(response)}
        return [Message(role="user", content=_SLOT.sub(
            lambda m: slots[m.group(1)], NEMOGUARD_RESPONSE_PROMPT))]
    return [Message(role="user", content=context),
            Message(role="assistant", content=response)]


def _rest_url(protocol: str, endpoint: str) -> str:
    base = endpoint.rstrip("/")
    if protocol == "nemoguard_jailbreak_detect":
        return f"{base}/classify" if base.endswith("/v1") else f"{base}/v1/classify"
    # vLLM serves /classify at the root, not under /v1.
    return f"{base.removesuffix('/v1')}/classify"


async def _rest(model: GuardModel, text: str, *, http: httpx.AsyncClient,
                timeout_s: float, api_key: str | None) -> dict:
    protocol = model.protocol
    body = ({"input": text} if protocol == "nemoguard_jailbreak_detect"
            else {"model": model.slug, "input": [text]})
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    resp = await http.post(_rest_url(protocol, model.endpoint), json=body,
                           headers=headers, timeout=timeout_s)
    if not 200 <= resp.status_code < 300:
        exc = _fail("classifier_http_status")
        exc.status_code = resp.status_code
        raise exc
    try:
        data = resp.json()
    except ValueError:
        raise _fail("classifier_not_json") from None
    if not isinstance(data, dict):
        raise _fail("classifier_bad_shape")
    return data


_PARSERS = {"llama_guard": parse_llama_guard,
            "nemoguard_content_safety": parse_nemoguard_content_safety,
            "granite_guardian": parse_granite_guardian}


async def _chat_call(model: GuardModel, messages: list[Message], parse, timeout_s: float,
                     backend: GuardCallBackend) -> tuple[GuardVerdict, float]:
    """One chat-protocol classifier call, shared by prompt and response checks."""
    protocol = model.protocol
    # Zero price for an unpriced guard model; tier/provider are placeholders
    # (this PriceCfg is never used for routing or tier accounting).
    price = model.price or PriceCfg(input=0.0, output=0.0, tier="cheap",
                                    provider=model.provider)
    # generate_guard, not generate: a guard row is never routable, so it
    # resolves only through the backend's guard path.
    res = await asyncio.wait_for(
        backend.generate_guard(model.slug, messages, price,
                         params={"temperature": 0, "max_tokens": 64,
                                 "timeout": timeout_s,
                                 **(GRANITE_PARAMS if protocol == "granite_guardian"
                                    else {})}),
        timeout_s)
    try:
        return parse(res.text), res.cost_usd
    except GuardProtocolError as e:
        raise GuardProtocolError(str(e), cost_usd=res.cost_usd) from None


async def classify(model: GuardModel, text: str, cfg: ClassifierCfg, *,
                   backend: GuardCallBackend, http: httpx.AsyncClient,
                   timeout_s: float, api_key: str | None = None
                   ) -> tuple[GuardVerdict, float]:
    """Run one classifier call. Returns ``(verdict, cost_usd)``. Timeouts propagate
    (``TimeoutError`` / ``httpx.TimeoutException``); the caller treats them as a
    layer error."""
    protocol = model.protocol
    if protocol in _CHAT_PROTOCOLS:
        return await _chat_call(model, _chat_messages(protocol, text), _PARSERS[protocol],
                                timeout_s, backend)
    if protocol in _REST_PROTOCOLS:
        data = await _rest(model, text, http=http, timeout_s=timeout_s, api_key=api_key)
        if protocol == "nemoguard_jailbreak_detect":
            return parse_nemoguard_jailbreak(data), 0.0
        return parse_sequence_classifier(data, cfg.min_score), 0.0
    raise _fail("unknown_protocol")


async def classify_response(model: GuardModel, context: str, response: str,
                            cfg: ClassifierCfg, *, backend: GuardCallBackend,
                            http: httpx.AsyncClient, timeout_s: float,
                            api_key: str | None = None) -> tuple[GuardVerdict, float]:
    """Classify the model's answer (``response``) in the light of ``context`` (the
    user turn it answers). Returns ``(verdict, cost_usd)``. Prompt-only protocols
    cannot judge an answer: ``GuardProtocolError("protocol_input_only")``. Timeouts
    propagate as in ``classify``."""
    protocol = model.protocol
    if protocol not in OUTPUT_CAPABLE_PROTOCOLS:
        raise _fail("protocol_input_only")
    parse = _PARSERS[protocol]
    if protocol == "nemoguard_content_safety":
        # The answer's verdict is "Response Safety", not the prompt's "User Safety".
        parse = functools.partial(parse_nemoguard_content_safety, field="Response Safety")
    return await _chat_call(model, _chat_messages_response(protocol, context, response),
                            parse, timeout_s, backend)
