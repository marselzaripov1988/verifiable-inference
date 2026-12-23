#!/bin/bash
# Переключить арбитраж и трейдера на новый сейф (после перевода средств).
#   bash /root/vault-move/switch-bots.sh          — показать, что изменится
#   bash /root/vault-move/switch-bots.sh --apply  — переключить и перезапустить
set -eu
OLD=axm1umz4g0zaq4atx64ufp27c33fchn5dkja48sp4jymxusq3jmga0tspcy7tg
NEW=$(python3 -c "import json;print(json.load(open(\"/root/vault-move/state.json\"))[\"new_vault\"])")
FILES="/root/arb-live/arb.json /root/trader-live/trader-own.json /root/trader-live/trader-trickle.json"
NB=$(curl -s 127.0.0.1:1317/cosmos/bank/v1beta1/balances/$NEW/by_denom?denom=uaxm | python3 -c "import sys,json;print(int(json.load(sys.stdin)[\"balance\"][\"amount\"])//10**6)")
echo "новый сейф $NEW: $NB AXM"
[ "$NB" -gt 100 ] || { echo "ОТКАЗ: в новом сейфе меньше 100 AXM — сначала deposit"; exit 1; }
for f in $FILES; do echo "$f: $(grep -c $OLD $f) упоминаний старого сейфа"; done
[ "${1:-}" = "--apply" ] || { echo "ПРОВЕРКА: ничего не изменено"; exit 0; }
TS=$(date -u +%Y%m%d-%H%M)
for f in $FILES; do cp -p $f $f.bak-$TS-vault; sed -i "s/$OLD/$NEW/g" $f; done
cp -p /root/trader-live/trader-state.json /root/trader-live/trader-state.json.bak-$TS-vault
cat > /root/vault-move/revert-bots.sh <<R
#!/bin/bash
# Вернуть ботов на старый сейф (копии от $TS).
set -eu
for f in $FILES; do cp -p \$f.bak-$TS-vault \$f; done
systemctl restart vi-arb vi-trader
echo вернул на старый сейф
R
chmod +x /root/vault-move/revert-bots.sh
systemctl restart vi-arb vi-trader
sleep 10; systemctl is-active vi-arb vi-trader
echo "переключено; вернуть: bash /root/vault-move/revert-bots.sh"
