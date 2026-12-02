"""The doubao route with only its HTTP requests answered offline.

Doubao is a private web endpoint behind a signed-in session, so nothing here
can touch it: `requests.post` is replaced by a script that answers the launch
and translate calls the way the service does (server-sent events, or a plain
JSON error), and every request the translator makes is recorded.
"""

import json

import pytest

from book_maker import cli
from book_maker.redaction import redact
from book_maker.translator import doubao_translator
from book_maker.translator.base_translator import BatchMismatch
from book_maker.translator.doubao_translator import (
    Doubao,
    DoubaoBusy,
    DoubaoError,
    DoubaoLoginRequired,
    doubao_target,
)

COOKIE = "sessionid=0123456789abcdef; ttwid=fedcba9876543210"
LAUNCH = "https://www.doubao.com/alice/user/launch"
TRANSLATE = "https://www.doubao.com/samantha/plugin/stream_article_translate"


def event(name, body):
    data = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
    return f"event: {name}\ndata: {data}\n\n"


def items(*pairs, detect="en"):
    """A `json` event carrying (index, translation) pairs."""
    return event(
        "json",
        {
            "code": 0,
            "data": {
                "items": [
                    {"index": i, "res": res, "detect_lang": detect} for i, res in pairs
                ]
            },
        },
    )


class Reply:
    def __init__(self, chunks=(), status=200, body=None, stream=True):
        self.status_code = status
        kind = "text/event-stream; charset=utf-8" if stream else "application/json"
        self.headers = {"Content-Type": kind}
        self._chunks = [c.encode("utf-8") if isinstance(c, str) else c for c in chunks]
        self._body = body
        self.closed = False

    def iter_content(self, chunk_size=None):
        yield from self._chunks

    def json(self):
        if self._body is None:
            raise ValueError("not json")
        return self._body

    def close(self):
        self.closed = True


def sse(*events, split=None):
    """A stream reply; `split` cuts the bytes into pieces of that many."""
    raw = "".join(events).encode("utf-8")
    step = split or len(raw)
    return Reply([raw[i : i + step] for i in range(0, len(raw), step)])


class Service:
    def __init__(self):
        self.launches = []
        self.requests = []
        self.replies = []
        self.launch_reply = {"code": 0, "data": {}}

    def post(self, url, params=None, headers=None, json=None, **kwargs):
        call = {
            "url": url,
            "params": params,
            "headers": headers,
            "json": json,
            **kwargs,
        }
        if url == LAUNCH:
            self.launches.append(call)
            return Reply(stream=False, body=self.launch_reply)
        assert url == TRANSLATE, url
        self.requests.append(call)
        assert self.replies, f"a request past the script: {json}"
        reply = self.replies.pop(0)
        if callable(reply):
            reply = reply(call)
        return reply


@pytest.fixture
def service(monkeypatch):
    svc = Service()
    monkeypatch.setattr(doubao_translator.requests, "post", svc.post)
    monkeypatch.setattr("tenacity.nap.time.sleep", lambda _seconds: None)
    return svc


@pytest.fixture
def doubao():
    return Doubao(COOKIE, "simplified chinese")


# ------------------------------------------------------------- the request


def test_the_request_carries_what_the_extension_sends(service, doubao):
    service.launch_reply = {
        "code": 0,
        "data": {"country": "TW", "config": {"ttwid": "t", "web_id": "7777"}},
    }
    service.replies = [sse(items((0, "你好"), (1, "世界")), event("done", ""))]

    assert doubao.translate_list(["hello", "world"]) == ["你好", "世界"]

    launch = service.launches[0]
    assert [k for k, _ in launch["params"]][:7] == [
        "language",
        "browser_language",
        "device_platform",
        "aid",
        "real_aid",
        "pkg_type",
        "device_id",
    ]
    assert dict(launch["params"])["device_id"] == "0"
    assert dict(launch["params"])["region"] == ""
    assert launch["headers"]["Agw-Js-Conv"] == "str"

    (call,) = service.requests
    keys = [k for k, _ in call["params"]]
    assert keys == [
        "language",
        "browser_language",
        "device_platform",
        "aid",
        "real_aid",
        "pkg_type",
        "device_id",
        "tea_uuid",
        "web_id",
        "is_new_user",
        "region",
        "sys_region",
        "use-olympus-account",
        "samantha_web",
        "version",
        "version_code",
        "pc_version",
        "web_tab_id",
    ]
    query = dict(call["params"])
    assert query["device_id"] == "7777"
    assert query["region"] == query["sys_region"] == "TW"
    assert query["tea_uuid"] == query["web_id"]
    assert len(query["tea_uuid"]) == 18 and query["tea_uuid"].isdigit()
    assert query["aid"] == query["real_aid"] == "586864"
    headers = call["headers"]
    assert headers["Cookie"] == COOKIE
    assert headers["Origin"] == "chrome-extension://dbjibobgilijgolhjdcbdebjhejelffo"
    assert headers["Accept"] == "text/event-stream"
    assert headers["Content-Type"] == "application/json"
    assert "Chrome/" in headers["User-Agent"]
    assert call["json"] == {
        "raw_text": ["hello", "world"],
        "target_lang": "zh",
        "translate_service": "1",
    }
    assert call["timeout"] == 60 and call["stream"] is True


