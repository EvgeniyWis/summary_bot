"""Long-polling loop: collects group messages, serves the admin panel,
and posts digests on schedule."""
import configparser
import html
import logging
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .db import Store
from .digest import render, tz_label, window_start
from .summarize import SummaryError, Summarizer
from .tg import Telegram, TgError

log = logging.getLogger(__name__)

# message_reaction: per-user reactions in groups; message_reaction_count:
# anonymous reactions (channels, anonymous admins).
ALLOWED_UPDATES = ["message", "edited_message", "callback_query",
                   "message_reaction", "message_reaction_count", "my_chat_member"]
CATCH_UP_HOURS = 3  # after downtime, post a missed digest only this late
MAX_CMD_HOURS = 24  # /digest <hours> upper bound
DIGEST_COOLDOWN = 15 * 60  # seconds between /digest runs by non-admins in one chat

MEDIA_LABELS = [("photo", "[фото]"), ("video", "[видео]"), ("voice", "[голосовое]"),
                ("video_note", "[кружок]"), ("sticker", "[стикер]"),
                ("animation", "[гиф]"), ("document", "[файл]"), ("audio", "[аудио]"),
                ("poll", "[опрос]")]

FIELD_PROMPTS = {
    "post_time": "Время отправки в формате ЧЧ:ММ, например 08:00",
    "tz": "Часовой пояс IANA, например Europe/Moscow или Asia/Yekaterinburg",
    "hours": "За сколько последних часов брать сообщения (1–168)",
    "max_topics": "Сколько тем максимум в дайджесте (1–10)",
    "min_messages": "Минимум сообщений, чтобы дайджест вышел (1–1000)",
}


def load_config(path):
    cp = configparser.ConfigParser()
    if not cp.read(path, encoding="utf-8"):
        raise SystemExit(f"Нет конфига {path}. Скопируйте config.ini.example.")
    b = cp["bot"]
    return {
        "token": b["token"].strip(),
        "admins": {int(x) for x in b["admin_ids"].replace(" ", "").split(",") if x},
        "api_key": b.get("anthropic_api_key", "").strip() or None,
        "model": b.get("model", "claude-opus-5-5").strip(),
        "base_url": b.get("base_url", "").strip() or None,
        "db": b.get("db", "data/summary.db").strip(),
    }


def author_of(msg):
    if "sender_chat" in msg:
        return msg["sender_chat"].get("title", "канал")
    u = msg.get("from", {})
    name = " ".join(x for x in (u.get("first_name"), u.get("last_name")) if x)
    return name or u.get("username") or "аноним"


def text_of(msg):
    text = msg.get("text") or msg.get("caption") or ""
    if "poll" in msg:
        text = text or msg["poll"].get("question", "")
    for key, label in MEDIA_LABELS:
        if key in msg:
            return f"{label} {text}".strip()
    return text


IMAGE_MIMES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
MAX_IMAGES = 8  # per digest: each image costs tokens


def image_id_of(msg):
    """file_id of a photo (largest size) or an image sent as a document."""
    if msg.get("photo"):
        return msg["photo"][-1]["file_id"]
    doc = msg.get("document") or {}
    if doc.get("mime_type") in IMAGE_MIMES:
        return doc["file_id"]
    return None


def sniff_mime(data):
    if data.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"GIF8"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def reply_target(msg):
    r = msg.get("reply_to_message")
    if not r or r.get("forum_topic_created"):  # topic root is not a real reply
        return None
    return r["message_id"]


