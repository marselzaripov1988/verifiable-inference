#!/bin/sh
# Отдавать круги ещё и узлу валидатора, кроме общей сети. Запускает владелец
# сейфа, когда vi-lane уже торгует, а канал vi-lane-tunnel поднят:
#   sh /root/vi-lane/src/protocol/agent/deploy/vi-lane-node-on.sh
# Вернуть как было: cp /root/vi-lane/lane.before-node.json /root/vi-lane/lane.json
#   и systemctl restart vi-lane
set -eu
dir=${LANE_DIR:-/root/vi-lane}
token=${LANE_TOKEN_FILE:-/etc/vi-lane/lane.token}
src=$dir/src/protocol/agent
umask 077
python3 - "$dir/lane.json" "$token" > "$dir/lane.node.json" <<'PY'
import json, sys
cfg = json.load(open(sys.argv[1], encoding="utf-8"))
if cfg.get("dry_run", True):
    sys.exit("Сделки выключены: сначала vi-lane-on.sh")
cfg.update(send_to=["lane", "mempool"], lane_token_file=sys.argv[2],
           lane_url="http://127.0.0.1:26680")
json.dump(cfg, sys.stdout, ensure_ascii=False, indent=2)
PY
python3 "$src/lane_arb.py" --config "$dir/lane.node.json" --check
printf 'Отдавать круги и узлу валидатора? Напишите да: '
read -r answer
[ "$answer" = "да" ] || { rm -f "$dir/lane.node.json"; echo "Не включено."; exit 1; }
[ -e "$dir/lane.before-node.json" ] || cp -p "$dir/lane.json" "$dir/lane.before-node.json"
mv "$dir/lane.node.json" "$dir/lane.json"
systemctl restart vi-lane
sleep 5
systemctl is-active vi-lane