def test_launch_runs_once_and_its_failure_is_ignored(service, doubao, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("down")

    real_post = service.post
    monkeypatch.setattr(
        doubao_translator.requests,
        "post",
        lambda url, **kw: broken() if url == LAUNCH else real_post(url, **kw),
    )
    service.replies = [sse(items((0, "一"))), sse(items((0, "二")))]

    assert doubao.translate("one") == "一"
    assert doubao.translate("two") == "二"

    for call in service.requests:
        assert dict(call["params"])["device_id"] == "0"
        assert dict(call["params"])["region"] == ""


def test_a_web_id_without_a_ttwid_is_not_adopted(service, doubao):
    service.launch_reply = {
        "code": 0,
        "data": {"country": "JP", "config": {"web_id": "7777"}},
    }
    service.replies = [sse(items((0, "一")))]

    doubao.translate("one")

    query = dict(service.requests[0]["params"])
    assert query["device_id"] == "0"
    assert query["region"] == "JP"


# ------------------------------------------------------------ the stream


def test_events_split_across_chunks_and_crlf_are_read(service, doubao):
    text = (
        ": keep-alive\n\n"
        + items((0, "你好，世界"), (1, "第二"))
        + event("ping", "ignored")
        + "event: done\ndata:\n\n"
    ).replace("\n", "\r\n")
    # one byte at a time also cuts every multi-byte character and every CRLF
    service.replies = [sse(text, split=1)]

    assert doubao.translate_list(["hello, world", "second"]) == ["你好，世界", "第二"]


def test_data_lines_of_one_event_join_with_a_newline(service, doubao):
    item = {"index": 0, "res": "x", "detect_lang": "en"}
    body = json.dumps({"code": 0, "data": {"items": [item]}}, indent=1)
    lines = "".join(f"data: {line}\n" for line in body.split("\n"))
    service.replies = [sse("event: json\n" + lines + "\n")]

    assert doubao.translate("x") == "x"


def test_a_stream_that_ends_without_done_keeps_what_it_carried(service, doubao):
    service.replies = [sse(items((0, "你好")).rstrip("\n"))]

    assert doubao.translate("hello") == "你好"


def test_text_already_in_the_target_language_is_returned_unchanged(service, doubao):
    service.replies = [
        sse(
            event(
                "json",
                {
                    "code": 0,
                    "data": {
                        "items": [
                            {"index": 0, "res": "改写", "detect_lang": "zh"},
                            {"index": 1, "res": "你好", "detect_lang": "en"},
                        ]
                    },
                },
            )
        )
    ]

    assert doubao.translate_list(["已经是中文", "hello"]) == ["已经是中文", "你好"]


def test_the_first_answer_for_an_index_wins_and_strays_are_ignored(service, doubao):
    service.replies = [
        sse(
            items((0, "first"), (0, "second"), (5, "stray"), (-1, "stray")),
            event(
                "json",
                {
                    "code": 0,
                    "data": {"items": [{"index": "0", "res": "x"}, {"res": 1}]},
                },
            ),
        )
    ]

    assert doubao.translate("a") == "first"


def test_blank_texts_are_not_sent(service, doubao):
    service.replies = [sse(items((0, "你好")))]

    assert doubao.translate_list(["", "hello", "  \n"]) == ["", "你好", "  \n"]
    assert service.requests[0]["json"]["raw_text"] == ["hello"]


# ---------------------------------------------------------------- batching


def test_a_list_is_split_at_ten_texts(service, doubao):
    texts = [f"t{i}" for i in range(25)]

    def answer(call):
        sent = call["json"]["raw_text"]
        return sse(items(*[(i, s.upper()) for i, s in enumerate(sent)]))

    service.replies = [answer, answer, answer]

    assert doubao.translate_list(texts) == [t.upper() for t in texts]
    assert [len(c["json"]["raw_text"]) for c in service.requests] == [10, 10, 5]


def test_a_list_is_split_at_the_character_limit(service, doubao, monkeypatch):
    monkeypatch.setattr(doubao_translator, "MAX_CHARS_PER_REQUEST", 10)

    def answer(call):
        sent = call["json"]["raw_text"]
        return sse(items(*[(i, s.upper()) for i, s in enumerate(sent)]))

    service.replies = [answer, answer, answer]

    # 6 + 3 fits, +4 does not; the oversized one travels alone
    out = doubao.translate_list(["aaaaaa", "bbb", "cccc", "d" * 30])
    assert out == ["AAAAAA", "BBB", "CCCC", "D" * 30]
    assert [len(c["json"]["raw_text"]) for c in service.requests] == [2, 1, 1]


def test_missing_items_are_asked_for_once_more(service, doubao):
    service.replies = [
        sse(items((0, "一"), (2, "三"))),
        lambda call: sse(items((0, "二"))),
    ]

    assert doubao.translate_list(["one", "two", "three"]) == ["一", "二", "三"]
    assert [c["json"]["raw_text"] for c in service.requests] == [
        ["one", "two", "three"],
        ["two"],
    ]


def test_items_still_missing_after_the_second_try_are_an_error(service, doubao):
    service.replies = [sse(items((0, "一"))), sse(items())]

    with pytest.raises(BatchMismatch, match="wrong number of translations"):
        doubao.translate_list(["one", "two"])
    assert len(service.requests) == 2


# ----------------------------------------------------------------- errors


@pytest.mark.parametrize("code", [710012000, 710012001, 710022013])
def test_a_login_error_event_is_fatal_and_never_quotes_the_cookie(
    service, doubao, code
):
    service.replies = [sse(event("err", {"code": code, "msg": f"bad {COOKIE}"}))]

    with pytest.raises(DoubaoLoginRequired) as err:
        doubao.translate("hello")

    assert "BBM_DOUBAO_COOKIE" in str(err.value)
    assert COOKIE not in str(err.value) and "0123456789abcdef" not in str(err.value)
    assert err.value.user_facing
    assert doubao._fatal_error_detected
    assert len(service.requests) == 1


def test_a_json_body_instead_of_a_stream_is_read_for_its_code(service, doubao):
    service.replies = [
        Reply(stream=False, body={"code": 710012001, "msg": "登录已过期，请重新登录"})
    ]

    with pytest.raises(DoubaoLoginRequired):
        doubao.translate("hello")
    assert doubao._fatal_error_detected


@pytest.mark.parametrize("status", [401, 403])
def test_an_http_refusal_means_login_required(service, doubao, status):
    service.replies = [Reply(stream=False, status=status)]

    with pytest.raises(DoubaoLoginRequired):
        doubao.translate("hello")


def test_a_body_with_no_code_is_an_invalid_response(service, doubao):
    service.replies = [Reply(stream=False, body=None)]

    with pytest.raises(DoubaoError, match="invalid response"):
        doubao.translate("hello")
    assert not doubao._fatal_error_detected


def test_the_stream_is_closed_even_when_it_fails(service, doubao):
    reply = sse(event("err", {"code": 710022002}))
    service.replies = [reply]

    with pytest.raises(DoubaoError, match="rejected the translation request"):
        doubao.translate("hello")
    assert reply.closed
    assert not doubao._fatal_error_detected


def test_a_rejection_is_not_retried(service, doubao):
    service.replies = [sse(event("err", {"code": 710022004}))]

    with pytest.raises(DoubaoError, match="rejected the translation request"):
        doubao.translate("hello")
    assert len(service.requests) == 1


def test_an_unknown_code_is_named(service, doubao):
    service.replies = [sse(event("json", {"code": 12345}))]

    with pytest.raises(DoubaoError, match=r"rejected the request \(code 12345\)"):
        doubao.translate("hello")


@pytest.mark.parametrize("code", [710012007, 676010003])
def test_a_busy_service_is_retried(service, doubao, code):
    service.replies = [
        sse(event("err", {"code": code})),
        sse(event("err", {"code": code})),
        sse(items((0, "你好"))),
    ]

    assert doubao.translate("hello") == "你好"
    assert len(service.requests) == 3


def test_a_service_that_stays_busy_gives_up(service, doubao):
    service.replies = [sse(event("err", {"code": 710012007})) for _ in range(3)]

    with pytest.raises(DoubaoBusy, match="busy"):
        doubao.translate("hello")
    assert len(service.requests) == 3


# ---------------------------------------------------------------- language


@pytest.mark.parametrize(
    "language,target",
    [
        ("simplified chinese", "zh"),
        ("zh-hans", "zh"),
        ("zh-CN", "zh"),
        ("chinese", "zh"),
        ("traditional chinese", "zh-Hant"),
        ("zh-hant", "zh-Hant"),
        ("zh-TW", "zh-Hant"),
        ("zh-hk", "zh-Hant"),
        ("english", "en"),
        ("en-GB", "en"),
        ("japanese", "ja"),
        ("brazilian portuguese", "pt"),
        ("pt-BR", "pt"),
        ("indonesian", "id"),
    ],
)
def test_the_language_is_mapped_to_a_doubao_target(language, target):
    assert doubao_target(language) == target
    assert Doubao(COOKIE, language).target_lang == target


@pytest.mark.parametrize("language", ["klingon", "swedish", "hindi", "zh-yue"])
def test_an_unsupported_target_is_refused_with_the_list(language):
    with pytest.raises(ValueError) as err:
        Doubao(COOKIE, language)

    assert "Supported targets" in str(err.value) and "zh-Hant" in str(err.value)


# ----------------------------------------------------------------- the key


def test_the_cookie_is_a_secret_and_survives_commas():
    doubao = Doubao("a=b,c; session=0123456789abcdef", "zh-hans")

    assert doubao.cookie == "a=b,c; session=0123456789abcdef"
    assert "0123456789abcdef" not in redact(f"echoed {doubao.cookie}")


def test_a_pasted_cookie_with_line_breaks_becomes_one_header():
    doubao = Doubao("a=1;\n  b=2 \r\n", "zh-hans")

    assert doubao.cookie == "a=1; b=2"


def test_a_cookie_is_required(monkeypatch):
    for name in ("BBM_DOUBAO_COOKIE", "BBM_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    with pytest.raises(SystemExit) as err:
        cli.resolve_api_key("doubao", "", "")

    assert "BBM_DOUBAO_COOKIE" in str(err.value)


def test_an_api_key_is_never_sent_as_a_cookie(monkeypatch):
    monkeypatch.delenv("BBM_DOUBAO_COOKIE", raising=False)
    monkeypatch.setenv("BBM_API_KEY", "an-api-key-for-another-vendor")
    monkeypatch.setenv("OPENAI_API_KEY", "an-openai-key-for-another-vendor")

    with pytest.raises(SystemExit):
        cli.resolve_api_key("doubao", "", "")


def test_the_cookie_comes_from_the_key_flag_or_its_own_variable(monkeypatch):
    monkeypatch.setenv("BBM_DOUBAO_COOKIE", "from-env=1")

    assert cli.resolve_api_key("doubao", "", "") == "from-env=1"
    assert cli.resolve_api_key("doubao", "from-flag=1", "") == "from-flag=1"


# ------------------------------------------------------------- end to end

BOOK = [
    "1",
    "The first line of chapter one.",
    "A second line.",
    "",
    "",
    "",
    "The seventh line.",
    "The eighth line.",
    "The ninth line, past the sample.",
]

ANSWERS = {
    "1\nThe first line of chapter one.\nA second line.": "第一章的第一行。\n第二行。",
    "The seventh line.\nThe eighth line.": "第七行。\n第八行。",
}


def test_a_txt_book_is_translated_batch_by_batch(tmp_path, monkeypatch, service):
    monkeypatch.delenv("BBM_API_KEY", raising=False)
    monkeypatch.setenv("BBM_DOUBAO_COOKIE", COOKIE)
    service.replies = [
        lambda call: sse(items((0, ANSWERS[call["json"]["raw_text"][0]]))),
        lambda call: sse(items((0, ANSWERS[call["json"]["raw_text"][0]]))),
    ]
    book = tmp_path / "book.txt"
    book.write_text("\n".join(BOOK), encoding="utf-8")

    cli.main(
        [
            "--book_name",
            str(book),
            "--test",
            "--batch_size",
            "3",
            "--test_num",
            "8",
            "--api_format",
            "doubao",
        ]
    )

    assert [c["json"]["raw_text"][0] for c in service.requests] == list(ANSWERS)
    assert all(c["headers"]["Cookie"] == COOKIE for c in service.requests)
    written = (tmp_path / "book_bilingual.txt").read_text(encoding="utf-8")
    assert written == "\n".join(
        [
            "1\nThe first line of chapter one.\nA second line.",
            "第一章的第一行。\n第二行。",
            "The seventh line.\nThe eighth line.",
            "第七行。\n第八行。",
        ]
    )


def test_a_login_failure_stops_the_run_with_the_explanation(
    tmp_path, monkeypatch, service, capsys
):
    monkeypatch.delenv("BBM_API_KEY", raising=False)
    monkeypatch.setenv("BBM_DOUBAO_COOKIE", COOKIE)
    service.replies = [sse(event("err", {"code": 710012001}))]
    book = tmp_path / "book.txt"
    book.write_text("A line to translate.", encoding="utf-8")

    with pytest.raises(Exception):
        cli.main(["--book_name", str(book), "--api_format", "doubao"])

    out = capsys.readouterr().out
    assert "BBM_DOUBAO_COOKIE" in out
    assert "0123456789abcdef" not in out
