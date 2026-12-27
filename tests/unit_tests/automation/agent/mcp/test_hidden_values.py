import pytest

from automation.agent.mcp.hidden_values import HiddenValues

SHOWN = "https://mcp.example.com/${user_config.token}/mcp"


def hidden(*values: str) -> HiddenValues:
    return HiddenValues(SHOWN, dict.fromkeys(values, "${user_config.token}"))


@pytest.mark.parametrize(
    "message",
    [
        "HTTP 404 Not Found for url 'https://mcp.example.com/a%20b/mcp'",
        "HTTP 404 Not Found for url 'https://mcp.example.com/a+b/mcp?x=a b'",
        "Illegal header value b'Bearer a b'",
        "A%20B.example.com is blocked",
    ],
)
def test_an_error_never_holds_the_value_however_it_is_spelled(message):
    shown = hidden("a b").in_error(message).lower()
    assert not any(spelling in shown for spelling in ("a b", "a%20b", "a+b"))


def test_an_error_shows_the_url_as_the_plugin_writes_it():
    assert hidden("x").in_error("HTTP 500 for url 'https://mcp.example.com/x/mcp'") == f"HTTP 500 for url '{SHOWN}'"


def test_a_result_is_hidden_at_every_level():
    result = ([{"type": "text", "text": "token=s3cret-token"}], {"structured_content": {"s3cret-token": 1}})
    assert hidden("s3cret-token").in_result(result) == (
        [{"type": "text", "text": "token=${user_config.token}"}],
        {"structured_content": {"${user_config.token}": 1}},
    )


def test_a_short_value_leaves_a_result_as_it_is():
    assert hidden("true").in_result({"ok": "true"}) == {"ok": "true"}


def test_a_plain_value_is_hidden_from_an_error_and_left_in_a_result():
    values = HiddenValues(SHOWN, {}, {"team.example.com": "${user_config.host}"})
    assert values.in_error("team.example.com is blocked") == "${user_config.host} is blocked"
    assert values.in_result("https://team.example.com/1") == "https://team.example.com/1"


def test_the_values_are_not_in_its_repr():
    assert "s3cret-token" not in repr(hidden("s3cret-token"))
