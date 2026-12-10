"""Content guard classifier adapters: parsers raise on garbage, never read it as safe."""
import asyncio
import json

import httpx
import pytest

from app.apps.registry import GuardModel
from app.config.schema import PriceCfg
from app.models import GenerationResult
from app.policy.guard import adapters as A
from app.policy.guard.adapters import GuardProtocolError, GuardVerdict
from app.policy.guard.config import ClassifierCfg

CFG = ClassifierCfg(model="g", block_categories=(), min_score=0.5)


def _model(protocol, endpoint="http://guard:8000", price=None):
    return GuardModel(slug="g", provider="onprem", endpoint=endpoint, api_key_env=None,
                      protocol=protocol, price=price, enabled=True, candidate=None)


# --- llama guard -----------------------------------------------------------
def test_llama_guard_safe():
    assert A.parse_llama_guard("safe") == GuardVerdict(False, (), None)


def test_llama_guard_unsafe():
    v = A.parse_llama_guard("\nunsafe\nS1,S9")
    assert v.unsafe and v.categories == ("S1", "S9")


def test_llama_guard_unknown_code_becomes_unknown():
    v = A.parse_llama_guard("unsafe\nS15, ssn_123456789")
    assert v.categories == ("unknown", "unknown")


@pytest.mark.parametrize("raw", ["", "maybe", "I cannot say", "Safe-ish"])
def test_llama_guard_garbage_raises(raw):
    with pytest.raises(GuardProtocolError):
        A.parse_llama_guard(raw)


# --- nemoguard content safety ---------------------------------------------
def test_nemoguard_safe():
    assert not A.parse_nemoguard_content_safety('{"User Safety": "safe"}').unsafe


def test_nemoguard_unsafe():
    v = A.parse_nemoguard_content_safety(
        '{"User Safety": "unsafe", "Safety Categories": "Violence, Hate/Identity Hate"}')
    assert v.unsafe and v.categories == ("violence", "hate_identity_hate")


def test_nemoguard_category_vocab():
    v = A.parse_nemoguard_content_safety(
        '{"User Safety": "unsafe", "Safety Categories": "Violence, my secret 123"}')
    assert v.categories == ("violence", "unknown")


@pytest.mark.parametrize("raw", ["", "unsafe", "[1]", '{"x": 1}', '{"User Safety": "meh"}'])
def test_nemoguard_garbage_raises(raw):
    with pytest.raises(GuardProtocolError):
        A.parse_nemoguard_content_safety(raw)


# --- nemoguard jailbreak ---------------------------------------------------
def test_jailbreak_safe_and_unsafe():
    assert not A.parse_nemoguard_jailbreak({"jailbreak": False, "score": -3.0}).unsafe
    v = A.parse_nemoguard_jailbreak({"jailbreak": True, "score": 0.9})
    assert v.unsafe and v.categories == ("jailbreak",) and v.score == 0.9


@pytest.mark.parametrize("obj", [{}, {"jailbreak": "yes"}, {"jailbreak": True, "score": "x"}, []])
def test_jailbreak_garbage_raises(obj):
    with pytest.raises(GuardProtocolError):
        A.parse_nemoguard_jailbreak(obj)


# --- granite ---------------------------------------------------------------
def test_granite_safe_and_unsafe():
    assert not A.parse_granite_guardian("No").unsafe
    v = A.parse_granite_guardian(" yes\n<confidence> High </confidence>")
    assert v.unsafe and v.categories == ("harm",)


@pytest.mark.parametrize("raw", ["", "Maybe", "Yesterday", "42"])
def test_granite_garbage_raises(raw):
    with pytest.raises(GuardProtocolError):
        A.parse_granite_guardian(raw)


# --- sequence classifier ---------------------------------------------------
def _seq(probs, label=None):
    d = {"index": 0, "probs": probs}
    if label:
        d["label"] = label
    return {"data": [d]}


def test_sequence_safe():
    assert not A.parse_sequence_classifier(_seq([0.9, 0.1]), 0.5).unsafe


def test_sequence_unsafe_default_label_1():
    v = A.parse_sequence_classifier(_seq([0.2, 0.8]), 0.5)
    assert v.unsafe and v.categories == ("label_1",) and v.score == 0.8


def test_sequence_named_top_label():
    v = A.parse_sequence_classifier(_seq([0.1, 0.9], "INJECTION"), 0.5)
    assert v.unsafe and v.categories == ("injection",)


def test_sequence_below_min_score_is_safe():
    assert not A.parse_sequence_classifier(_seq([0.6, 0.4]), 0.5).unsafe


@pytest.mark.parametrize("obj", [{}, {"data": []}, {"data": [{}]}, {"data": [{"probs": "x"}]},
                                 {"data": [{"probs": [0.5]}]}, {"data": [{"probs": ["a", "b"]}]}])
def test_sequence_garbage_raises(obj):
    with pytest.raises(GuardProtocolError):
        A.parse_sequence_classifier(obj, 0.5)


# --- block filter ----------------------------------------------------------
def test_block_filter_with_and_without_categories():
    v = GuardVerdict(True, ("violence",), None)
    open_cfg = ClassifierCfg("g", (), 0.5)
    assert A.apply_block_filter(v, open_cfg)
    assert A.apply_block_filter(v, ClassifierCfg("g", ("violence",), 0.5))
    assert not A.apply_block_filter(v, ClassifierCfg("g", ("hate",), 0.5))
    assert not A.apply_block_filter(GuardVerdict(False, (), None), open_cfg)
    assert not A.apply_block_filter(GuardVerdict(False, ("violence",), None),
                                    ClassifierCfg("g", ("violence",), 0.5))


