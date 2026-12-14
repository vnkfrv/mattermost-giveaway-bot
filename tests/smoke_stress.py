"""Нагрузочный тест mattermost-giveaway-bot на поддельном Mattermost (фейки — из smoke_hardening).
Запуск: PYTHONPATH=<mattermost-giveaway-bot> python smoke_stress.py"""

import asyncio
import sys
import time
from datetime import timedelta

import smoke_hardening as h

passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {name}")
    else:
        failed += 1
        print(f"  ✗ {name}  {detail}")


def body(p):
    """Текст поста: message и, у карточки (анонс, «Мои конкурсы»), текст вложения."""
    atts = (p.get("props") or {}).get("attachments") or []
    return "\n".join(t for t in (p.get("message"), atts[0].get("text") if atts else "") if t)


async def stress_joins():
    print("3000 участников жмут «Я участвую!» одновременно, каждый дважды")
    cid = await h.make_contest(n_participants=0)
    ctx = h.dispatch.sign({"action": "join", "contest_id": str(cid)})
    users = [f"s{i:05d}".ljust(26, "x") for i in range(3000)]
    payloads = [{"user_id": u, "user_name": u, "channel_id": h.GOOD, "context": ctx} for u in users * 2]
    t0 = time.monotonic()
    results = await asyncio.gather(*(h.dispatch.handle_button(p) for p in payloads), return_exceptions=True)
    dt = time.monotonic() - t0
    errors = [r for r in results if isinstance(r, Exception)]
    n = await h.db.count_participants(cid)
    check(f"6000 нажатий за {dt:.1f} с: без исключений, ровно 3000 участников", not errors and n == 3000,
          f"ошибок {len(errors)}, участников {n}")
    replies = [p["message"] for u in users for p in h.fake.posts.in_channel(f"dm-{u}")]
    ok = sum(m.startswith("✅") for m in replies)
    check("в канале ничего; каждому ровно одно «Вы участвуете» в личку, повторное нажатие — молча",
          all(r == {} for r in results) and ok == 3000 and len(replies) == 3000, f"ok={ok} всего={len(replies)}")
    t0 = time.monotonic()
    h.giveaway._rendered_counts.pop(cid, None)
    await h.giveaway.refresh_counters()
    ann = h.fake.posts.posts[(await h.db.get_contest(cid))["announce_post_id"]]
    check(f"счётчик в анонсе — 3 000 ({time.monotonic() - t0:.2f} с)", "👥 Участников: 3 000" in body(ann))
    return cid


async def stress_many_finish():
    print("150 конкурсов заканчиваются в один шаг планировщика")
    h.giveaway._NOTIFY_RETRY_SEC = 0
    ids = []
    for _ in range(150):
        ids.append(await h.make_contest(winners=3, n_participants=20))
    for cid in ids:
        await h.close(cid)
    n_dm0 = len([p for p in h.dms() if p["message"].startswith("🏁")])
    t0 = time.monotonic()
    await h.scheduler.tick()
    dt = time.monotonic() - t0
    statuses = [await h.status(cid) for cid in ids]
    posts = [len(h.results_posts(cid)) for cid in ids]
    winners = [len(await h.db.list_winners(cid)) for cid in ids]
    summaries = len([p for p in h.dms() if p["message"].startswith("🏁")]) - n_dm0
    check(f"все 150 завершены за один шаг ({dt:.1f} с)", statuses.count("finished") == 150,
          str({s: statuses.count(s) for s in set(statuses)}))
    check("у каждого ровно один пост итогов и 3 победителя", set(posts) == {1} and set(winners) == {3})
    check("организатору ровно 150 сводок — по одной на конкурс", summaries == 150, str(summaries))
    await h.scheduler.tick()
    check("следующий шаг ничего не дублирует", [len(h.results_posts(c)) for c in ids] == posts
          and len([p for p in h.dms() if p["message"].startswith("🏁")]) - n_dm0 == 150)


async def stress_wizards():
    print("60 человек одновременно заполняют анкеты")
    users = [h.U(f"w{i:03d}".ljust(26, "y")) for i in range(60)]
    start = timeutil_fmt(1)
    end = timeutil_fmt(3)

    async def flow(u):
        h.wizard._last_welcome.pop(u.id, None)
        await u.dm("привет")
        await u.press(h.texts.BTN_CREATE)
        await u.dm(h.GOOD)
        await u.dm(f"приза {u.id[:4]}")
        await u.dm("Описание")
        await u.dm(start)
        await u.dm(end)
        await u.dm("2")
        await u.press(h.texts.BTN_SKIP_IMAGE)
        await u.press(h.texts.BTN_CONFIRM)

    t0 = time.monotonic()
    res = await asyncio.gather(*(flow(u) for u in users), return_exceptions=True)
    dt = time.monotonic() - t0
    errors = [r for r in res if isinstance(r, Exception)]
    created = await h.db.fetchval("SELECT COUNT(*) FROM contests WHERE creator_id LIKE 'w%' AND status = 'scheduled'")
    titles = await h.db.fetchall("SELECT creator_id, title FROM contests WHERE creator_id LIKE 'w%'")
    mixed = [r for r in titles if r["title"] != f"приза {r['creator_id'][:4]}"]
    generic = sum(1 for u in users for p in u.posts() if p["message"] == h.texts.GENERIC_ERROR)
    check(f"60 анкет параллельно за {dt:.1f} с → 60 конкурсов, без исключений", not errors and created == 60,
          f"ошибок {len(errors)}, создано {created}")
    check("ответы не перепутались между людьми (название у каждого своё)", not mixed, str(mixed[:3]))
    check("ни одного «Что-то пошло не так»", generic == 0, str(generic))


def timeutil_fmt(days):
    return h.timeutil.fmt(h.timeutil.now_utc() + timedelta(days=days))


async def stress_counters():
    print("Счётчики: 200 активных конкурсов, у всех новые участники")
    ids = [await h.make_contest(n_participants=5) for _ in range(200)]
    for cid in ids:
        h.giveaway._rendered_counts[cid] = 0
    t0 = time.monotonic()
    await h.giveaway.refresh_counters()
    dt = time.monotonic() - t0
    anns = [(await h.db.get_contest(c))["announce_post_id"] for c in ids]
    ok = all("👥 Участников: 5" in body(h.fake.posts.posts[a]) for a in anns)
    check(f"200 анонсов перерисованы за {dt:.2f} с", ok and dt < 30)
    t0 = time.monotonic()
    await h.giveaway.refresh_counters()
    check(f"без изменений — ни одной правки ({time.monotonic() - t0:.2f} с)", time.monotonic() - t0 < 5)
    for cid in ids:
        await h.db.execute("UPDATE contests SET status = 'finished' WHERE id = ?", (cid,))


async def amain():
    await h.db.connect()
    h.wizard.register_actions()
    h.giveaway.register_actions()
    import contests
    contests.register_actions()
    h.wizard.MAX_OPEN_CONTESTS = 0
    try:
        for t in (stress_joins, stress_many_finish, stress_wizards, stress_counters):
            try:
                await t()
            except Exception as e:  # noqa: BLE001
                global failed
                failed += 1
                import traceback
                traceback.print_exc()
                print(f"  ✗ {t.__name__} упал: {e!r}")
    finally:
        await h.db.close()


if __name__ == "__main__":
    import logging
    logging.getLogger().setLevel(logging.WARNING)
    asyncio.run(amain())
    print(f"\nИтого: {passed} ✓, {failed} ✗")
    sys.exit(1 if failed else 0)
