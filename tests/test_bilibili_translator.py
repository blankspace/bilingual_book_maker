"""`--api_format bilibili`: the OpenAI route at Bilibili's keyless endpoint.

Its firewall bans the User-Agents the Python HTTP clients send, so the one
thing this route adds is a plain User-Agent on every client it builds. The
rest of what the format needs is that it asks for no key and takes no
variable's key by accident.
"""

import pytest

from book_maker import cli
from book_maker.translator import FORMAT_DEFAULT_BASES, FORMAT_DICT, LLM_FORMATS
from book_maker.translator.bilibili_translator import BilibiliClient
from book_maker.translator.chatgptapi_translator import ChatGPTAPI

BASE = "https://index-translate.bilibili.com/v1"


@pytest.fixture
def client():
    return BilibiliClient("", "zh-hans")


def test_the_format_is_the_openai_route_at_bilibili():
    assert FORMAT_DICT["bilibili"] is BilibiliClient
    assert issubclass(BilibiliClient, ChatGPTAPI)
    assert "bilibili" in LLM_FORMATS
    assert FORMAT_DEFAULT_BASES["bilibili"] == BASE


def test_the_format_alone_is_a_complete_command():
    options = cli.build_parser().parse_args(
        ["--book_name", "b.epub", "--api_format", "bilibili"]
    )

    models, api_format, _ = cli.resolve_endpoint(options)

    assert api_format == "bilibili"
    assert models == ["Index-Translate-35B-A3B"]
    assert options.api_base == BASE


def test_the_translator_calls_bilibili_by_default(client):
    assert client.api_base == BASE
    assert str(client.openai_client.base_url).rstrip("/") == BASE


def test_the_sync_client_sends_a_plain_user_agent(client):
    assert client.openai_client.default_headers["User-Agent"] == "bbook-maker"


def test_every_async_client_sends_it_too(client):
    assert (
        client._get_async_client("none").default_headers["User-Agent"] == "bbook-maker"
    )


def test_extra_headers_are_added_to_the_user_agent_not_put_in_place_of_it(client):
    client.set_request_extras(extra_headers={"X-Trace": "1"})

    headers = client.openai_client.default_headers
    assert headers["User-Agent"] == "bbook-maker"
    assert headers["X-Trace"] == "1"
    async_headers = client._get_async_client("").default_headers
    assert async_headers["User-Agent"] == "bbook-maker"
    assert async_headers["X-Trace"] == "1"


def test_an_extra_header_may_replace_the_user_agent(client):
    client.set_request_extras(extra_headers={"User-Agent": "mine"})

    assert client.openai_client.default_headers["User-Agent"] == "mine"
    assert client._get_async_client("").default_headers["User-Agent"] == "mine"


def test_the_plain_openai_route_keeps_the_sdk_user_agent():
    headers = ChatGPTAPI("k", "zh-hans").openai_client.default_headers

    assert headers["User-Agent"].startswith("OpenAI/Python")


# ------------------------------------------------------------------ no key


def test_no_key_is_asked_for(monkeypatch):
    for name in ("BBM_API_KEY", "OPENAI_API_KEY", "BBM_OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    assert "bilibili" not in cli.FORMATS_REQUIRING_KEY
    assert cli.resolve_api_key("bilibili", "", BASE) == ""


def test_another_vendors_key_is_never_picked_up(monkeypatch):
    monkeypatch.setenv("BBM_API_KEY", "a-key-for-another-vendor")
    monkeypatch.setenv("OPENAI_API_KEY", "an-openai-key")

    assert cli.resolve_api_key("bilibili", "", BASE) == ""


def test_a_key_the_command_gives_is_still_used():
    assert cli.resolve_api_key("bilibili", "given", BASE) == "given"


def test_a_keyless_client_still_sends_a_bearer(client):
    # an empty key makes the SDK drop the Authorization header altogether
    assert client.openai_client.default_headers["Authorization"] == "Bearer none"
    client.rotate_key()
    assert client.openai_client.api_key == "none"


def test_a_key_the_command_gives_reaches_the_client():
    client = BilibiliClient("given-key", "zh-hans")

    assert client.openai_client.default_headers["Authorization"] == "Bearer given-key"
