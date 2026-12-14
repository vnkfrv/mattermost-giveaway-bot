#!/bin/bash
# Одноразовый стенд для живой проверки: Mattermost + PostgreSQL в Docker, бот — процессом
# из копии этой папки (его запускает tests/live_run.py).
#   tests/live_stand.sh up    — поднять сервер, создать команду, пользователей и бота
#   tests/live_stand.sh down  — удалить всё, что создал up
# Рабочие .env, база и картинки не используются.
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
DIR=${LIVE_DIR:-${TMPDIR:-/tmp}/giveaway_live}
MM=giveaway-live-mm PG=giveaway-live-pg NET=giveaway-live
IMAGE=${MM_IMAGE:-mattermost/mattermost-team-edition:11.10.1}
MM_PORT=8079 BOT_PORT=8089

down() {
  docker rm -f -v $MM $PG >/dev/null 2>&1 || true
  docker network rm $NET >/dev/null 2>&1 || true
  rm -rf "$DIR"
}

up() {
  down
  mkdir -p "$DIR/bot"
  PASSWORD="Aa1!$(openssl rand -hex 12)"
  docker network create $NET >/dev/null
  docker run -d --name $PG --network $NET -e POSTGRES_USER=mm -e POSTGRES_PASSWORD=mm -e POSTGRES_DB=mm \
    postgres:16-alpine >/dev/null
  docker run -d --platform linux/amd64 --name $MM --network $NET -p 127.0.0.1:$MM_PORT:8065 \
    -e MM_SQLSETTINGS_DRIVERNAME=postgres \
    -e "MM_SQLSETTINGS_DATASOURCE=postgres://mm:mm@$PG:5432/mm?sslmode=disable" \
    -e MM_SERVICESETTINGS_SITEURL=http://localhost:$MM_PORT -e MM_SERVICESETTINGS_ENABLELOCALMODE=true \
    -e MM_SERVICESETTINGS_ENABLEBOTACCOUNTCREATION=true -e MM_SERVICESETTINGS_ENABLEUSERACCESSTOKENS=true \
    -e MM_SERVICESETTINGS_ALLOWEDUNTRUSTEDINTERNALCONNECTIONS=host.docker.internal \
    -e MM_RATELIMITSETTINGS_ENABLE=false $IMAGE >/dev/null
  for _ in $(seq 90); do curl -sf http://localhost:$MM_PORT/api/v4/system/ping >/dev/null && break; sleep 2; done
  ctl() { docker exec $MM mmctl --local "$@"; }
  ctl team create --name test --display-name Test >/dev/null
  for u in alice bob carol eve; do
    ctl user create --email $u@test.io --username $u --password "$PASSWORD" >/dev/null
  done
  ctl team users add test alice bob carol eve >/dev/null
  ctl user create --email root@test.io --username root --password "$PASSWORD" --system-admin >/dev/null
  TOKEN=$(PASSWORD="$PASSWORD" API="http://localhost:$MM_PORT/api/v4" python3 - <<'PY'
import json, os, urllib.request as r
api, head = os.environ["API"], {"Content-Type": "application/json"}
def call(path, body):
    resp = r.urlopen(r.Request(api + path, json.dumps(body).encode(), head))
    return resp.headers, json.loads(resp.read())
h, _ = call("/users/login", {"login_id": "root", "password": os.environ["PASSWORD"]})
head["Authorization"] = "Bearer " + h["Token"]
bot = call("/bots", {"username": "giveawaybot", "display_name": "Розыгрыши"})[1]["user_id"]
print(call(f"/users/{bot}/tokens", {"description": "live"})[1]["token"])
PY
)
  tar -C "$ROOT" --exclude .git --exclude .venv --exclude .env --exclude data --exclude docs \
    --exclude '*.db' --exclude '*.db.lock' --exclude __pycache__ -cf - . | tar -C "$DIR/bot" -xf -
  umask 077
  cat > "$DIR/bot/.env" <<ENV
URL=localhost
MM_SCHEME=http
MM_PORT=$MM_PORT
MM_SITE_URL=http://localhost:$MM_PORT
BOT_TOKEN=$TOKEN
BOT_USERNAME=giveawaybot
DB_PATH=$DIR/bot/data/giveaway.db
IMAGES_DIR=$DIR/bot/data/images
BOT_PUBLIC_URL=http://host.docker.internal:$BOT_PORT
BUTTON_PORT=$BOT_PORT
BUTTON_SECRET=$(openssl rand -hex 24)
SCHEDULER_TICK_SEC=2
COUNTER_REFRESH_SEC=2
ENV
  printf '{"url": "http://localhost:%s", "password": "%s", "bot_port": %s}' \
    $MM_PORT "$PASSWORD" $BOT_PORT > "$DIR/live.json"
  echo "Стенд готов: $DIR. Дальше: LIVE_DIR=$DIR .venv/bin/python tests/live_run.py"
}
"${1:?up или down}"
