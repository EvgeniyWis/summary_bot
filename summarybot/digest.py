"""Build the digest text from stored messages and Claude's topics."""
import html
import re
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TG_LIMIT = 4096
WORDS_PER_MINUTE = 200


def tz_label(tzname):
    if tzname == "Europe/Moscow":
        return "МСК"
    hours = datetime.now(ZoneInfo(tzname)).utcoffset().total_seconds() / 3600
    return f"UTC{hours:+g}"


def message_link(chat, message_id):
    if chat.username:
        return f"https://t.me/{chat.username}/{message_id}"
    sid = str(chat.chat_id)
    if sid.startswith("-100"):
        return f"https://t.me/c/{sid[4:]}/{message_id}"
    return None  # basic groups have no message links


def greeting(hour):
    if 5 <= hour < 12:
        return "🌅"
    if 12 <= hour < 18:
        return "☀️"
    return "🌙"


def _words(text):
    return len(text.split())


def render(chat, messages, topics, scheduled):
    tz = ZoneInfo(chat.tz)
    by_id = {m.message_id: m for m in messages}
    now = datetime.now(tz)

    blocks = []
    for t in topics:
        msgs = [by_id[i] for i in t.message_ids]
        fire = sum(m.reactions for m in msgs)
        replies = sum(1 for m in msgs if m.reply_to)
        stats = " · ".join(s for s in (
            f"🔥 {fire}" if fire else "", f"💬 {replies}" if replies else "") if s)
        tag = re.sub(r"[^\w]", "", t.hashtag.lower()) or "обсуждение"
        lines = [f"<b>#{html.escape(tag)}</b> {html.escape(t.title)}"]
        if stats:
            lines.append(stats)
        lines.append(html.escape(t.summary))
        link = message_link(chat, t.link_message_id)
        if link:
            lines.append(f'<a href="{link}">[читать]</a>')
        blocks.append("\n".join(lines))

    read_words = sum(_words(m.text) for m in messages)
    digest_words = sum(_words(t.title) + _words(t.summary) for t in topics)
    saved = max(1, round((read_words - digest_words) / WORDS_PER_MINUTE))

    kind = "Авто-дайджест чата" if scheduled else "Дайджест чата"
    header = (f"{greeting(now.hour)} {kind} ({tz_label(chat.tz)})\n"
              f"Анализ {len(messages)} сообщений • Сэкономлено &gt;{saved} мин\n\n"
              f"🚀 Главное обсуждаемое:")

    # Drop the least active topics if the message would exceed Telegram's limit.
    while blocks:
        text = header + "\n\n" + "\n\n".join(blocks)
        if len(text) <= TG_LIMIT:
            return text
        blocks.pop()
    return header


def window_start(chat, since_post_time=False):
    """Scheduled digests cover the last `hours`. /digest covers the time
    since the most recent post_time (e.g. since 08:00 today, or since
    08:00 yesterday if it is not 08:00 yet)."""
    if not since_post_time:
        return int(time.time()) - chat.hours * 3600
    now = datetime.now(ZoneInfo(chat.tz))
    hh, mm = map(int, chat.post_time.split(":"))
    start = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if start > now:
        start -= timedelta(days=1)
    return int(start.timestamp())
