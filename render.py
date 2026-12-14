"""
Отрисовка текстов из данных конкурса: анонс (один и тот же код для предпросмотра
в ЛС и публикации в канале), итоги, сводка организатору, форматирование чисел и
перечислений.

Данные конкурса — dict с ключами title (название, как ввёл организатор),
prize (описание розыгрыша), start_at (ISO или None — режим «Опубликовать сразу» до
создания), end_at (ISO), winners_count.
"""

import re
from urllib.parse import quote

import texts
import timeutil
from config import MM_SITE_URL

# Неразрывный пробел: «10 000» не переносится посередине.
_NBSP = "\u00a0"


def fmt_int(n: int) -> str:
    """10000 -> '10 000' (разделитель — неразрывный пробел)."""
    return f"{n:,}".replace(",", _NBSP)


def heading_title(c: dict) -> str:
    """Название для заголовков в канале (как ввёл организатор). Заголовки выделены
    **жирным** — звёздочки экранируем, иначе «супер**приз**» сломал бы выделение."""
    return c["title"].replace("*", "\\*")


# Символы разметки в названии канала экранируем, а после ~ и @ ставим символ нулевой
# ширины: иначе Tag превратил бы «~что-то» в ссылку на канал, а «@имя» — в упоминание.
_MARKDOWN_RE = re.compile(r"([\\`*_\[\]<>|#])")


def channel_text(name: str | None) -> str:
    """Название канала для текста сообщения — как в Tag, обычным текстом (без ссылки)."""
    name = _MARKDOWN_RE.sub(r"\\\1", " ".join((name or "").split()))
    return name.replace("~", "~\u200b").replace("@", "@\u200b")


def channel_link(name: str | None, team: str | None, slug: str | None) -> str:
    """Название канала ссылкой на него (изм. 2026-10-30). В адресе указана команда, поэтому
    это точно нужный канал; «~имя» в ЛС Tag ищет по всем командам и может найти чужой.
    Команду или URL-имя узнать не удалось — название обычным текстом."""
    text = channel_text(name)
    if not team or not slug:
        return text
    return f"[{text}]({MM_SITE_URL}/{quote(team, safe='')}/channels/{quote(slug, safe='')})"


def draft_channel(d: dict) -> str:
    """Название канала из анкеты (его только что вернул Tag при проверке канала)."""
    return channel_link(d.get("channel_display_name") or d.get("channel_name") or d.get("channel_id"),
                        d.get("team_name"), d.get("channel_name"))


def status_label(c: dict) -> tuple[str, str]:
    """(значок, подпись) статуса. Удалённый розыгрыш хранится как cancelled с причиной
    deleted (удалил организатор) или announce_deleted (анонс удалили из канала)."""
    if c["status"] == "cancelled" and (c.get("fail_reason") or "").endswith("deleted"):
        return texts.STATUS_LABELS["deleted"]
    return texts.STATUS_LABELS[c["status"]]


def announce_heading(c: dict) -> str:
    """Заголовок анонса: в канале идёт текстом сообщения над рамкой."""
    return texts.ANNOUNCE_HEADING.format(title=heading_title(c))


def announce_text(c: dict, count: int, footer: str) -> str:
    """Текст анонса под заголовком. footer — последняя строка (приглашение, «приём завершён» и т.п.)."""
    start = timeutil.fmt(timeutil.from_iso(c["start_at"])) if c.get("start_at") \
        else texts.ANNOUNCE_START_IMMEDIATE
    return texts.ANNOUNCE.format(
        prize=c["prize"],
        start=start,
        end=timeutil.fmt(timeutil.from_iso(c["end_at"])),
        winners_count=fmt_int(c["winners_count"]),
        count=fmt_int(count),
        footer=footer,
    )


def preview_text(d: dict) -> str:
    """Предпросмотр в ЛС: заголовок + анонс со счётчиком 0 и пометкой про кнопку."""
    footer = texts.ANNOUNCE_FOOTER_ACTIVE + "\n" + texts.PREVIEW_JOIN_NOTE
    return (texts.PREVIEW_HEADER.format(channel=draft_channel(d)) + "\n\n"
            + announce_heading(d) + "\n" + announce_text(d, 0, footer))


# ---------------------------------------------------------------------------
# Итоги (§5.6 TZ.md)
# ---------------------------------------------------------------------------

def mention(username: str) -> str:
    return f"@{username}"


def join_ru(items: list[str]) -> str:
    """['@a', '@b', '@c'] -> '@a, @b и @c'; два — '@a и @b'; один — '@a'."""
    if len(items) <= 1:
        return "".join(items)
    return ", ".join(items[:-1]) + " и " + items[-1]


def results_text(c: dict, usernames: list[str], participants: int, list_limit: int,
                 file_attached: bool = True) -> str:
    """Пост итогов. До list_limit победителей — упоминания в тексте (каждый получит
    уведомление), больше — только число: полный список идёт файлом к посту.
    file_attached=False — файл приложить не удалось, текст говорит об этом."""
    header = texts.RESULTS_HEADER.format(title=heading_title(c))
    if not usernames:
        return header + "\n" + texts.RESULTS_EMPTY
    count = fmt_int(participants)
    if needs_winners_file(usernames, list_limit):
        tpl = texts.RESULTS_FILE if file_attached else texts.RESULTS_FILE_FAILED
        line = tpl.format(count=count, k=fmt_int(len(usernames)))
    elif len(usernames) == 1:
        line = texts.RESULTS_ONE.format(count=count, winner=mention(usernames[0]))
    else:
        line = texts.RESULTS_MANY.format(count=count, winners=join_ru([mention(u) for u in usernames]))
    return "\n".join((header, line, texts.RESULTS_FOOTER))


def needs_winners_file(usernames: list[str], list_limit: int) -> bool:
    return len(usernames) > list_limit


def card_text(c: dict, participants: int, winners: list[str], winners_total: int, channel: str) -> str:
    """Карточка конкурса в «Мои конкурсы» (§4.8 TZ.md). winners — первые победители
    (для завершённого конкурса), winners_total — их общее число, channel — название канала."""
    icon, label = status_label(c)
    text = texts.MY_CARD.format(
        icon=icon, title=c["title"], status=label, channel=channel, channel_id=c["channel_id"],
        start=timeutil.fmt(timeutil.from_iso(c["start_at"])), end=timeutil.fmt(timeutil.from_iso(c["end_at"])),
        winners_count=fmt_int(c["winners_count"]), count=fmt_int(participants),
    )
    if winners:
        line = texts.MY_CARD_WINNERS.format(winners=", ".join(mention(u) for u in winners))
        if winners_total > len(winners):
            line += texts.FINISHED_WINNERS_MORE.format(n=fmt_int(winners_total - len(winners)))
        text += "\n" + line
    return text


def creator_summary(c: dict, usernames: list[str], participants: int, preview_limit: int) -> str:
    """Сводка итогов организатору: число участников и победителей, первые победители."""
    text = texts.FINISHED_TO_CREATOR.format(title=c["title"], count=fmt_int(participants),
                                            k=fmt_int(len(usernames)))
    if not usernames:
        return text + "\n" + texts.FINISHED_NO_PARTICIPANTS
    shown = ", ".join(mention(u) for u in usernames[:preview_limit])
    rest = len(usernames) - preview_limit
    line = texts.FINISHED_WINNERS.format(winners=shown)
    if rest > 0:
        line += texts.FINISHED_WINNERS_MORE.format(n=fmt_int(rest))
    return text + "\n" + line + "\n" + texts.FINISHED_CSV_NOTE
