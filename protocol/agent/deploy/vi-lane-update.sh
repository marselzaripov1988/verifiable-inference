#!/bin/sh
# Обновить работающего бота vi-lane. Запускает владелец сейфа:
#   sh vi-lane-update.sh КОММИТ [ключ=значение …]
# ключ=значение (JSON) меняет настройку в lane.json, например mempool_delay=0.5
# Не поднялся — возвращает прежний код и настройки сам. Вернуть позже:
#   sh /root/vi-lane/vi-lane-back.sh
set -eu
commit=$1; shift
dir=${LANE_DIR:-/root/vi-lane}
src=$dir/src
wait=${LANE_WAIT:-5}
umask 077
g() { git -C "$src" "$@"; }

[ -z "$(g status --porcelain --untracked-files=no)" ] || { echo "В $src чужие правки, ничего не меняю"; exit 1; }
old=$(g rev-parse HEAD)
if [ "$old" = "$commit" ] && [ $# = 0 ]; then echo "Уже стоит $commit"; exit 0; fi
g fetch -q https://github.com/marselzaripov1988/verifiable-inference "${LANE_BRANCH:-lane-sender}"
g cat-file -e "$commit^{commit}"

# Проверки в стороне от работающего бота.
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
trap 'exit 1' INT TERM
g archive "$commit" protocol | tar -x -C "$tmp"
new=$tmp/protocol/agent
for t in test_lane_arb test_mempool_arb; do
  python3 "$new/$t.py" > "$tmp/log" 2>&1 || { tail -20 "$tmp/log"; echo "Тесты не прошли, ничего не менял"; exit 1; }
done
python3 - "$dir/lane.json" "$@" > "$tmp/lane.json" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
for x in sys.argv[2:]:
    k, v = x.split("=", 1)
    cfg[k] = json.loads(v)
json.dump(cfg, sys.stdout, ensure_ascii=False, indent=2)
PY
python3 "$new/lane_arb.py" --config "$tmp/lane.json" --check

# Не перезапускать, пока круг ждёт исхода.
pending() { python3 -c 'import json,os,sys
p=sys.argv[1]
print(len(json.load(open(p))["open"]) if os.path.exists(p) else 0)' "$dir/lane-state.json"; }
n=0
while [ "$(pending)" != 0 ]; do
  n=$((n + 1))
  [ $n -le 60 ] || { echo "Круг всё ещё ждёт исхода, запустите позже. Ничего не менял."; exit 1; }
  sleep "$wait"
done

cp -p "$dir/lane.json" "$dir/lane.before-update.json"
cat > "$dir/vi-lane-back.sh" <<BACK
#!/bin/sh
# Вернуть vi-lane на ${old} с прежними настройками.
set -eu
git -C "$src" checkout -q $old
cp -p "$dir/lane.before-update.json" "$dir/lane.json"
systemctl restart vi-lane
sleep $wait
systemctl is-active vi-lane
echo "ВОЗВРАЩЕНО: vi-lane работает на $(echo "$old" | cut -c1-7)"
BACK

g checkout -q "$commit"
cat "$tmp/lane.json" > "$dir/lane.json"
since=$(date '+%Y-%m-%d %H:%M:%S')
ok=1
systemctl restart vi-lane || ok=0
sleep "$wait"; sleep "$wait"
systemctl is-active --quiet vi-lane || ok=0
journalctl -u vi-lane --since "$since" --no-pager | grep -q "СДЕЛКИ ВКЛЮЧЕНЫ" || ok=0
journalctl -u vi-lane --since "$since" --no-pager | grep -q Traceback && ok=0
if [ $ok = 0 ]; then
  echo "Бот не поднялся, возвращаю прежнюю версию"
  journalctl -u vi-lane --since "$since" --no-pager | tail -15
  sh "$dir/vi-lane-back.sh"
  exit 1
fi
echo "ГОТОВО: vi-lane работает на $(echo "$commit" | cut -c1-7)"
