#!/bin/sh
# Поставить или обновить сервис агентов. Запуск от root из копии
# репозитория:  PUBLIC_URI=https://… SERVICE_WALLET=axm1… sh install.sh
# Новая установка всегда без сделок (LIVE=0). Прежние настройки, ключи и
# база не перезаписываются. Будильник и веб-сервер скрипт не трогает.
set -eu
SRC=$(cd "$(dirname "$0")/../../.." && pwd)
APP=/opt/vi-agent-host
ENV=/etc/vi-agent-host.env
GATE=/var/lib/vi-agent-gate

[ "$(id -u)" = 0 ] || { echo "нужен root"; exit 1; }
id vi-agents >/dev/null 2>&1 ||
    useradd --system --home-dir /nonexistent --shell /usr/sbin/nologin vi-agents
# Каталог root: сюда будильник пишет «узлы готовы» и своё состояние.
install -d -o root -g root -m 755 "$GATE"

if [ ! -e "$ENV" ]; then
    : "${PUBLIC_URI:?}" "${SERVICE_WALLET:?}"
    umask 077
    cat > "$ENV.tmp" <<EOF
REGISTRY=axm1fe5dsxm3vcnwjkvlgjk9mkvqnl6ggpay3y3r94hls7g3hz4s68tqcp547r
FACTORY=axm1z4n0utw0vg86v34gfadhfq5nt3gx789sc2jlhlwj0cjvd8vhp9wsr8ewyx
PUBLIC_URI=$PUBLIC_URI
SERVICE_WALLET=$SERVICE_WALLET
API_TOKEN=$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')
DIR=/var/lib/vi-agent-host
GATE_FILE=$GATE/nodes-ready
ALARM_STATE=$GATE/budilnik.json
MAX_AGENTS=3
LIVE=0
EOF
    mv "$ENV.tmp" "$ENV"
    umask 022
fi

rm -rf "$APP.new"
install -d -m 755 "$APP.new"
git -C "$SRC" archive HEAD protocol/agent-host protocol/agent \
    protocol/daemon protocol/telegram | tar -x -C "$APP.new"
git -C "$SRC" rev-parse HEAD > "$APP.new/COMMIT"
chown -R root:root "$APP.new"
chmod -R go-w,a+rX "$APP.new"
rm -rf "$APP.old"
[ ! -e "$APP" ] || mv "$APP" "$APP.old"
mv "$APP.new" "$APP"

install -m 644 "$APP/protocol/agent-host/deploy/vi-agent-host.service" \
    /etc/systemd/system/
systemctl daemon-reload
systemctl enable -q vi-agent-host
systemctl restart vi-agent-host
sleep 3
systemctl is-active vi-agent-host
python3 - <<'EOF'
import urllib.request
o = urllib.request.build_opener(urllib.request.ProxyHandler({}))
print(o.open("http://127.0.0.1:8070/healthz", timeout=10).read().decode())
EOF
