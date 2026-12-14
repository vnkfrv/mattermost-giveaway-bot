"""Проверка текстов после перехода на «РОЗЫГРЫШ {название}» (2026-10-20).
Запуск: PYTHONPATH=<mattermost-giveaway-bot> python smoke_texts.py"""

import os
import re
import string
import sys
import tempfile

TMP = tempfile.mkdtemp(prefix="giveaway_texts_")
os.environ.update({
    "URL": "mm.example.local", "BOT_TOKEN": "tok", "BOT_USERNAME": "giveawaybot",
    "BOT_PUBLIC_URL": "http://10.0.0.1:8087", "BUTTON_SECRET": "s" * 32,
    "DB_PATH": os.path.join(TMP, "data", "giveaway.db"), "IMAGES_DIR": os.path.join(TMP, "data", "images"),
})

import render  # noqa: E402
import texts  # noqa: E402
import validators  # noqa: E402

passed = failed = 0


def check(name, cond, detail=""):
    global passed, failed
    if cond:
        passed += 1
        print(f"  ✓ {name}")
    else:
        failed += 1
        print(f"  ✗ {name}  {detail}")


print("Название: как ввёл организатор (изм. 2026-10-28)")
cases = {
    "Розыгрыш мерча": "Розыгрыш мерча",
    "РОЗЫГРЫШ: МЕРЧА!": "РОЗЫГРЫШ: МЕРЧА!",
    "«Новогодний» розыгрыш": "«Новогодний» розыгрыш",
    '"ноутбука"': '"ноутбука"',
    "розыгрыш": "розыгрыш",
    "  Розыгрыш   iPhone  17 ": "Розыгрыш iPhone 17",
    "строка\nвторая": "строка вторая",
    "@channel, привет": "@\u200bchannel, привет",
}
for raw, want in cases.items():
    got, err = validators.title(raw)
    check(f"{raw!r} → {want!r}", got == want and err is None, f"{got!r} {err!r}")
for raw in ("", "   ", "x" * 101):
    got, err = validators.title(raw)
    check(f"{raw[:10]!r}… → TITLE_INVALID", got is None and err == texts.TITLE_INVALID.format(max=100), repr(err))

print("Тексты с {title}")
consts = {k: v for k, v in vars(texts).items() if k.isupper() and isinstance(v, str)}
with_title = {k: v for k, v in consts.items() if "{title}" in v}
check(f"текстов с {{title}}: {len(with_title)}", len(with_title) >= 12, str(sorted(with_title)))
headings = {"ANNOUNCE_HEADING", "RESULTS_HEADER"}
unquoted = [k for k, v in with_title.items() if k not in headings and "«{title}»" not in v]
check("в сообщениях название в «ёлочках» (кроме заголовков анонса и итогов)", not unquoted, str(unquoted))
glued = [k for k, v in consts.items() if re.search(r"(?i)розыгрыш[аеу]?\s+\{title\}", v)]
check("нигде нет жёсткой связки «РОЗЫГРЫШ {title}»", not glued, str(glued))
check("заголовок анонса — «🎁 {title}», итогов — «🏆 Итоги: {title}»",
      texts.ANNOUNCE_HEADING == "**🎁 {title}**" and texts.RESULTS_HEADER == "**🏆 Итоги: {title}**")
leftovers = [k for k, v in consts.items() if re.search(r"Разыграно|\{prize\}", v) and k != "ANNOUNCE"]
check("«Разыграно: {prize}» больше нигде нет (описание — только в анонсе)", not leftovers, str(leftovers))

print("Все тексты форматируются")
NO_FORMAT = {"WIZARD_INTRO"}
problems = []
for k, v in consts.items():
    if k in NO_FORMAT:
        continue
    try:
        fields = {f for _, f, _, _ in string.Formatter().parse(v) if f}
        v.format(**{f: "X" for f in fields})
    except (ValueError, KeyError, IndexError) as e:
        problems.append(f"{k}: {e}")
check("format() без ошибок у всех текстов, кроме WIZARD_INTRO", not problems, "; ".join(problems))

