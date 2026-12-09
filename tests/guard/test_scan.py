from app.models import Message
from app.policy.guard.scan import chunk, scan_text, select_scan_messages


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


def test_chunk_exact_boundary():
    assert chunk("abcdef", 3, 8) == (["abc", "def"], False)
    assert chunk("abcdefg", 3, 8) == (["abc", "def", "g"], False)


def test_chunk_overflow_flag():
    assert chunk("abcdefg", 3, 2) == (["abc", "def"], True)
    assert chunk("abcdef", 3, 2) == (["abc", "def"], False)


def test_chunk_empty():
    assert chunk("", 3, 2) == ([], False)