class App:
    def __init__(self, cfg):
        self.cfg = cfg
        self.admins = cfg["admins"]
        self.tg = Telegram(cfg["token"])
        self.db = Store(cfg["db"])
        self.claude = Summarizer(cfg["api_key"], cfg["model"], cfg["base_url"])
        self.me = self.tg.call("getMe")
        self._last_prune = 0

    # --- main loop -------------------------------------------------------
    def run(self):
        log.info("started as @%s", self.me["username"])
        try:
            self.tg.call("setMyCommands", scope={"type": "all_group_chats"}, commands=[
                {"command": "digest", "description": "Дайджест с 08:00; /digest 6 — за 6 часов"}])
        except (TgError, OSError) as e:
            log.warning("setMyCommands failed: %s", e)
        offset = int(self.db.get_state("offset", 0))
        while True:
            try:
                updates = self._poll(offset)
            except (TgError, OSError) as e:
                log.warning("poll failed: %s", e)
                time.sleep(5)
                updates = []
            for upd in updates:
                offset = upd["update_id"] + 1
                try:
                    self.handle(upd)
                except Exception:
                    log.exception("update %s failed", upd["update_id"])
                self.db.set_state("offset", offset)
            self.tick()

    def _poll(self, offset):
        params = {"offset": offset, "timeout": 25, "allowed_updates": ALLOWED_UPDATES}
        return self.tg.call("getUpdates", http_timeout=40, **params)

    def tick(self):
        now = time.time()
        if now - self._last_prune > 3600:
            self.db.prune()
            self._last_prune = now
        for chat in self.db.chats(enabled_only=True):
            today = self._due(chat)
            if today:
                self.db.update_chat(chat.chat_id, last_run_date=today)
                self.post_digest(chat.chat_id, scheduled=True)

    @staticmethod
    def _scheduled_today(chat):
        now = datetime.now(ZoneInfo(chat.tz))
        hh, mm = map(int, chat.post_time.split(":"))
        return now, now.replace(hour=hh, minute=mm, second=0, microsecond=0)

    def _due(self, chat):
        """Return today's local date if the digest should go out now."""
        now, at = self._scheduled_today(chat)
        today = now.date().isoformat()
        if chat.last_run_date == today or now < at:
            return None
        if now - at > timedelta(hours=CATCH_UP_HOURS):
            self.db.update_chat(chat.chat_id, last_run_date=today)  # too late, skip
            return None
        return today

    def _skip_if_passed(self, chat_id):
        """After enabling or changing time, do not fire immediately for today."""
        chat = self.db.chat(chat_id)
        now, at = self._scheduled_today(chat)
        self.db.update_chat(chat_id, last_run_date=now.date().isoformat() if now >= at else None)

    # --- digest ----------------------------------------------------------
    def post_digest(self, chat_id, scheduled=False, preview_to=None, since_post_time=False,
                    hours=None):
        """Build and send a digest. Returns a short status for the admin.
        hours: explicit window length; otherwise the chat's settings decide."""
        chat = self.db.chat(chat_id)
        since = (int(time.time()) - hours * 3600 if hours
                 else window_start(chat, since_post_time))
        messages = self.db.messages_since(chat_id, since)
        if len(messages) < chat.min_messages:
            log.info("chat %s: %d messages, below minimum", chat_id, len(messages))
            return f"Мало сообщений: {len(messages)} из минимум {chat.min_messages}."
        try:
            topics = self.claude.topics(messages, ZoneInfo(chat.tz), chat.max_topics,
                                        self.fetch_images(messages))
        except SummaryError as e:
            log.error("chat %s: %s", chat_id, e)
            self.notify_admins(f"⚠️ Дайджест для «{html.escape(chat.title)}» не вышел: "
                               f"{html.escape(str(e))}")
            return f"Ошибка: {e}"
        if not topics:
            return "Claude не нашёл заметных тем."
        text = render(chat, messages, topics, scheduled)
        target = preview_to or chat_id
        try:
            sent = self.tg.send(target, text)
        except TgError as e:
            log.error("send to %s failed: %s", target, e)
            self.notify_admins(f"⚠️ Не удалось отправить дайджест в «{html.escape(chat.title)}»: "
                               f"{html.escape(e.description)}")
            return f"Ошибка отправки: {e.description}"
        if preview_to:
            return "Готово."
        if not str(chat_id).startswith("-100") and not self.db.get_state(f"nolinks:{chat_id}"):
            self.db.set_state(f"nolinks:{chat_id}", 1)
            self.notify_admins(
                f"ℹ️ «{html.escape(chat.title)}» — обычная группа, Telegram не даёт ссылок на "
                "её сообщения, поэтому в дайджесте нет «читать». Превратите её в супергруппу: "
                "в настройках группы включите «История чата для новых участников: видна». "
                "Бот перенесёт настройки сам, сообщения начнёт собирать заново.")
        pin_error = self.repin(chat_id, sent["message_id"])
        if pin_error:
            return f"Готово, но закрепить не удалось: {pin_error}"
        return "Готово."

    def fetch_images(self, messages):
        """Download photos for the most active messages: {message_id: (mime, bytes)}."""
        replies = {}
        for m in messages:
            if m.reply_to:
                replies[m.reply_to] = replies.get(m.reply_to, 0) + 1
        with_image = [m for m in messages if m.image_id]
        with_image.sort(key=lambda m: (m.reactions + replies.get(m.message_id, 0), m.message_id),
                        reverse=True)
        images = {}
        for m in with_image[:MAX_IMAGES]:
            try:
                data = self.tg.download(m.image_id)
            except (TgError, OSError) as e:
                log.warning("image %s download failed: %s", m.message_id, e)
                continue
            mime = sniff_mime(data) if data else None
            if mime:
                images[m.message_id] = (mime, data)
        return dict(sorted(images.items()))

    def repin(self, chat_id, message_id):
        """Pin the new digest and unpin the previous one the bot pinned.
        Returns an error text, or None on success."""
        key = f"pinned:{chat_id}"
        old = self.db.get_state(key)
        try:
            self.tg.call("pinChatMessage", chat_id=chat_id, message_id=message_id,
                         disable_notification=True)
        except TgError as e:
            log.warning("pin in %s failed: %s", chat_id, e)
            self.notify_admins(
                f"⚠️ Не удалось закрепить дайджест в чате {chat_id}: {html.escape(str(e.description))}. "
                "Нужны права администратора с правом закреплять сообщения.")
            return e.description
        self.db.set_state(key, message_id)
        if old:
            try:
                self.tg.call("unpinChatMessage", chat_id=chat_id, message_id=int(old))
            except TgError as e:
                log.warning("unpin old %s in %s failed: %s", old, chat_id, e)
        return None

    def notify_admins(self, text, markup=None):
        for admin in self.admins:
            try:
                self.tg.send(admin, text, markup)
            except TgError as e:
                log.warning("notify %s failed: %s", admin, e)

    # --- updates ---------------------------------------------------------
    def handle(self, upd):
        if "my_chat_member" in upd:
            self.on_membership(upd["my_chat_member"])
        elif "message_reaction_count" in upd:
            r = upd["message_reaction_count"]
            total = sum(x["total_count"] for x in r.get("reactions", []))
            self.db.set_reactions(r["chat"]["id"], r["message_id"], total)
        elif "message_reaction" in upd:
            r = upd["message_reaction"]
            delta = len(r.get("new_reaction", [])) - len(r.get("old_reaction", []))
            if delta:
                self.db.add_reactions(r["chat"]["id"], r["message_id"], delta)
        elif "callback_query" in upd:
            self.on_callback(upd["callback_query"])
        else:
            msg = upd.get("message") or upd.get("edited_message")
            if msg:
                self.on_message(msg)

    def on_membership(self, m):
        chat = m["chat"]
        if chat["type"] not in ("group", "supergroup"):
            return
        status = m["new_chat_member"]["status"]
        if status in ("left", "kicked"):
            self.db.update_chat(chat["id"], enabled=0)
            self.notify_admins(f"Бота убрали из «{html.escape(chat.get('title', ''))}».")
            return
        is_new = self.db.upsert_chat(chat["id"], chat.get("title", ""), chat.get("username"))
        if is_new:
            note = ("" if status == "administrator" else
                    "\n\nСделайте бота администратором: без этого Telegram не присылает "
                    "ему реакции, и 🔥 в дайджесте не будет.")
            self.notify_admins(
                f"Бота добавили в чат «{html.escape(chat.get('title', ''))}». "
                f"Дайджест выключен, пока вы его не включите.{note}",
                {"inline_keyboard": [[{"text": "Открыть настройки",
                                       "callback_data": f"c:{chat['id']}"}]]})

    def on_message(self, msg):
        chat = msg["chat"]
        if chat["type"] == "private":
            if msg.get("from", {}).get("id") in self.admins:
                self.on_admin_text(msg)
            return
        if chat["type"] not in ("group", "supergroup"):
            return
        if msg.get("migrate_to_chat_id"):
            # The group became a supergroup: it has a new id and message links.
            new_id = msg["migrate_to_chat_id"]
            self.db.migrate_chat(chat["id"], new_id)
            self.db.set_state(f"pinned:{new_id}", None)
            self.db.set_state(f"pinned:{chat['id']}", None)
            log.info("chat %s migrated to %s", chat["id"], new_id)
            return
        if msg.get("migrate_from_chat_id"):
            return
        self.db.upsert_chat(chat["id"], chat.get("title", ""), chat.get("username"))
        if msg.get("from", {}).get("is_bot"):
            return
        text = text_of(msg)
        cmd = re.match(r"^/digest(?:@(\w+))?(?:\s+(\S+))?(?:\s|$)", text, re.I)
        if cmd and (cmd.group(1) or self.me["username"]).lower() == self.me["username"].lower():
            self.on_digest_command(chat["id"], msg["from"]["id"], msg["message_id"],
                                   cmd.group(2))
            return
        if not text or text.startswith("/"):
            return
        self.db.add_message(chat["id"], msg["message_id"], msg["date"],
                            author_of(msg), text, reply_target(msg), image_id_of(msg))

    def on_digest_command(self, chat_id, user_id, message_id, arg=None):
        """/digest [hours] in a group: anyone in an enabled chat, admins anywhere.
        Without hours: since the last post_time. Non-admins are limited to one
        run per DIGEST_COOLDOWN per chat."""
        is_admin = user_id in self.admins
        chat = self.db.chat(chat_id)
        if not is_admin and not chat.enabled:
            return  # disabled chats must not spend the Claude key
        hours = None
        if arg:
            if not arg.isdigit() or not 1 <= int(arg) <= MAX_CMD_HOURS:
                self.reply(chat_id, message_id,
                           f"Укажите число часов от 1 до {MAX_CMD_HOURS}, например /digest 6. "
                           "Без числа — дайджест с последней рассылки.")
                return
            hours = int(arg)
        key = f"digest_cmd:{chat_id}"
        last = int(self.db.get_state(key, 0))
        wait = last + DIGEST_COOLDOWN - int(time.time())
        if not is_admin and wait > 0:
            self.reply(chat_id, message_id,
                       f"Дайджест уже запрашивали, повторить можно через {wait // 60 + 1} мин.")
            return
        self.db.set_state(key, int(time.time()))
        status = self.post_digest(chat_id, since_post_time=True, hours=hours)
        if not status.startswith("Готово"):
            self.reply(chat_id, message_id, html.escape(status))

    def reply(self, chat_id, message_id, text):
        try:
            self.tg.call("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML",
                         reply_parameters={"message_id": message_id,
                                           "allow_sending_without_reply": True})
        except TgError as e:
            log.warning("reply in %s failed: %s", chat_id, e)

    # --- admin panel -----------------------------------------------------
    def on_admin_text(self, msg):
        uid = msg["from"]["id"]
        text = (msg.get("text") or "").strip()
        pending = self.db.get_state(f"pending:{uid}")
        if text.startswith("/") or not pending:
            self.db.set_state(f"pending:{uid}", None)
            self.tg.send(uid, *self.main_menu())
            return
        field, chat_id = pending.split(":", 1)
        chat_id = int(chat_id)
        error = self.apply_setting(chat_id, field, text)
        if error:
            self.tg.send(uid, f"{error}\n\n{FIELD_PROMPTS[field]}. Или /start для отмены.")
            return
        self.db.set_state(f"pending:{uid}", None)
        self.tg.send(uid, *self.chat_card(chat_id))

    def apply_setting(self, chat_id, field, value):
        if field == "post_time":
            m = re.fullmatch(r"(\d{1,2})[:.](\d{2})", value)
            if not m or int(m[1]) > 23 or int(m[2]) > 59:
                return "Не понял время."
            self.db.update_chat(chat_id, post_time=f"{int(m[1]):02d}:{m[2]}")
            self._skip_if_passed(chat_id)
        elif field == "tz":
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError):
                return "Нет такого часового пояса."
            self.db.update_chat(chat_id, tz=value)
            self._skip_if_passed(chat_id)
        else:
            lo, hi = {"hours": (1, 168), "max_topics": (1, 10), "min_messages": (1, 1000)}[field]
            if not value.isdigit() or not lo <= int(value) <= hi:
                return f"Нужно число от {lo} до {hi}."
            self.db.update_chat(chat_id, **{field: int(value)})
        return None

    def main_menu(self):
        chats = self.db.chats()
        if not chats:
            return ("Чатов пока нет. Добавьте бота в группу, и она появится здесь.", None)
        rows = [[{"text": f"{'✅' if c.enabled else '⏸'} {c.title or c.chat_id}",
                  "callback_data": f"c:{c.chat_id}"}] for c in chats]
        return ("<b>Чаты</b>\n✅ дайджест включён, ⏸ выключен.", {"inline_keyboard": rows})

    def chat_card(self, chat_id):
        c = self.db.chat(chat_id)
        count = len(self.db.messages_since(chat_id, window_start(c)))
        text = (f"<b>{html.escape(c.title)}</b>\n\n"
                f"Дайджест: {'✅ включён' if c.enabled else '⏸ выключен'}\n"
                f"Время: {c.post_time} ({html.escape(c.tz)}, {tz_label(c.tz)})\n"
                f"Период: последние {c.hours} ч\n"
                f"Тем максимум: {c.max_topics}\n"
                f"Минимум сообщений: {c.min_messages}\n\n"
                f"Сейчас в окне: {count} сообщений")
        cid = c.chat_id
        kb = [
            [{"text": "⏸ Выключить" if c.enabled else "▶️ Включить", "callback_data": f"t:{cid}"},
             {"text": "🕗 Время", "callback_data": f"s:post_time:{cid}"}],
            [{"text": "🌍 Часовой пояс", "callback_data": f"s:tz:{cid}"},
             {"text": "⏱ Период", "callback_data": f"s:hours:{cid}"}],
            [{"text": "🔢 Тем", "callback_data": f"s:max_topics:{cid}"},
             {"text": "📉 Мин. сообщений", "callback_data": f"s:min_messages:{cid}"}],
            [{"text": "👁 Предпросмотр мне", "callback_data": f"p:{cid}"},
             {"text": "📤 В чат сейчас", "callback_data": f"r:{cid}"}],
            [{"text": "⬅️ Все чаты", "callback_data": "m"}],
        ]
        return text, {"inline_keyboard": kb}

    def on_callback(self, cq):
        uid = cq["from"]["id"]
        if uid not in self.admins:
            self.tg.answer(cq["id"], "Только для админов")
            return
        data = cq.get("data", "")
        msg = cq.get("message", {})
        mid, pchat = msg.get("message_id"), msg.get("chat", {}).get("id", uid)

        if data == "m":
            self.tg.answer(cq["id"])
            self.tg.edit(pchat, mid, *self.main_menu())
            return
        kind, _, rest = data.partition(":")
        if kind == "s":
            field, chat_id = rest.split(":", 1)
            self.db.set_state(f"pending:{uid}", f"{field}:{chat_id}")
            self.tg.answer(cq["id"])
            self.tg.send(uid, FIELD_PROMPTS[field] + ". Или /start для отмены.")
            return
        chat_id = int(rest)
        if not self.db.chat(chat_id):
            self.tg.answer(cq["id"], "Чат не найден")
            return
        if kind == "t":
            enabled = 0 if self.db.chat(chat_id).enabled else 1
            self.db.update_chat(chat_id, enabled=enabled)
            if enabled:
                self._skip_if_passed(chat_id)
            self.tg.answer(cq["id"], "Включено" if enabled else "Выключено")
        elif kind in ("p", "r"):
            self.tg.answer(cq["id"], "Готовлю дайджест, это до минуты…")
            status = self.post_digest(chat_id, preview_to=uid if kind == "p" else None)
            self.tg.send(uid, html.escape(status))
        else:
            self.tg.answer(cq["id"])
        self.tg.edit(pchat, mid, *self.chat_card(chat_id))