print("Канал и название сервера (изм. 2026-10-28)")
all_texts = dict(consts)
all_texts.update({f"BTN_EDIT_FIELDS.{k}": v for k, v in texts.BTN_EDIT_FIELDS.items()})
all_texts.update({f"STATUS_LABELS.{k}": " ".join(v) for k, v in texts.STATUS_LABELS.items()})
with_channel = [k for k, v in all_texts.items() if "~" in v or "{channel_name}" in v]
check("ни в одном тексте нет ~канала и {channel_name}", not with_channel, str(with_channel))
with_mm = [k for k, v in all_texts.items() if "mattermost" in v.lower()]
check("в текстах нет слова Mattermost", not with_mm, str(with_mm))
check("сервер в текстах называется Tag", "Tag" in texts.WELCOME and "Tag" in texts.IMAGE_DOWNLOAD_FAILED)

print("Анонс и итоги")
c = {"title": "Новогодний мерч!", "prize": "Дарим трём коллегам худи!", "start_at": "2026-10-18T11:00:00+00:00",
     "end_at": "2026-10-23T15:00:00+00:00", "winners_count": 3}
a = render.announce_text(c, 0, texts.ANNOUNCE_FOOTER_ACTIVE)
check("заголовок анонса отдельно", render.announce_heading(c) == "**🎁 Новогодний мерч!**", render.announce_heading(c))
want = ("Дарим трём коллегам худи!\n📅 Начало: 18.10.2026 14:00\n⏰ Окончание: 23.10.2026 18:00\n"
        "🏆 Победителей: 3\n👥 Участников: 0\nЧтобы участвовать, нажмите кнопку ниже.")
check("анонс: под заголовком — по шаблону", a == want, a)
r = render.results_text(c, [f"u{i}" for i in range(25)], 3234, 10)
check("итоги > 10: «Участников: 3 234, победителей: 25. Полный список — в приложенном файле.»",
      r == "**🏆 Итоги: Новогодний мерч!**\n🎉 Участников: 3 234, победителей: 25. Полный список — в приложенном "
           "файле.\nПоздравляем! 🎊", r)
r = render.results_text(c, ["i.petrov", "m.sokolov", "o.kuznetsova"], 3234, 10)
check("итоги ≤ 10: «Участников: 3 234, победители: @…»",
      r == "**🏆 Итоги: Новогодний мерч!**\n🎉 Участников: 3 234, победители: @i.petrov, @m.sokolov и "
           "@o.kuznetsova\nПоздравляем! 🎊", r)
check("в ЛС название в «ёлочках»: «Розыгрыш «Новогодний мерч!» отменён.»",
      texts.CANCEL_DONE.format(title="Новогодний мерч!") == "Розыгрыш «Новогодний мерч!» отменён.")
check("вступление: «Вот так будет выглядеть анонс:» и приписка про правку",
      "Вот так будет выглядеть анонс:\n" in texts.WIZARD_INTRO and "когда придёт время" not in texts.WIZARD_INTRO
      and texts.WIZARD_INTRO.endswith("Все шаги можно будет отредактировать на последнем этапе создания розыгрыша."))
check("карточка: «Канал: «{channel}» (ID: {channel_id})»", "\nКанал: «{channel}» (ID: {channel_id})\n" in texts.MY_CARD)
check("«Шаг 6 из 7. Сколько победителей выбрать?» — жирным", texts.STEP_WINNERS.startswith("**Шаг 6 из 7. Сколько победителей выбрать?**\n"))
check("название канала нигде не идёт ~ссылкой", not [k for k, v in consts.items() if "~{channel" in v])
steps = {k: v for k, v in consts.items() if k.startswith("STEP_")}
steps["START_IMMEDIATE_CHOSEN"] = texts.START_IMMEDIATE_CHOSEN
bad = [k for k, v in steps.items() if not re.match(r"\*\*Шаг \d из 7\. [^\n*]+\*\*\n\n\S", v)]
check(f"каждый шаг ({len(steps)}): «**Шаг N из 7. …**» жирным, затем пустая строка", not bad, str(bad))
check("нигде нет «Шаг N/7» и «Время указывается по Москве»",
      not [k for k, v in consts.items() if re.search(r"[Шш]аг \d/7|по Москве\.", v)])
check("«Время — московское» в вопросах дат", texts.STEP_START_DATE.endswith("Время — московское.")
      and texts.STEP_END.endswith("Время — московское."))

print(f"\nИтого: {passed} ✓, {failed} ✗")
sys.exit(1 if failed else 0)
