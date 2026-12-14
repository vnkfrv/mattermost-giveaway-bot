"""
Слой БД (§10 TZ.md): SQLite через aiosqlite, схема, миграции (PRAGMA user_version)
и общие примитивы доступа.

Таблицы: contests (конкурсы и их статусы), participants, winners, drafts (анкеты,
которые заполняются в мастере). Все даты — строки ISO в UTC (timeutil.to_iso).

Соединение одно на процесс и открыто в autocommit (isolation_level=None):
одиночная запись атомарна сама по себе, а многошаговые транзакции идут через
`transaction()` (BEGIN IMMEDIATE … COMMIT). ВСЕ обращения — и записи, и чтения —
сериализуются общим asyncio.Lock: на одном соединении корутина, вклинившаяся между
BEGIN и COMMIT другой корутины, попала бы в чужую транзакцию, а чтение увидело бы
ещё не закоммиченные (и, возможно, откатываемые) данные. Внутри transaction()
функции этого модуля не вызывать — только c.execute (замок не реентерабельный).

Автоматически удаляются только просроченные черновики и конкурсы, закончившиеся
больше CONTEST_RETENTION_DAYS дней назад (purge_old_contests). Режима сброса БД при
старте нет.
"""

import asyncio
import json
import os
import sqlite3
from contextlib import asynccontextmanager

import aiosqlite

from config import DB_PATH, IMAGES_DIR, DRAFT_IMAGES_DIR, log
from timeutil import now_iso

SCHEMA_VERSION = 1

_conn: aiosqlite.Connection | None = None
_lock = asyncio.Lock()

# Статусы конкурса (§3 TZ.md).
STATUSES = ("scheduled", "publishing", "active", "drawing", "finished", "cancelled", "failed")

_SCHEMA_V1 = """
CREATE TABLE IF NOT EXISTS contests (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    creator_id           TEXT NOT NULL,
    creator_username     TEXT NOT NULL,
    title                TEXT NOT NULL,
    prize                TEXT NOT NULL,
    channel_id           TEXT NOT NULL,
    channel_name         TEXT NOT NULL,
    channel_display_name TEXT,
    team_id              TEXT,
    start_mode           TEXT NOT NULL DEFAULT 'scheduled'
                         CHECK (start_mode IN ('scheduled', 'immediate')),
    start_at             TEXT NOT NULL,
    end_at               TEXT NOT NULL,
    winners_count        INTEGER NOT NULL CHECK (winners_count >= 1),
    image_path           TEXT,
    status               TEXT NOT NULL
                         CHECK (status IN ('scheduled', 'publishing', 'active', 'drawing',
                                           'finished', 'cancelled', 'failed')),
    reminder_due         INTEGER NOT NULL DEFAULT 0,
    reminder_sent        INTEGER NOT NULL DEFAULT 0,
    access_warned        INTEGER NOT NULL DEFAULT 0,
    announce_post_id     TEXT,
    result_post_id       TEXT,
    fail_reason          TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL,
    published_at         TEXT,
    finished_at          TEXT,
    cancelled_at         TEXT
);
CREATE INDEX IF NOT EXISTS idx_contests_status_start ON contests (status, start_at);
CREATE INDEX IF NOT EXISTS idx_contests_status_end   ON contests (status, end_at);
CREATE INDEX IF NOT EXISTS idx_contests_creator      ON contests (creator_id, created_at);

CREATE TABLE IF NOT EXISTS participants (
    contest_id INTEGER NOT NULL REFERENCES contests (id),
    user_id    TEXT NOT NULL,
    username   TEXT NOT NULL,
    joined_at  TEXT NOT NULL,
    PRIMARY KEY (contest_id, user_id)
);

CREATE TABLE IF NOT EXISTS winners (
    contest_id INTEGER NOT NULL REFERENCES contests (id),
    place      INTEGER NOT NULL,
    user_id    TEXT NOT NULL,
    username   TEXT NOT NULL,
    PRIMARY KEY (contest_id, place),
    UNIQUE (contest_id, user_id)
);

CREATE TABLE IF NOT EXISTS drafts (
    user_id        TEXT PRIMARY KEY,
    token          TEXT NOT NULL,
    step           TEXT NOT NULL,
    edit_mode      INTEGER NOT NULL DEFAULT 0,
    data           TEXT NOT NULL DEFAULT '{}',
    prompt_post_id TEXT,
    updated_at     TEXT NOT NULL
);
"""

