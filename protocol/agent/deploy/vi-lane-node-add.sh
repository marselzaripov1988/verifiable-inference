#!/bin/sh
# Подключить к vi-lane ещё один узел валидатора. Запускает владелец сейфа:
#   sh vi-lane-node-add.sh ИМЯ АДРЕС ПОРТ_SSH ПОРТ_ДОПОЛНЕНИЯ ОТПЕЧАТОК [ПОРОГ]
# ОТПЕЧАТОК — SHA256:…, его присылает админ сервера. ПОРОГ — наименьшая
# прибыль для узлов валидаторов в uaxm (lane_min_profit), можно не задавать.
# Токен сценарий спросит сам. До ответа «да» работающий бот не меняется.
set -eu
[ $# -ge 5 ] || { sed -n '3,6s/^# *//p' "$0"; exit 2; }
name=$1 host=$2 port=$3 remote=$4 want=$5 floor=${6:-}
dir=${LANE_DIR:-/root/vi-lane}
etc=${LANE_ETC:-/etc/vi-lane}
units=${LANE_UNITS:-/etc/systemd/system}
src=$dir/src/protocol/agent
case $name in ''|*[!a-z0-9-]*) echo "Имя: строчная латиница, цифры, дефис"; exit 2;; esac
case $host in ''|*[!A-Za-z0-9.-]*) echo "Неверный адрес"; exit 2;; esac
for n in "$port" "$remote" "${floor:-0}"; do
  case $n in ''|*[!0-9]*) echo "Порты и порог: только цифры"; exit 2;; esac
done
umask 077
env=$etc/$name.env token=$etc/$name.token unit=vi-lane-tunnel@$name
if [ -e "$env" ] || [ -e "$token" ]; then
  echo "Узел $name уже есть, ничего не меняю"; exit 1
fi

tmp=$(mktemp -d)
undo() {
  stty echo 2>/dev/null || true
  systemctl disable --now "$unit" 2>/dev/null || true
  rm -f "$env" "$token" "$dir/lane.add.json"
  rm -rf "$tmp"
  echo "Не подключено, бот работает как раньше."
}
trap undo EXIT
trap 'exit 1' INT TERM

ssh-keyscan -t ed25519 -p "$port" "$host" > "$tmp/key" 2>/dev/null || true
got=$(ssh-keygen -lf "$tmp/key" | cut -d' ' -f2)
if [ "$got" != "$want" ]; then
  echo "Отпечаток сервера не совпал: ${got:-нет ответа}"; exit 1
fi
touch "$etc/known_hosts"
grep -qxFf "$tmp/key" "$etc/known_hosts" || cat "$tmp/key" >> "$etc/known_hosts"

local=26681
while ss -ltnH | grep -q ":$local " || grep -qs "^LANE_LOCAL=$local\$" "$etc"/*.env; do
  local=$((local + 1))
done
printf 'LANE_HOST=%s\nLANE_PORT=%s\nLANE_LOCAL=%s\nLANE_REMOTE=%s\n' \
  "$host" "$port" "$local" "$remote" > "$env"
cp "$src/deploy/vi-lane-tunnel@.service" "$units/"
systemctl daemon-reload
systemctl enable --now "$unit"

printf 'Вставьте токен узла %s и нажмите Enter (на экране он не появится): ' "$name"
stty -echo 2>/dev/null || true
read -r secret
stty echo 2>/dev/null || true
echo
case $secret in ''|*[!0-9a-f]*) echo "Это не похоже на токен"; exit 1;; esac
printf '%s\n' "$secret" > "$token"
secret=

python3 - "$dir/lane.json" "$name" "$local" "$token" "$floor" > "$dir/lane.add.json" <<'PY'
import json, sys
path, name, port, token, floor = sys.argv[1:]
cfg = json.load(open(path, encoding="utf-8"))
if cfg.get("dry_run", True) or "lane" not in cfg.get("send_to", []):
    sys.exit("Сначала vi-lane-on.sh и vi-lane-node-on.sh")
lanes = cfg.get("lanes") or [{"name": "macintosh", "url": cfg["lane_url"],
                              "token_file": cfg["lane_token_file"]}]
lanes.append({"name": name, "url": f"http://127.0.0.1:{port}", "token_file": token})
cfg.update(lanes=lanes, lane_token_file="")
if floor:
    cfg["lane_min_profit"] = floor
json.dump(cfg, sys.stdout, ensure_ascii=False, indent=2)
PY
sleep "${LANE_WAIT:-3}"
python3 "$src/lane_arb.py" --config "$dir/lane.add.json" --check
printf 'Подключить узел %s к боту? Напишите да: ' "$name"
read -r answer
[ "$answer" = "да" ] || exit 1
cp -p "$dir/lane.json" "$dir/lane.before-$name.json"
mv "$dir/lane.add.json" "$dir/lane.json"
trap - EXIT
rm -rf "$tmp"
systemctl restart vi-lane
sleep "${LANE_WAIT:-5}"
systemctl is-active vi-lane
