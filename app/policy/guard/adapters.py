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
import json
import re
from dataclasses import dataclass

import httpx

from app.apps.registry import GuardModel
from app.config.schema import PriceCfg
from app.gateway.backends.base import InferenceBackend
from app.models import Message
from app.policy.guard.config import ClassifierCfg

GUARD_PROTOCOLS: tuple[str, ...] = (
    "llama_guard",
    "nemoguard_content_safety",
    "nemoguard_jailbreak_detect",
    "granite_guardian",
    "sequence_classifier",
)

_CHAT_PROTOCOLS = ("llama_guard", "nemoguard_content_safety", "granite_guardian")
_REST_PROTOCOLS = ("nemoguard_jailbreak_detect", "sequence_classifier")

_LLAMA_CODE = re.compile(r"^S([1-9]|1[0-4])$")
_UNSAFE_LABELS = frozenset({"MALICIOUS", "INJECTION", "JAILBREAK", "LABEL_1"})

# Aegis 2.0 taxonomy, slugified, from NVIDIA's model card:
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

# Content-safety prompt template, copied from NVIDIA's model card (verify against it
# before relying on exact wording):
# https://huggingface.co/nvidia/llama-3.1-nemoguard-8b-content-safety
# The category list below is the card's; "{user_text}" is the only placeholder.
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

# Granite Guardian takes the risk name from the system turn; one fixed risk, "harm".
GRANITE_SYSTEM = "harm"


class GuardProtocolError(Exception):
    """A classifier answered, but not in its protocol's shape. Fixed reason only."""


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


def parse_nemoguard_content_safety(text: str) -> GuardVerdict:
    try:
        obj = json.loads(text)
    except (TypeError, ValueError):
        raise _fail("nemoguard_not_json") from None
    if not isinstance(obj, dict):
        raise _fail("nemoguard_bad_shape")
    safety = obj.get("User Safety")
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
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def parse_nemoguard_jailbreak(obj: dict) -> GuardVerdict:
    if not isinstance(obj, dict) or not isinstance(obj.get("jailbreak"), bool):
        raise _fail("jailbreak_bad_shape")
    score = _num(obj.get("score"))
    if score is None:
        raise _fail("jailbreak_bad_score")
    if not obj["jailbreak"]:
        return GuardVerdict(False, (), score)
    return GuardVerdict(True, ("jailbreak",), score)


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
    """vLLM ``/classify``: ``{"data":[{"probs":[...], "label": top_label}]}``.

    vLLM returns the full ``probs`` vector but names only the top ``label`` (from
    the model's id2label). Index ``i`` is ``LABEL_i`` unless it is the argmax, in
    which case the returned ``label`` names it. Prompt Guard 2 style models put
    the malicious class at index 1 (``LABEL_1``)."""
    try:
        item = obj["data"][0]
        probs = item["probs"]
    except (TypeError, KeyError, IndexError):
        raise _fail("classify_bad_shape") from None
    if (not isinstance(probs, list) or len(probs) < 2
            or any(_num(p) is None for p in probs)):
        raise _fail("classify_bad_probs")
    names = [f"LABEL_{i}" for i in range(len(probs))]
    top = item.get("label")
    if isinstance(top, str) and top:
        names[max(range(len(probs)), key=lambda i: probs[i])] = top.upper()
    hits = [(float(p), n) for p, n in zip(probs, names) if n in _UNSAFE_LABELS and p >= min_score]
    if not hits:
        return GuardVerdict(False, (), max((float(p) for p, n in zip(probs, names)
                                            if n in _UNSAFE_LABELS), default=None))
    score, label = max(hits)
    return GuardVerdict(True, (label.lower(),), score)


def apply_block_filter(v: GuardVerdict, cfg: ClassifierCfg) -> bool:
    """True means block."""
    if not v.unsafe:
        return False
    if not cfg.block_categories:
        return True
    return bool(set(v.categories) & set(cfg.block_categories))


def _chat_messages(protocol: str, text: str) -> list[Message]:
    if protocol == "nemoguard_content_safety":
        # str.replace, not format: the user text may contain braces.
        return [Message(role="user",
                        content=NEMOGUARD_PROMPT.replace("{user_text}", text))]
    if protocol == "granite_guardian":
        return [Message(role="system", content=GRANITE_SYSTEM),
                Message(role="user", content=text)]
    return [Message(role="user", content=text)]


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
    headers = {"Authorization": f"Bearer {api_key}"} if api_key is not None else {}
    resp = await http.post(_rest_url(protocol, model.endpoint), json=body,
                           headers=headers, timeout=timeout_s)
    if not 200 <= resp.status_code < 300:
        raise _fail("classifier_http_status")
    try:
        data = resp.json()
    except ValueError:
        raise _fail("classifier_not_json") from None
    if not isinstance(data, dict):
        raise _fail("classifier_bad_shape")
    return data


async def classify(model: GuardModel, text: str, cfg: ClassifierCfg, *,
                   backend: InferenceBackend, http: httpx.AsyncClient,
                   timeout_s: float, api_key: str | None = None
                   ) -> tuple[GuardVerdict, float]:
    """Run one classifier call. Returns ``(verdict, cost_usd)``. Timeouts propagate
    (``TimeoutError`` / ``httpx.TimeoutException``); the caller treats them as a
    layer error."""
    protocol = model.protocol
    if protocol in _CHAT_PROTOCOLS:
        price = model.price or PriceCfg(input=0.0, output=0.0, tier="cheap",
                                        provider=model.provider)
        res = await asyncio.wait_for(
            backend.generate(model.slug, _chat_messages(protocol, text), price,
                             tier="guard", hint={},
                             params={"temperature": 0, "max_tokens": 64,
                                     "timeout": timeout_s}),
            timeout_s)
        parse = {"llama_guard": parse_llama_guard,
                 "nemoguard_content_safety": parse_nemoguard_content_safety,
                 "granite_guardian": parse_granite_guardian}[protocol]
        return parse(res.text), res.cost_usd
    if protocol in _REST_PROTOCOLS:
        data = await _rest(model, text, http=http, timeout_s=timeout_s, api_key=api_key)
        if protocol == "nemoguard_jailbreak_detect":
            return parse_nemoguard_jailbreak(data), 0.0
        return parse_sequence_classifier(data, cfg.min_score), 0.0
    raise _fail("unknown_protocol")