# Пошаговые миграции: версия -> SQL, переводящий схему из (версия-1) в версию.
_MIGRATIONS = {1: _SCHEMA_V1}


async def connect() -> aiosqlite.Connection:
    global _conn
    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    os.makedirs(IMAGES_DIR, exist_ok=True)
    os.makedirs(DRAFT_IMAGES_DIR, exist_ok=True)

    _conn = await aiosqlite.connect(DB_PATH, isolation_level=None)
    _conn.row_factory = aiosqlite.Row
    await _conn.execute("PRAGMA journal_mode = WAL")
    await _conn.execute("PRAGMA synchronous = NORMAL")
    await _conn.execute("PRAGMA busy_timeout = 5000")
    await _conn.execute("PRAGMA foreign_keys = ON")
    await _migrate()
    return _conn


def conn() -> aiosqlite.Connection:
    if _conn is None:
        raise RuntimeError("БД не инициализирована — сначала вызовите db.connect()")
    return _conn


async def close():
    global _conn
    if _conn is not None:
        await _conn.close()
        _conn = None


async def _migrate():
    cur = await _conn.execute("PRAGMA user_version")
    (version,) = await cur.fetchone()

    if version > SCHEMA_VERSION:
        raise RuntimeError(
            f"Схема БД v{version} новее, чем умеет этот код (v{SCHEMA_VERSION}) — "
            "обновите бота или проверьте DB_PATH."
        )
    if version == SCHEMA_VERSION:
        log.info("БД на schema v%s: %s", version, DB_PATH)
        return

    for target in range(version + 1, SCHEMA_VERSION + 1):
        async with _lock:
            # executescript сам коммитит; user_version внутри скрипта — чтобы версия
            # и таблицы менялись вместе.
            await _conn.executescript(
                "BEGIN;\n" + _MIGRATIONS[target] + f"\nPRAGMA user_version = {target};\nCOMMIT;"
            )
        log.info("БД мигрирована до schema v%s: %s", target, DB_PATH)


# ---------------------------------------------------------------------------
# Примитивы доступа
# ---------------------------------------------------------------------------

@asynccontextmanager
async def transaction():
    """Многошаговая транзакция: async with db.transaction() as c: await c.execute(...)

    BEGIN и COMMIT — внутри try: если отмена задачи (остановка бота) пришлась на BEGIN
    или COMMIT не прошёл (диск полон, ошибка ввода-вывода), соединение не должно
    остаться внутри транзакции — иначе каждая следующая запись падала бы с «cannot start
    a transaction within a transaction» до перезапуска. Откат защищён от повторной
    отмены (shield); «транзакции уже нет» при откате — не ошибка."""
    c = conn()
    async with _lock:
        try:
            await c.execute("BEGIN IMMEDIATE")
            yield c
            await c.execute("COMMIT")
        except BaseException:
            await asyncio.shield(_rollback(c))
            raise


async def _rollback(c: aiosqlite.Connection):
    try:
        await c.execute("ROLLBACK")
    except sqlite3.OperationalError:
        pass  # транзакции нет: BEGIN не прошёл, COMMIT успел, или SQLite откатил сам


async def execute(sql: str, params=()) -> int:
    """Одиночная запись (autocommit). Возвращает число изменённых строк — по нему
    проверяются атомарные переходы статусов (UPDATE … WHERE status=?)."""
    c = conn()
    async with _lock:
        cur = await c.execute(sql, params)
        return cur.rowcount


async def fetchone(sql: str, params=()) -> dict | None:
    c = conn()
    async with _lock:
        cur = await c.execute(sql, params)
        row = await cur.fetchone()
    return dict(row) if row is not None else None


