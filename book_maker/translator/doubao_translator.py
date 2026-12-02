"""Doubao's translation service, as the official browser extension calls it.

This is a private web endpoint, not an API: it answers only to the signed-in
doubao.com account behind the `Cookie` header, and the extension's `Origin`
is part of what it checks. The "key" of this format is that whole header
string. Being unofficial, the request shape may change without notice.
"""

import codecs
import json
import random
import uuid

import requests
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from book_maker.redaction import remember
from book_maker.utils import TO_LANGUAGE_CODE

from .base_translator import Base, BatchMismatch, NO_PROMPT_SECTIONS

TRANSLATE_URL = "https://www.doubao.com/samantha/plugin/stream_article_translate"
LAUNCH_URL = "https://www.doubao.com/alice/user/launch"
# The official extension's origin; the endpoint refuses a request without it.
EXTENSION_ORIGIN = "chrome-extension://dbjibobgilijgolhjdcbdebjhejelffo"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
)

MAX_TEXTS_PER_REQUEST = 10
MAX_CHARS_PER_REQUEST = 200_000
REQUEST_TIMEOUT = 60
# Requests per chunk: the first, and one more for the items it left out.
CHUNK_ATTEMPTS = 2

LOGIN_CODES = {710012000, 710012001, 710022013}
BUSY_CODES = {710012007, 676010003}
REJECTED_CODES = {710022002, 710022004}

# The `target_lang` codes Doubao accepts.
DOUBAO_SUPPORTED = (
    "zh",
    "zh-Hant",
    "en",
    "ja",
    "ko",
    "fr",
    "de",
    "es",
    "pt",
    "ru",
    "it",
    "ar",
    "th",
    "vi",
    "id",
    "ms",
    "tr",
    "nl",
    "pl",
)

# Doubao splits Chinese by script and has no regional variant of anything
# else, so a regional tag falls back to its language (`pt-br` -> `pt`).
DOUBAO_CHINESE = {
    "zh": "zh",
    "zh-hans": "zh",
    "zh-cn": "zh",
    "zh-sg": "zh",
    "zh-hant": "zh-Hant",
    "zh-tw": "zh-Hant",
    "zh-hk": "zh-Hant",
}


def doubao_target(language):
    """The `target_lang` Doubao is asked for, from a `--language` name or tag.

    Refuses by name what Doubao does not translate into.
    """
    code = TO_LANGUAGE_CODE.get(language.lower(), language).lower()
    # A Chinese tag Doubao has no entry for (`zh-yue`) must not fall back to
    # Mandarin by losing its subtag.
    chinese = code == "zh" or code.startswith("zh-")
    target = DOUBAO_CHINESE.get(code) if chinese else code.split("-")[0]
    if target not in DOUBAO_SUPPORTED:
        raise ValueError(
            f"Doubao does not translate into {language!r}. Supported targets: "
            f"{', '.join(DOUBAO_SUPPORTED)}."
        )
    return target


class DoubaoError(Exception):
    """The whole explanation is the message; callers print it, not a traceback."""

    user_facing = True


class DoubaoLoginRequired(DoubaoError):
    pass


class DoubaoBusy(DoubaoError):
    pass


def _error_for(code):
    """The exception a Doubao error `code` means."""
    if code in LOGIN_CODES:
        return DoubaoLoginRequired(
            "Doubao needs a signed-in session and the Cookie is missing or "
            "expired. Sign in at www.doubao.com in a browser, copy a fresh "
            "Cookie request header from DevTools, and put it in "
            "BBM_DOUBAO_COOKIE (or --key)."
        )
    if code in BUSY_CODES:
        return DoubaoBusy("Doubao is busy.")
    if code in REJECTED_CODES:
        return DoubaoError("Doubao rejected the translation request.")
    return DoubaoError(f"Doubao rejected the request (code {code}).")


def _json(data):
    """An event's JSON object; anything else is an invalid response."""
    try:
        body = json.loads(data)
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise DoubaoError("Doubao returned an invalid response.")
    return body


