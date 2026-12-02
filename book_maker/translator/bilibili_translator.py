"""Bilibili's Index-Translate endpoint.

A public OpenAI-shaped service that takes no key, so this is the OpenAI route
at that address: the structured-output ladder, session context, batching and
the model check apply unchanged.

Its firewall answers `412 request was banned` to the User-Agents the Python
HTTP clients send (`OpenAI/Python`, `python-httpx`, `python-requests`), so
every client on this route carries a plain one instead. `--extra_headers` is
merged over it, never in place of it.
"""

from book_maker.translator.chatgptapi_translator import ChatGPTAPI

BILIBILI_API_BASE = "https://index-translate.bilibili.com/v1"


class BilibiliClient(ChatGPTAPI):
    DEFAULT_API_BASE = BILIBILI_API_BASE
    DEFAULT_HEADERS = {"User-Agent": "bbook-maker"}

    def __init__(self, key, language, **kwargs) -> None:
        # The service takes any bearer, but the SDK sends no Authorization
        # header at all for an empty key, which is not what was verified
        # against it; a placeholder keeps the request the one that works.
        super().__init__(key or "none", language, **kwargs)