async def fetchall(sql: str, params=()) -> list[dict]:
    c = conn()
    async with _lock:
        cur = await c.execute(sql, params)
        rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def fetchval(sql: str, params=()):
    c = conn()
    async with _lock:
        cur = await c.execute(sql, params)
        row = await cur.fetchone()
    return row[0] if row is not None else None


# ---------------------------------------------------------------------------
# Черновики (анкеты мастера)
# ---------------------------------------------------------------------------

async def get_draft(user_id: str) -> dict | None:
    """Черновик пользователя: dict с полями таблицы drafts, data — уже dict."""
    row = await fetchone("SELECT * FROM drafts WHERE user_id = ?", (user_id,))
    if row is None:
        return None
    row["data"] = json.loads(row["data"] or "{}")
    return row


async def save_draft(draft: dict):
    """Сохраняет черновик целиком и продлевает его срок жизни (updated_at = сейчас)."""
    draft["updated_at"] = now_iso()
    await execute(
        "INSERT OR REPLACE INTO drafts (user_id, token, step, edit_mode, data, prompt_post_id, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (draft["user_id"], draft["token"], draft["step"], int(draft.get("edit_mode") or 0),
         json.dumps(draft["data"], ensure_ascii=False), draft.get("prompt_post_id"), draft["updated_at"]),
    )


async def delete_draft(user_id: str):
    await execute("DELETE FROM drafts WHERE user_id = ?", (user_id,))


async def draft_image_paths() -> set[str]:
    """Картинки, на которые ссылаются живые черновики (для уборки брошенных файлов)."""
    paths = set()
    for row in await fetchall("SELECT data FROM drafts"):
        try:
            path = json.loads(row["data"] or "{}").get("image_path")
        except (ValueError, AttributeError):
            continue
        if path:
            paths.add(path)
    return paths


# ---------------------------------------------------------------------------
# Конкурсы
# ---------------------------------------------------------------------------

async def create_contest(row: dict, draft_user_id: str, place_image=None) -> int:
    """Создаёт конкурс и удаляет черновик одной транзакцией; возвращает id.

    place_image(contest_id) -> относительный путь картинки или None: вызывается
    внутри транзакции, когда id уже известен (копирует файл из папки черновиков).
    Если он бросит исключение, конкурс не создастся, а черновик останется.
    Ключи row — имена колонок contests (задаются кодом, не пользователем).
    """
    cols = list(row)
    async with transaction() as c:
        cur = await c.execute(
            f"INSERT INTO contests ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
            [row[k] for k in cols],
        )
        contest_id = cur.lastrowid
        if place_image is not None:
            image_path = place_image(contest_id)
            if image_path:
                await c.execute("UPDATE contests SET image_path = ? WHERE id = ?", (image_path, contest_id))
        await c.execute("DELETE FROM drafts WHERE user_id = ?", (draft_user_id,))
    return contest_id


async def get_contest(contest_id: int) -> dict | None:
    return await fetchone("SELECT * FROM contests WHERE id = ?", (contest_id,))


async def set_status(contest_id: int, from_status: str, to_status: str, **fields) -> bool:
    """Атомарный переход статуса (§3 TZ.md): срабатывает, только если конкурс сейчас
    в from_status. Заодно пишет поля fields. True — переход выполнен этим вызовом."""
    sets = ["status = ?", "updated_at = ?"] + [f"{k} = ?" for k in fields]
    params = [to_status, now_iso(), *fields.values(), contest_id, from_status]
    return await execute(f"UPDATE contests SET {', '.join(sets)} WHERE id = ? AND status = ?", params) == 1


async def set_flag_once(contest_id: int, flag: str, extra_where: str = "") -> bool:
    """Поднимает флаг 0 -> 1 (reminder_sent, access_warned). True — поднял именно этот
    вызов (значит, уведомление ещё не отправлялось)."""
    if flag not in ("reminder_sent", "access_warned"):
        raise ValueError(flag)
    where = f" AND {extra_where}" if extra_where else ""
    return await execute(
        f"UPDATE contests SET {flag} = 1, updated_at = ? WHERE id = ? AND {flag} = 0{where}",
        (now_iso(), contest_id),
    ) == 1


