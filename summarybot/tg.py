"""Minimal Telegram Bot API client on the standard library."""
import json
import logging
import urllib.error
import urllib.request

log = logging.getLogger(__name__)


class TgError(Exception):
    def __init__(self, code, description):
        super().__init__(f"{code}: {description}")
        self.code = code
        self.description = description or ""


class Telegram:
    def __init__(self, token):
        self._base = f"https://api.telegram.org/bot{token}/"

    def call(self, method, http_timeout=30, **params):
        payload = {k: v for k, v in params.items() if v is not None}
        req = urllib.request.Request(
            self._base + method,
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=http_timeout) as resp:
                body = json.load(resp)
        except urllib.error.HTTPError as e:
            try:
                body = json.loads(e.read())
            except ValueError:
                raise TgError(e.code, e.reason) from None
        if not body.get("ok"):
            raise TgError(body.get("error_code"), body.get("description"))
        return body["result"]

    def download(self, file_id, max_bytes=5_000_000):
        """Fetch a file by file_id. Returns bytes, or None if too large."""
        info = self.call("getFile", file_id=file_id)
        if info.get("file_size", 0) > max_bytes:
            return None
        url = self._base.replace("/bot", "/file/bot", 1) + info["file_path"]
        with urllib.request.urlopen(url, timeout=30) as resp:
            return resp.read()

    def send(self, chat_id, text, markup=None):
        return self.call(
            "sendMessage",
            chat_id=chat_id,
            text=text,
            parse_mode="HTML",
            link_preview_options={"is_disabled": True},
            reply_markup=markup,
        )

    def edit(self, chat_id, message_id, text, markup=None):
        try:
            return self.call(
                "editMessageText",
                chat_id=chat_id,
                message_id=message_id,
                text=text,
                parse_mode="HTML",
                link_preview_options={"is_disabled": True},
                reply_markup=markup,
            )
        except TgError as e:
            if "message is not modified" not in e.description:
                raise

    def answer(self, callback_id, text=None):
        try:
            self.call("answerCallbackQuery", callback_query_id=callback_id, text=text)
        except TgError as e:
            log.warning("answerCallbackQuery failed: %s", e)