class Doubao(Base):
    """
    doubao translator
    """

    # Handed text and nothing else: --prompt has no slot here.
    PROMPT_SECTION_SLOTS = NO_PROMPT_SECTIONS

    def __init__(self, key, language, **kwargs) -> None:
        super().__init__(key, language)
        # The key is one Cookie header, not a list: Base's comma split is for
        # rotating API keys and would cut a value that contains a comma.
        self.cookie = " ".join(key.split())
        remember(self.cookie)
        self.language = language
        self.target_lang = doubao_target(language)
        # Both ids are one 18-digit number, made once per run.
        self.client_id = "".join(
            str(random.randint(100_000_000, 999_999_999)) for _ in range(2)
        )
        self.web_tab_id = str(uuid.uuid4())
        self.device_id = "0"
        self.region = ""
        self._launched = False

    def rotate_key(self):
        pass

    def _headers(self, extra=None):
        return {
            "Content-Type": "application/json",
            "Origin": EXTENSION_ORIGIN,
            "Cookie": self.cookie,
            "User-Agent": USER_AGENT,
            **(extra or {}),
        }

    def _query(self, device_id, region):
        # A list, not a dict: the order is the extension's own.
        return [
            ("language", "zh"),
            ("browser_language", "zh-CN"),
            ("device_platform", "web"),
            ("aid", "586864"),
            ("real_aid", "586864"),
            ("pkg_type", "release_version"),
            ("device_id", device_id),
            ("tea_uuid", self.client_id),
            ("web_id", self.client_id),
            ("is_new_user", "0"),
            ("region", region),
            ("sys_region", region),
            ("use-olympus-account", "1"),
            ("samantha_web", "1"),
            ("version", "1.38.0"),
            ("version_code", "20800"),
            ("pc_version", "1.38.0"),
            ("web_tab_id", self.web_tab_id),
        ]

    def _launch(self):
        """Ask the service who we are, once; what it answers goes in later queries.

        Best effort: the translate request works without the device id and
        region, so any failure here is dropped.
        """
        self._launched = True
        try:
            reply = requests.post(
                LAUNCH_URL,
                params=self._query("0", ""),
                headers=self._headers({"Agw-Js-Conv": "str"}),
                timeout=REQUEST_TIMEOUT,
            )
            body = reply.json()
            data = body.get("code") == 0 and body.get("data")
            if not isinstance(data, dict):
                return
            if isinstance(data.get("country"), str):
                self.region = data["country"][:64]
            config = data.get("config")
            if (
                isinstance(config, dict)
                and config.get("ttwid")
                and isinstance(config.get("web_id"), str)
            ):
                self.device_id = config["web_id"][:64]
        except Exception:
            pass

    def translate(self, text):
        return self.translate_list([text])[0]

    def translate_list(self, text_list):
        """One translation per text, in order; `BatchMismatch` if one is missing.

        Blank texts are not sent: there is nothing to translate and the
        service has no answer for them.
        """
        results = list(text_list)
        sendable = [i for i, text in enumerate(text_list) if text.strip()]
        for chunk in self._chunks(sendable, text_list):
            texts = [text_list[i] for i in chunk]
            for i, translated in zip(chunk, self._translate_chunk(texts)):
                results[i] = translated
        return results

    @staticmethod
    def _chunks(indices, texts):
        """Index groups within the per-request text and character limits."""
        chunk, size = [], 0
        for i in indices:
            if chunk and (
                len(chunk) >= MAX_TEXTS_PER_REQUEST
                or size + len(texts[i]) > MAX_CHARS_PER_REQUEST
            ):
                yield chunk
                chunk, size = [], 0
            chunk.append(i)
            size += len(texts[i])
        if chunk:
            yield chunk

    def _translate_chunk(self, texts):
        results = [None] * len(texts)
        for _ in range(CHUNK_ATTEMPTS):
            missing = [i for i, r in enumerate(results) if r is None]
            if not missing:
                break
            got = self._request([texts[i] for i in missing])
            for i, translated in zip(missing, got):
                results[i] = translated
        if None in results:
            raise BatchMismatch(
                "Doubao returned the wrong number of translations: expected "
                f"{len(texts)}, got {len(texts) - results.count(None)}"
            )
        return results

    @retry(
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=30),
        retry=retry_if_exception_type(DoubaoBusy),
        reraise=True,
    )
    def _request(self, texts):
        """One request: a list aligned with `texts`, None where it sent nothing back."""
        if not self._launched:
            self._launch()
        try:
            return self._post(texts)
        except DoubaoLoginRequired:
            self._fatal_error_detected = True
            raise

    def _post(self, texts):
        reply = requests.post(
            TRANSLATE_URL,
            params=self._query(self.device_id, self.region),
            headers=self._headers({"Accept": "text/event-stream"}),
            json={
                "raw_text": texts,
                "target_lang": self.target_lang,
                "translate_service": "1",
            },
            stream=True,
            timeout=REQUEST_TIMEOUT,
        )
        try:
            if reply.status_code in (401, 403):
                raise _error_for(710012001)
            content_type = reply.headers.get("Content-Type", "")
            if "text/event-stream" not in content_type:
                try:
                    code = reply.json().get("code")
                except (ValueError, AttributeError):
                    code = None
                if code is None:
                    raise DoubaoError("Doubao returned an invalid response.")
                raise _error_for(code)
            return self._read_stream(reply, texts)
        finally:
            reply.close()

    def _read_stream(self, reply, texts):
        results = [None] * len(texts)
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        buffer = ""
        for chunk in reply.iter_content(chunk_size=None):
            # Normalized over the whole buffer, so a "\r\n" split across two
            # chunks is still one line break by the time it is read.
            buffer = (buffer + decoder.decode(chunk)).replace("\r\n", "\n")
            while "\n\n" in buffer:
                event, buffer = buffer.split("\n\n", 1)
                if self._handle_event(event, texts, results):
                    return results
        buffer += decoder.decode(b"", final=True)
        if buffer.strip():
            self._handle_event(buffer, texts, results)
        return results

    def _handle_event(self, block, texts, results):
        """Apply one SSE event to `results`; True when the stream is done."""
        name, data = "message", []
        for line in block.split("\n"):
            if not line or line.startswith(":"):
                continue
            field, _, value = line.partition(":")
            value = value[1:] if value.startswith(" ") else value
            if field == "event":
                name = value
            elif field == "data":
                data.append(value)
        data = "\n".join(data)
        if name == "done":
            return True
        if name == "err":
            raise _error_for(_json(data).get("code"))
        if name != "json":
            return False
        body = _json(data)
        if body.get("code") != 0:
            raise _error_for(body.get("code"))
        for item in (body.get("data") or {}).get("items") or []:
            if not isinstance(item, dict):
                continue
            index, res = item.get("index"), item.get("res")
            if (
                isinstance(index, int)
                and not isinstance(index, bool)
                and 0 <= index < len(texts)
                and isinstance(res, str)
                and results[index] is None
            ):
                same = item.get("detect_lang") == self.target_lang
                results[index] = texts[index] if same else res
        return False
