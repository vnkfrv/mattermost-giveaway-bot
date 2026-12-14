#!/usr/bin/env bash
# Прогон всех наборов, кроме e2e_process.py (он идёт только в Docker-образе, см. README).
# Запуск из любой папки: tests/run_all.sh
# Другой интерпретатор: PYTHON=python3 tests/run_all.sh
# Код выхода: 0 — всё прошло, 1 — есть ✗, таймаут или упавший набор.

set -u

TESTS_DIR="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(dirname "$TESTS_DIR")"

# Путь должен быть абсолютным: smoke_stage1 и smoke_review берут из него путь к проекту.
export PYTHONPATH="$ROOT"

if [ -z "${PYTHON:-}" ]; then
    if [ -x "$ROOT/.venv/bin/python" ]; then PYTHON="$ROOT/.venv/bin/python"; else PYTHON=python3; fi
fi

SUITES="smoke_stage1 smoke_stage2 smoke_stage3 smoke_stage4 smoke_stage5
        smoke_review smoke_release smoke_texts smoke_hardening smoke_stress smoke_review2"
TIME_LIMIT_SEC=200

# Логи наборов и их временные БД: при успехе удаляем, при падении оставляем для разбора.
WORK_DIR="$(mktemp -d)"
export TMPDIR="$WORK_DIR"

total_ok=0
total_failed=0
bad_suites=0

cd "$TESTS_DIR" || exit 1
for suite in $SUITES; do
    log="$WORK_DIR/$suite.log"
    perl -e "alarm $TIME_LIMIT_SEC; exec @ARGV" "$PYTHON" "$suite.py" >"$log" 2>&1
    code=$?

    # Строка «Итого: N ✓, M ✗» — последний итог набора; без неё набор упал раньше времени.
    summary="$(grep '^Итого: ' "$log" | tail -1)"
    if [ -n "$summary" ]; then
        ok="$(echo "$summary" | awk '{print $2}')"
        failed="$(echo "$summary" | awk '{print $4}')"
    else
        ok=0
        failed=0
    fi
    total_ok=$((total_ok + ok))
    total_failed=$((total_failed + failed))

    if [ "$code" -eq 0 ] && [ -n "$summary" ] && [ "$failed" -eq 0 ]; then
        printf '✓ %-16s %4s ✓, %s ✗\n' "$suite" "$ok" "$failed"
    else
        bad_suites=$((bad_suites + 1))
        if [ "$code" -eq 142 ]; then
            printf '✗ %-16s таймаут %s с\n' "$suite" "$TIME_LIMIT_SEC"
        else
            printf '✗ %-16s %4s ✓, %s ✗, код выхода %s\n' "$suite" "$ok" "$failed" "$code"
        fi
        grep -E '^[[:space:]]+✗' "$log"
        echo "  лог: $log"
    fi
done

echo
echo "Итого: $total_ok ✓, $total_failed ✗"
if [ "$bad_suites" -gt 0 ]; then
    echo "Наборов с ошибками: $bad_suites"
    exit 1
fi
rm -rf "$WORK_DIR"
