"""
CSV победителей: полный — организатору в ЛС (§4.9 TZ.md), короткий (место и ник) —
к посту итогов в канале, когда победителей больше WINNERS_PREVIEW_LIMIT (§5.6).

UTF-8 с BOM и разделитель «;» — так файл сразу правильно открывается в Excel с
русской локалью. Ячейки, начинающиеся с = + - @, экранируются апострофом (защита
от CSV-инъекции, как в mattermost-promo-bot/report.py): username начинается с @ только у
нас в упоминаниях, но защищаем все текстовые поля одинаково.
"""

import csv
import io

import timeutil

CSV_HEADER = ["место", "username", "user_id", "время участия (МСК)"]
PUBLIC_CSV_HEADER = ["место", "username"]


def _csv_safe(value) -> str:
    s = "" if value is None else str(value)
    if s and s[0] in ("=", "+", "-", "@"):
        return "'" + s
    return s


def _csv(header: list[str], rows) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(header)
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")


def winners_csv(winners: list[dict]) -> bytes:
    """Полный список для организатора. winners — строки db.list_winners
    (place, user_id, username, joined_at)."""
    def row(w):
        joined = timeutil.fmt(timeutil.from_iso(w["joined_at"])) if w.get("joined_at") else ""
        return [w["place"], _csv_safe(w["username"]), _csv_safe(w["user_id"]), joined]
    return _csv(CSV_HEADER, (row(w) for w in winners))


def public_winners_csv(winners: list[dict]) -> bytes:
    """Список для поста итогов в канале: только место и ник."""
    return _csv(PUBLIC_CSV_HEADER, ([w["place"], _csv_safe(w["username"])] for w in winners))


def csv_filename(contest_id: int) -> str:
    """Полный CSV организатору."""
    return f"winners_{contest_id}_full.csv"


def public_csv_filename(contest_id: int) -> str:
    """CSV к посту итогов в канале."""
    return f"winners_{contest_id}.csv"