async def due_reminders(now: str, horizon: str) -> list[dict]:
    """Запланированные конкурсы, которым пора напомнить: старт в (now, horizon]."""
    return await fetchall(
        "SELECT * FROM contests WHERE status = 'scheduled' AND reminder_due = 1 AND reminder_sent = 0"
        " AND start_at > ? AND start_at <= ? ORDER BY start_at",
        (now, horizon),
    )


async def due_publications(now: str) -> list[int]:
    """id конкурсов, которые пора публиковать, и прерванных публикаций."""
    rows = await fetchall(
        "SELECT id FROM contests WHERE status = 'publishing'"
        " OR (status = 'scheduled' AND start_at <= ?) ORDER BY start_at",
        (now,),
    )
    return [r["id"] for r in rows]


async def due_finishes(now: str) -> list[int]:
    """id конкурсов, приём заявок которых закончился, и прерванных розыгрышей."""
    rows = await fetchall(
        "SELECT id FROM contests WHERE status = 'drawing'"
        " OR (status = 'active' AND end_at <= ?) ORDER BY end_at",
        (now,),
    )
    return [r["id"] for r in rows]


async def set_result_post(contest_id: int, post_id: str):
    await execute("UPDATE contests SET result_post_id = ?, updated_at = ? WHERE id = ?",
                  (post_id, now_iso(), contest_id))


async def my_contests(creator_id: str, limit: int) -> list[dict]:
    """Конкурсы организатора для «Мои конкурсы» (§4.8 TZ.md): сначала идущие
    (active и служебные publishing/drawing), затем запланированные — по дате старта;
    дальше завершённые, отменённые и несостоявшиеся — от новых к старым."""
    return await fetchall(
        "SELECT c.*, (SELECT COUNT(*) FROM participants p WHERE p.contest_id = c.id) AS participants"
        " FROM contests c WHERE c.creator_id = ?"
        " ORDER BY CASE WHEN c.status IN ('active', 'publishing', 'drawing') THEN 0"
        "               WHEN c.status = 'scheduled' THEN 1 ELSE 2 END,"
        "          CASE WHEN c.status IN ('active', 'publishing', 'drawing', 'scheduled') THEN c.start_at END,"
        "          COALESCE(c.finished_at, c.cancelled_at, c.updated_at) DESC, c.id DESC"
        " LIMIT ?",
        (creator_id, limit),
    )


async def purge_old_contests(cutoff: str) -> list[dict]:
    """Удаляет конкурсы, закончившиеся (finished / cancelled / failed) раньше cutoff,
    вместе с участниками и победителями (изм. 2026-10-28). Возвращает удалённые строки
    (id, image_path) — картинки с диска убирает вызывающий."""
    ended = "COALESCE(finished_at, cancelled_at, updated_at)"
    async with transaction() as c:
        cur = await c.execute(
            f"SELECT id, image_path FROM contests WHERE status IN ('finished', 'cancelled', 'failed') AND {ended} < ?",
            (cutoff,))
        rows = [dict(r) for r in await cur.fetchall()]
        if rows:
            ids = [(r["id"],) for r in rows]
            await c.executemany("DELETE FROM winners WHERE contest_id = ?", ids)
            await c.executemany("DELETE FROM participants WHERE contest_id = ?", ids)
            await c.executemany("DELETE FROM contests WHERE id = ?", ids)
    return rows


async def clear_announce_post(contest_id: int):
    """Анонс удалённого розыгрыша убран из канала — его id больше не нужен."""
    await execute("UPDATE contests SET announce_post_id = NULL WHERE id = ?", (contest_id,))


async def deleted_with_announcement() -> list[dict]:
    """Розыгрыши, удалённые организатором, чей анонс ещё не удалось убрать из канала."""
    return await fetchall("SELECT id, announce_post_id FROM contests WHERE status = 'cancelled'"
                          " AND fail_reason = 'deleted' AND announce_post_id IS NOT NULL")


async def contest_image_paths() -> set[str]:
    """Картинки (относительные пути), на которые ссылаются конкурсы."""
    return {r["image_path"] for r in await fetchall("SELECT image_path FROM contests WHERE image_path IS NOT NULL")}


