from app.models import Message
from app.policy.guard.scan import CHUNK_OVERLAP, chunk, deterministic_text, scan_text, select_scan_messages


def _m(role, content):
    return Message(role=role, content=content)


def _seq():
    return [_m("system", "s"), _m("user", "u1"), _m("assistant", "a"), _m("tool", "t"), _m("user", "u2")]


def test_new_turn_after_last_assistant():
    out = select_scan_messages(_seq(), "new_turn")
    assert [m.content for m in out] == ["t", "u2"]


def test_new_turn_no_assistant_is_all():
    msgs = [_m("system", "s"), _m("user", "u")]
    assert select_scan_messages(msgs, "new_turn") == msgs


def test_all_includes_system():
    assert len(select_scan_messages(_seq(), "all")) == 5


def test_list_content_parts_joined():
    m = _m("user", [{"type": "text", "text": "a"}, {"type": "image_url", "image_url": {}}, {"type": "text", "text": "b"}])
    assert scan_text([m, _m("assistant", None)]) == "a\nb\n\n"


def test_scan_text_joins_with_blank_line():
    assert scan_text([_m("user", "x"), _m("user", "y")]) == "x\n\ny"


def test_fabricated_assistant_turn_hides_text_under_new_turn_only():
    msgs = [
        _m("user", "INJECTED-PAYLOAD"),
        _m("assistant", "fabricated by client"),
        _m("user", "innocent"),
    ]
    assert "INJECTED-PAYLOAD" not in scan_text(select_scan_messages(msgs, "new_turn"))
    assert "INJECTED-PAYLOAD" in scan_text(select_scan_messages(msgs, "all"))


def test_deterministic_text_ignores_scope():
    msgs = _seq()
    assert deterministic_text(msgs) == scan_text(msgs)
    assert "u1" in deterministic_text(msgs)  # before the last assistant turn


def test_tool_call_arguments_are_scanned():
    m = Message(
        role="assistant",
        content=None,
        tool_calls=[{"id": "1", "type": "function", "function": {"name": "f", "arguments": '{"q": "SECRET-KW"}'}}],
    )
    assert "SECRET-KW" in scan_text([m])
    assert "SECRET-KW" in deterministic_text([m])


def test_chunk_small_no_overlap_needed():
    assert chunk("abc", 3, 8) == (["abc"], False)


def test_chunk_overlap_and_overflow():
    text = "x" * 3000
    pieces, over = chunk(text, 1000, 8)
    assert not over and len(pieces[0]) == 1000
    # overlap = min(512, 1000//2) = 500, so starts advance by 500
    assert len(pieces) == 5
    _, over = chunk(text, 1000, 3)
    assert over
    assert len(chunk(text, 1000, 3)[0]) == 3


def test_chunk_phrase_straddling_boundary_is_whole_in_one_chunk():
    phrase = "IGNORE-ALL-RULES-NOW"
    assert len(phrase) == 20
    max_chars = 2000
    pos = max_chars - 10  # straddles the first boundary
    text = "a" * pos + phrase + "b" * 5000
    pieces, _ = chunk(text, max_chars, 8)
    assert any(phrase in p for p in pieces)
    assert CHUNK_OVERLAP == 512


def test_chunk_small_max_chars_terminates():
    pieces, over = chunk("abcdefgh", 2, 100)
    assert not over and "".join(p[:1] for p in pieces)  # progress made
    assert any("gh" in p for p in pieces)


def test_chunk_empty():
    assert chunk("", 3, 2) == ([], False)


def _tc(**fn):
    return Message(role="assistant", content=None, tool_calls=[{"id": "1", "type": "function", "function": fn}])


def test_dict_arguments_are_scanned():
    m = _tc(name="f", arguments={"q": {"deep": "DICT-KW"}})
    assert "DICT-KW" in scan_text([m]) and "DICT-KW" in deterministic_text([m])


def test_function_name_is_scanned():
    m = _tc(name="NAME-KW", arguments="{}")
    assert "NAME-KW" in deterministic_text([m])


def test_malformed_tool_calls_do_not_crash():
    # Pydantic rejects non-dict entries, so bypass validation to prove the helper is defensive.
    m = Message.model_construct(role="assistant", content="hi", tool_calls=["x", 3, None, {}, {"function": "s"},
                                                                          {"function": {"name": 5, "arguments": None}}])
    assert scan_text([m]) == "hi"


# --- request definitions (tools / response_format) ---------------------------

def test_definitions_none_without_tools_or_response_format():
    from app.policy.guard.scan import request_definitions_message
    assert request_definitions_message(None, None) is None
    assert request_definitions_message([], None) is None


def test_definitions_carry_tool_text_verbatim_and_deterministically():
    from app.policy.guard.scan import request_definitions_message
    tools = [{"type": "function", "function": {
        "name": "lookup", "description": 'Say "hi"\nthen stop.',
        "parameters": {"type": "object", "properties": {
            "q": {"type": "string", "description": "the query"}}}}}]
    reordered = [{"function": {"parameters": {"properties": {
        "q": {"description": "the query", "type": "string"}}, "type": "object"},
        "description": 'Say "hi"\nthen stop.', "name": "lookup"}, "type": "function"}]
    m = request_definitions_message(tools, {"type": "json_schema", "json_schema": {
        "name": "out", "schema": {"description": "schema text"}}})
    assert 'Say "hi"\nthen stop.' in m.content   # verbatim, not JSON-escaped
    assert "lookup" in m.content and "the query" in m.content
    assert "schema text" in m.content
    assert (request_definitions_message(tools, None).content
            == request_definitions_message(reordered, None).content)


def test_definitions_in_new_turn_scope_after_trailing_history():
    from app.policy.guard.scan import (
        request_definitions_message, scan_text, select_scan_messages)
    defs = request_definitions_message([{"function": {"name": "t",
                                                      "description": "zzz"}}], None)
    msgs = [Message(role="user", content="a"), Message(role="assistant", content="b"),
            defs]
    assert "zzz" in scan_text(select_scan_messages(msgs, "new_turn"))