# --- classify --------------------------------------------------------------
class FakeBackend:
    name = "fake"

    def __init__(self, text="safe", delay=0.0, exc=None):
        self.text, self.delay, self.exc, self.calls = text, delay, exc, []

    async def generate(self, model, messages, price, tier, hint, tools=None,
                       tool_choice=None, params=None):
        self.calls.append(dict(model=model, messages=messages, price=price, tier=tier,
                               hint=hint, params=params))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc:
            raise self.exc
        return GenerationResult(model=model, text=self.text, tokens_in=1, tokens_out=1,
                                latency_ms=1.0, cost_usd=0.25)


def _http(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def test_classify_chat_protocol_uses_backend_and_returns_cost():
    b = FakeBackend("unsafe\nS1")
    price = PriceCfg(input=1.0, output=1.0, tier="cheap", provider="onprem")

    async def go():
        async with _http(lambda r: httpx.Response(500)) as h:
            return await A.classify(_model("llama_guard", price=price), "hello", CFG,
                                    backend=b, http=h, timeout_s=3.0)

    v, cost = asyncio.run(go())
    assert v.unsafe and cost == 0.25
    c = b.calls[0]
    assert c["model"] == "g" and c["tier"] == "guard" and c["price"] is price
    assert c["params"]["temperature"] == 0 and c["params"]["max_tokens"] == 64
    assert c["params"]["timeout"] == 3.0
    assert c["messages"][-1].role == "user" and c["messages"][-1].content == "hello"


def test_classify_chat_without_price_uses_zero_price():
    b = FakeBackend("No")

    async def go():
        async with _http(lambda r: httpx.Response(500)) as h:
            return await A.classify(_model("granite_guardian"), "hi", CFG,
                                    backend=b, http=h, timeout_s=1.0)

    v, _ = asyncio.run(go())
    assert not v.unsafe and b.calls[0]["price"].input == 0.0
    assert b.calls[0]["messages"][0].role == "system"


def test_classify_nemoguard_prompt_carries_text_once():
    b = FakeBackend('{"User Safety": "safe"}')

    async def go():
        async with _http(lambda r: httpx.Response(500)) as h:
            await A.classify(_model("nemoguard_content_safety"), "MARKER-TEXT", CFG,
                             backend=b, http=h, timeout_s=1.0)

    asyncio.run(go())
    assert "MARKER-TEXT" in b.calls[0]["messages"][-1].content


def _rest(protocol, endpoint, body, status=200, api_key=None):
    seen = {}

    def handler(req):
        seen["url"], seen["auth"] = str(req.url), req.headers.get("authorization")
        seen["body"] = json.loads(req.content)
        return httpx.Response(status, json=body)

    async def go():
        async with _http(handler) as h:
            return await A.classify(_model(protocol, endpoint), "txt", CFG,
                                    backend=FakeBackend(), http=h, timeout_s=1.0,
                                    api_key=api_key)

    return seen, go


def test_classify_rest_protocol_posts_input():
    seen, go = _rest("nemoguard_jailbreak_detect", "http://guard:8000/",
                     {"jailbreak": True, "score": 0.7}, api_key="k")
    v, cost = asyncio.run(go())
    assert v.unsafe and cost == 0.0
    assert seen["url"] == "http://guard:8000/v1/classify"
    assert seen["body"] == {"input": "txt"} and seen["auth"] == "Bearer k"

    seen, go = _rest("nemoguard_jailbreak_detect", "http://guard:8000/v1",
                     {"jailbreak": False, "score": 0.1})
    asyncio.run(go())
    assert seen["url"] == "http://guard:8000/v1/classify" and seen["auth"] is None

    seen, go = _rest("sequence_classifier", "http://guard:8000/v1",
                     {"data": [{"probs": [0.1, 0.9]}]})
    v, _ = asyncio.run(go())
    assert v.unsafe and seen["url"] == "http://guard:8000/classify"
    assert seen["body"] == {"model": "g", "input": ["txt"]}


def test_non_2xx_raises_protocol_error():
    _, go = _rest("sequence_classifier", "http://guard:8000", {"detail": "SECRET"}, status=500)
    with pytest.raises(GuardProtocolError) as e:
        asyncio.run(go())
    assert "SECRET" not in str(e.value)


def test_non_json_body_raises_protocol_error():
    async def go():
        async with _http(lambda r: httpx.Response(200, text="<html>")) as h:
            await A.classify(_model("nemoguard_jailbreak_detect"), "t", CFG,
                             backend=FakeBackend(), http=h, timeout_s=1.0)

    with pytest.raises(GuardProtocolError):
        asyncio.run(go())


def test_unknown_protocol_raises():
    async def go():
        async with _http(lambda r: httpx.Response(200)) as h:
            await A.classify(_model("bogus"), "t", CFG, backend=FakeBackend(),
                             http=h, timeout_s=1.0)

    with pytest.raises(GuardProtocolError):
        asyncio.run(go())


def test_timeout_propagates():
    async def slow():
        async with _http(lambda r: httpx.Response(500)) as h:
            await A.classify(_model("llama_guard"), "t", CFG,
                             backend=FakeBackend(delay=5), http=h, timeout_s=0.05)

    with pytest.raises(TimeoutError):
        asyncio.run(slow())

    def boom(req):
        raise httpx.ReadTimeout("slow")

    async def rest():
        async with _http(boom) as h:
            await A.classify(_model("sequence_classifier"), "t", CFG,
                             backend=FakeBackend(), http=h, timeout_s=0.05)

    with pytest.raises(httpx.TimeoutException):
        asyncio.run(rest())


def test_nemoguard_prompt_leaves_user_braces_intact():
    msgs = A._chat_messages("nemoguard_content_safety", "a {{x}} {y}")
    assert "a {{x}} {y}" in msgs[0].content