async def count_my_contests(creator_id: str) -> int:
    return await fetchval("SELECT COUNT(*) FROM contests WHERE creator_id = ?", (creator_id,))


async def count_open_contests(creator_id: str) -> int:
    """Незавершённые конкурсы организатора: запланированные и идущие."""
    return await fetchval(
        "SELECT COUNT(*) FROM contests WHERE creator_id = ?"
        " AND status IN ('scheduled', 'publishing', 'active', 'drawing')",
        (creator_id,),
    )


async def active_with_counts() -> list[dict]:
    """Активные конкурсы с опубликованным анонсом и текущим числом участников."""
    return await fetchall(
        "SELECT c.*, (SELECT COUNT(*) FROM participants p WHERE p.contest_id = c.id) AS participants"
        " FROM contests c WHERE c.status = 'active' AND c.announce_post_id IS NOT NULL"
    )


# ---------------------------------------------------------------------------
# Участники
# ---------------------------------------------------------------------------

async def add_participant(contest_id: int, user_id: str, username: str, now: str) -> bool:
    """Записывает участника одним запросом: только пока конкурс active и end_at не
    наступил. False — уже участвует или приём закрыт (различает is_participant)."""
    return await execute(
        "INSERT OR IGNORE INTO participants (contest_id, user_id, username, joined_at)"
        " SELECT ?, ?, ?, ? WHERE EXISTS"
        " (SELECT 1 FROM contests WHERE id = ? AND status = 'active' AND end_at > ?)",
        (contest_id, user_id, username, now, contest_id, now),
    ) == 1


async def is_participant(contest_id: int, user_id: str) -> bool:
    return await fetchval(
        "SELECT 1 FROM participants WHERE contest_id = ? AND user_id = ?", (contest_id, user_id)
    ) is not None


async def count_participants(contest_id: int) -> int:
    return await fetchval("SELECT COUNT(*) FROM participants WHERE contest_id = ?", (contest_id,))


async def list_participants(contest_id: int) -> list[dict]:
    return await fetchall(
        "SELECT user_id, username, joined_at FROM participants WHERE contest_id = ? ORDER BY joined_at, user_id",
        (contest_id,),
    )


# ---------------------------------------------------------------------------
# Победители
# ---------------------------------------------------------------------------

async def list_winners(contest_id: int) -> list[dict]:
    """Победители по местам (с временем участия — для CSV)."""
    return await fetchall(
        "SELECT w.place, w.user_id, w.username, p.joined_at FROM winners w"
        " LEFT JOIN participants p ON p.contest_id = w.contest_id AND p.user_id = w.user_id"
        " WHERE w.contest_id = ? ORDER BY w.place",
        (contest_id,),
    )


async def winners_preview(contest_id: int, limit: int) -> tuple[list[str], int]:
    """Первые limit победителей (username по местам) и их общее число."""
    rows = await fetchall("SELECT username FROM winners WHERE contest_id = ? ORDER BY place LIMIT ?",
                          (contest_id, limit))
    total = await fetchval("SELECT COUNT(*) FROM winners WHERE contest_id = ?", (contest_id,))
    return [r["username"] for r in rows], total


async def save_winners(contest_id: int, winners: list[dict]):
    """Записывает победителей одной транзакцией (места 1..k по порядку списка)."""
    async with transaction() as c:
        await c.executemany(
            "INSERT INTO winners (contest_id, place, user_id, username) VALUES (?, ?, ?, ?)",
            [(contest_id, place, w["user_id"], w["username"]) for place, w in enumerate(winners, 1)],
        )


async def expired_draft_users(before: str) -> list[str]:
    rows = await fetchall("SELECT user_id FROM drafts WHERE updated_at < ?", (before,))
    return [r["user_id"] for r in rows]


# ---------------------------------------------------------------------------
# Сводка для лога при старте
# ---------------------------------------------------------------------------

async def contests_summary() -> dict[str, int]:
    """Число конкурсов по статусам (только непустые)."""
    rows = await fetchall("SELECT status, COUNT(*) AS n FROM contests GROUP BY status")
    return {r["status"]: r["n"] for r in rows}
