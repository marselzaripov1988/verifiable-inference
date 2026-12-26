#!/bin/sh
# Включить настоящие сделки vi-lane. Запускает владелец сейфа на своём сервере:
#   sh /root/vi-lane/src/protocol/agent/deploy/vi-lane-on.sh
# Выключить: systemctl disable --now vi-lane
set -eu
dir=/root/vi-lane
src=$dir/src/protocol/agent
umask 077
sed 's/"dry_run": *true/"dry_run": false/' "$dir/lane.json" > "$dir/lane.live.json"
grep -q '"dry_run": *false' "$dir/lane.live.json"
python3 "$src/lane_arb.py" --config "$dir/lane.live.json" --check
printf 'Включить настоящие сделки? Напишите да: '
read -r answer
[ "$answer" = "да" ] || { rm -f "$dir/lane.live.json"; echo "Не включено."; exit 1; }
mv "$dir/lane.live.json" "$dir/lane.json"
cp "$src/deploy/vi-lane.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now vi-lane
sleep 5
systemctl is-active vi-lane
