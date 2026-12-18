#!/usr/bin/env bash
# Наши контракты на настоящем узле axmd 2.3.0 (axiome-2: wasmd 0.60,
# libwasmvm 2.3.7). Однонодовая сеть, генезис — сценарием самой Axiome
# (scripts/init-testchain.sh из axm-node), отличается от их стенда только
# двоичным файлом.
#
# Что проверяется, и почему это нельзя проверить тестами контракта:
#   * код ЗАГРУЖАЕТСЯ в узел 2.3.0 (статическая проверка wasmvm 2.3.7);
#   * реестр GPU кода 355 инстанцируется, принимает задание с монетами и
#     возвращает их при отмене;
#   * аккаунт агента вызывает реестр со своего баланса (вложенный вызов с
#     монетами), передача NFT отзывает рабочий ключ;
#   * политика торговли хранится и читается на цепочке;
#   * реестр имён: регистрация, передача, отказ прежнему владельцу.
#
# У каждого шага положительный признак. Отсутствие ошибки признаком не
# считается.
#
# Нужны: axmd 2.3.0 и libwasmvm 2.3.7 в системе, jq, клон axm-node в
# $AXM_NODE, wasm-файлы в $WASM_DIR (inference_registry.wasm,
# agent_account.wasm, agent_factory.wasm, name_service.wasm, domain_zone.wasm).
set -euo pipefail

AXM_NODE=${AXM_NODE:?путь к клону axm-node}
WASM_DIR=${WASM_DIR:?каталог с wasm}
CH=demo
TX="--chain-id $CH --keyring-backend test -y -o json --gas auto --gas-adjustment 1.5 --broadcast-mode sync"
Q="-o json"

fail() { echo "ПРОВАЛ: $*" >&2; exit 1; }
ok() { echo "ок: $*"; }
say() { echo; echo "===== $* ====="; }

# Сделка: отправить, дождаться блока, ТРЕБОВАТЬ code=0, вернуть результат.
send() {
  local out hash i
  out=$(axmd tx "$@" $TX 2>&1) || fail "сделка не отправлена: $(echo "$out" | tail -3)"
  out=$(echo "$out" | grep '^{' | tail -1)
  [ "$(echo "$out" | jq -r .code)" = "0" ] || fail "сделка отвергнута: $(echo "$out" | jq -r .raw_log)"
  hash=$(echo "$out" | jq -r .txhash)
  for i in $(seq 1 40); do
    if axmd q tx "$hash" $Q > /tmp/tx.json 2>/dev/null; then
      [ "$(jq -r .code /tmp/tx.json)" = "0" ] || fail "сделка $hash исполнена с ошибкой: $(jq -r .raw_log /tmp/tx.json)"
      cat /tmp/tx.json
      return 0
    fi
    sleep 1
  done
  fail "сделка $hash не попала в цепочку за 40 с"
}

# Сделка, которая ДОЛЖНА быть отвергнута: при оценке газа, при проверке
# или при исполнении. Печатает причину.
refused() {
  local what=$1; shift
  local out hash i
  out=$(axmd tx "$@" $TX 2>&1) || { ok "$what — отказ: $(echo "$out" | grep -o 'error.*\|failed.*' | head -1 | cut -c1-160)"; return 0; }
  out=$(echo "$out" | grep '^{' | tail -1)
  if [ "$(echo "$out" | jq -r .code)" != "0" ]; then
    ok "$what — отказ: $(echo "$out" | jq -r .raw_log | cut -c1-160)"; return 0
  fi
  hash=$(echo "$out" | jq -r .txhash)
  for i in $(seq 1 40); do
    if axmd q tx "$hash" $Q > /tmp/tx.json 2>/dev/null; then
      [ "$(jq -r .code /tmp/tx.json)" != "0" ] || fail "$what: сделку ПРИНЯЛИ, а должны были отвергнуть"
      ok "$what — отказ при исполнении: $(jq -r .raw_log /tmp/tx.json | cut -c1-160)"
      return 0
    fi
    sleep 1
  done
  fail "$what: сделка $hash не попала в цепочку"
}

attr() { jq -r --arg t "$1" --arg k "$2" '[.events[] | select(.type==$t) | .attributes[] | select(.key==$k) | .value] | first'; }
smart() { axmd q wasm contract-state smart "$1" "$2" $Q | jq -c .data; }
balance() { axmd q bank balance "$1" uaxm $Q | jq -r '.balance.amount'; }
addr() { axmd keys show "$1" -a --keyring-backend test; }

say "0. узел"
V=$(axmd version 2>&1)
[ "$V" = "v2.3.0" ] || [ "$V" = "2.3.0" ] || fail "axmd не 2.3.0: $V"
ok "axmd $V, libwasmvm $(axmd q wasm libwasmvm-version 2>&1)"

say "1. сеть"
bash "$AXM_NODE/scripts/init-testchain.sh" > /tmp/init.log 2>&1 || { tail -30 /tmp/init.log; fail "генезис не собрался"; }
axmd genesis validate-genesis > /tmp/validate.log 2>&1 || { tail -20 /tmp/validate.log; fail "генезис не прошёл проверку"; }
sed -i 's/^timeout_commit = .*/timeout_commit = "1s"/' ~/.axmd/config/config.toml
axmd start --minimum-gas-prices 0uaxm > /tmp/node.log 2>&1 &
NODE=$!
trap 'kill $NODE 2>/dev/null || true' EXIT
H=0
for i in $(seq 1 120); do
  H=$(axmd status 2>/dev/null | jq -r '[.. | objects | .latest_block_height? // empty] | first' || echo 0)
  [ -n "$H" ] && [ "$H" != "null" ] && [ "$H" -ge 2 ] && break
  kill -0 $NODE 2>/dev/null || { tail -40 /tmp/node.log; fail "узел умер"; }
  sleep 1
done
[ "$H" -ge 2 ] || { tail -40 /tmp/node.log; fail "блоки не идут"; }
NET=$(axmd status | jq -r '[.. | objects | .network? // empty] | first')
# Идентификатор сети задаёт сценарий генезиса Axiome (был demo, стал
# devdev), поэтому берём его у узла.
CH=$NET
TX="--chain-id $CH --keyring-backend test -y -o json --gas auto --gas-adjustment 1.5 --broadcast-mode sync"
ok "узел работает, сеть $NET, высота $H"

ALICE=$(addr alice); ANN=$(addr ann); JOE=$(addr joe); BOB=$(addr bob)
send bank send alice "$JOE" 10000000uaxm --from alice >/dev/null
send bank send alice "$BOB" 10000000uaxm --from alice >/dev/null
ok "joe и bob получили по 10 AXM на комиссии"

say "2. загрузка кода"
store() {
  local r id
  r=$(send wasm store "$WASM_DIR/$1" --from alice)
  id=$(echo "$r" | attr store_code code_id)
  [ -n "$id" ] && [ "$id" != "null" ] || fail "$1: нет code_id"
  echo "$id"
}
REG_CODE=$(store inference_registry.wasm); ok "реестр GPU (код 355 основной сети): code_id $REG_CODE"
ACC_CODE=$(store agent_account.wasm);     ok "аккаунт агента: code_id $ACC_CODE"
NAME_CODE=$(store name_service.wasm);     ok "реестр имён: code_id $NAME_CODE"
FAC_CODE=$(store agent_factory.wasm);     ok "фабрика аккаунтов: code_id $FAC_CODE"
ZONE_CODE=$(store domain_zone.wasm);      ok "доменная зона: code_id $ZONE_CODE"

say "3. реестр GPU"
INIT=$(jq -c --arg a "$ALICE" '.admin=$a | .forfeit={"to_address":$a}' "$WASM_DIR/instantiate-test.json")
REG=$(send wasm instantiate "$REG_CODE" "$INIT" --label registry --admin "$ALICE" --from alice | attr instantiate _contract_address)
[ -n "$REG" ] && [ "$REG" != "null" ] || fail "реестр не создан"
FEE=$(smart "$REG" '{"config":{}}' | jq -r .verifier_fee_bps)
[ "$FEE" = "485" ] || fail "config реестра не читается: $FEE"
ok "реестр $REG, verifier_fee_bps $FEE"

say "4. аккаунт агента"
ACC=$(send wasm instantiate "$ACC_CODE" "{\"registry\":\"$REG\",\"daily_limit\":\"100000000\"}" --label agent --no-admin --from alice | attr instantiate _contract_address)
[ -n "$ACC" ] && [ "$ACC" != "null" ] || fail "аккаунт не создан"
send bank send alice "$ACC" 50000000uaxm --from alice >/dev/null
[ "$(balance "$ACC")" = "50000000" ] || fail "аккаунт не пополнился"
OWNER=$(smart "$ACC" '{"owner_of":{"token_id":"1"}}' | jq -r .owner)
[ "$OWNER" = "$ALICE" ] || fail "владелец NFT не alice: $OWNER"
ok "аккаунт $ACC, 50 AXM, владелец NFT alice"

EXP=$(( $(date +%s) + 3600 ))
send wasm execute "$ACC" "{\"set_runtime\":{\"address\":\"$ANN\",\"expires_at\":$EXP}}" --from alice >/dev/null
ok "рабочий ключ ann на час"

HASH=$(printf 'привет axiome-2' | sha256sum | cut -d' ' -f1)
JOB=$(send wasm execute "$ACC" "{\"submit_job\":{\"prompt_hash\":\"$HASH\",\"prompt_uri\":\"https://example.org/p\",\"price\":\"1000000\"}}" --from ann | attr wasm job_id)
[ -n "$JOB" ] && [ "$JOB" != "null" ] || fail "задание не создано"
J=$(smart "$REG" "{\"job\":{\"job_id\":$JOB}}")
[ "$(echo "$J" | jq -r .client)" = "$ACC" ] || fail "заказчик задания не аккаунт: $J"
[ "$(echo "$J" | jq -r .state)" = "open" ] || fail "задание не open: $J"
B=$(balance "$ACC")
[ "$B" = "48951500" ] || fail "списано не price+4,85%: остаток $B"
ok "рабочий ключ поставил задание $JOB от имени аккаунта, списано 1 048 500 uaxm"

send wasm execute "$ACC" "{\"cancel_job\":{\"job_id\":$JOB}}" --from alice >/dev/null
[ "$(balance "$ACC")" = "50000000" ] || fail "отмена не вернула деньги: $(balance "$ACC")"
ok "владелец отменил задание, 1 048 500 uaxm вернулись в аккаунт"

refused "чужой адрес ставит задание" wasm execute "$ACC" "{\"submit_job\":{\"prompt_hash\":\"$HASH\",\"prompt_uri\":\"https://example.org/p\",\"price\":\"1000000\"}}" --from bob

say "4б. фабрика аккаунтов (создание через execute, как из Axiome Connect)"
FAC=$(send wasm instantiate "$FAC_CODE" "{\"account_code_id\":$ACC_CODE,\"registry\":\"$REG\"}" --label agent-factory --admin "$ALICE" --from alice | attr instantiate _contract_address)
[ -n "$FAC" ] && [ "$FAC" != "null" ] || fail "фабрика не создана"
BACC=$(send wasm execute "$FAC" '{"create_account":{"daily_limit":"5000000"}}' --amount 2000000uaxm --from bob | attr instantiate _contract_address)
[ -n "$BACC" ] && [ "$BACC" != "null" ] || fail "фабрика не создала аккаунт"
[ "$(smart "$BACC" '{"owner_of":{"token_id":"1"}}' | jq -r .owner)" = "$BOB" ] || fail "владелец аккаунта из фабрики не bob"
[ "$(balance "$BACC")" = "2000000" ] || fail "монеты не дошли до аккаунта: $(balance "$BACC")"
ADM=$(axmd q wasm contract "$BACC" $Q | jq -r '.contract_info.admin // ""')
[ -z "$ADM" ] || fail "у аккаунта есть администратор: $ADM"
[ "$(smart "$FAC" "{\"creator_of\":{\"account\":\"$BACC\"}}" | jq -r .)" = "$BOB" ] || fail "фабрика не помнит аккаунт"
[ "$(smart "$FAC" "{\"accounts_of\":{\"creator\":\"$BOB\"}}" | jq -r '.accounts[0]')" = "$BACC" ] || fail "нет в списке bob"
ok "bob одним execute получил аккаунт $BACC с 2 AXM, без администратора"
send wasm execute "$BACC" '{"withdraw":{"amount":"500000"}}' --from bob >/dev/null
[ "$(balance "$BACC")" = "1500000" ] || fail "bob не вывел из своего аккаунта"
refused "alice выводит из аккаунта bob" wasm execute "$BACC" '{"withdraw":{"amount":"1"}}' --from alice
refused "не администратор меняет фабрику" wasm execute "$FAC" '{"update_config":{"registry":"'"$BOB"'"}}' --from bob
ok "фабрика: владелец распоряжается, чужие и смена настроек отклонены"

say "5. политика торговли"
CW20=$REG  # адрес любого контракта: здесь проверяется только хранение
send wasm execute "$ACC" "{\"trade\":{\"set_pair\":{\"pool\":\"$REG\",\"orders\":\"$ACC\",\"token1\":{\"native\":\"uaxm\"},\"token2\":{\"cw20\":\"$CW20\"}}}}" --from alice >/dev/null
send wasm execute "$ACC" '{"trade":{"set_limit":{"asset":{"native":"uaxm"},"per_trade":"1000000","daily":"5000000"}}}' --from alice >/dev/null
P=$(smart "$ACC" '{"trade_policy":{}}')
[ "$(echo "$P" | jq -r '.pairs | length')" = "1" ] || fail "пара не сохранилась: $P"
[ "$(echo "$P" | jq -r '.limits[0][1].daily')" = "5000000" ] || fail "предел не сохранился: $P"
ok "пара и предел сохранены и читаются"
refused "рабочий ключ меняет предел" wasm execute "$ACC" '{"trade":{"set_limit":{"asset":{"native":"uaxm"},"per_trade":"999999999","daily":"999999999"}}}' --from ann
refused "своп без min_output" wasm execute "$ACC" "{\"trade\":{\"swap\":{\"pool\":\"$REG\",\"input\":\"token1\",\"amount\":\"1000\",\"min_output\":\"0\"}}}" --from ann
refused "своп сверх предела на сделку" wasm execute "$ACC" "{\"trade\":{\"swap\":{\"pool\":\"$REG\",\"input\":\"token1\",\"amount\":\"1000001\",\"min_output\":\"1\"}}}" --from ann
B=$(balance "$ACC")
refused "своп в контракт, который не пул (вложенный вызов падает — вся сделка откатывается)" wasm execute "$ACC" "{\"trade\":{\"swap\":{\"pool\":\"$REG\",\"input\":\"token1\",\"amount\":\"1000\",\"min_output\":\"1\"}}}" --from ann
[ "$(balance "$ACC")" = "$B" ] || fail "после отказа баланс изменился"
ok "баланс после отката тот же: $B"

say "6. передача NFT"
send wasm execute "$ACC" "{\"transfer_nft\":{\"recipient\":\"$JOE\",\"token_id\":\"1\"}}" --from alice >/dev/null
[ "$(smart "$ACC" '{"owner_of":{"token_id":"1"}}' | jq -r .owner)" = "$JOE" ] || fail "владелец не сменился"
ok "владелец NFT теперь joe"
refused "прежний рабочий ключ после передачи" wasm execute "$ACC" "{\"submit_job\":{\"prompt_hash\":\"$HASH\",\"prompt_uri\":\"https://example.org/p\",\"price\":\"1000000\"}}" --from ann
refused "прежний владелец выводит" wasm execute "$ACC" '{"withdraw":{"amount":"1"}}' --from alice
send wasm execute "$ACC" '{"withdraw":{"amount":"1000000"}}' --from joe >/dev/null
[ "$(balance "$ACC")" = "49000000" ] || fail "вывод нового владельца не прошёл"
ok "новый владелец вывел 1 AXM"

say "7. реестр имён"
NS=$(send wasm instantiate "$NAME_CODE" '{}' --label names --no-admin --from alice | attr instantiate _contract_address)
[ -n "$NS" ] && [ "$NS" != "null" ] || fail "реестр имён не создан"
send wasm execute "$NS" '{"register":{"name":"demo","endpoint":{"host":"example.org","path":"/vi-agent/v1"}}}' --from alice >/dev/null
R=$(smart "$NS" '{"resolve":{"name":"demo"}}')
[ "$(echo "$R" | jq -r .owner)" = "$ALICE" ] || fail "resolve: $R"
ok "demo → $(echo "$R" | jq -c .endpoint)"
refused "повторная регистрация" wasm execute "$NS" '{"register":{"name":"demo","endpoint":{"host":"evil.org","path":"/"}}}' --from bob
send wasm execute "$NS" "{\"transfer\":{\"name\":\"demo\",\"recipient\":\"$BOB\"}}" --from alice >/dev/null
refused "прежний владелец меняет адрес" wasm execute "$NS" '{"update":{"name":"demo","endpoint":{"host":"evil.org","path":"/"}}}' --from alice
send wasm execute "$NS" '{"update":{"name":"demo","endpoint":{"host":"example.com","path":"/new"}}}' --from bob >/dev/null
[ "$(smart "$NS" '{"resolve":{"name":"demo"}}' | jq -r .endpoint.host)" = "example.com" ] || fail "новый владелец не обновил"
ok "передача имени: новый владелец обновил адрес, прежний получил отказ"

say "8. доменная зона .axm"
ZINIT=$(jq -cn --arg a "$ALICE" --arg t "$JOE" '{admin:$a, zone:"axm", denom:"uaxm", treasury:$t,
  prices:{short:"100000000", four:"10000000", base:"1000000"}, grace_seconds:2592000, max_years:10}')
ZONE=$(send wasm instantiate "$ZONE_CODE" "$ZINIT" --label domain-zone --no-admin --from alice | attr instantiate _contract_address)
[ -n "$ZONE" ] && [ "$ZONE" != "null" ] || fail "зона не создана"
[ "$(smart "$ZONE" '{"price":{"name":"agent","years":2}}' | jq -r .amount)" = "2000000" ] || fail "цена"
T0=$(balance "$JOE")
refused "регистрация без оплаты" wasm execute "$ZONE" '{"register":{"name":"agent","years":1}}' --from alice
send wasm execute "$ZONE" '{"register":{"name":"agent","years":1,"records":{"endpoint":{"host":"example.org","path":"/vi-agent/v1"}}}}' --amount 1000000uaxm --from alice >/dev/null
[ "$(balance "$JOE")" = "$((T0 + 1000000))" ] || fail "оплата не дошла до казны"
R=$(smart "$ZONE" '{"resolve":{"name":"agent.axm"}}')
[ "$(echo "$R" | jq -r .address)" = "$ALICE" ] || fail "resolve: $R"
ok "agent.axm → $(echo "$R" | jq -c .endpoint), оплата 1 AXM в казне"
refused "повторная регистрация" wasm execute "$ZONE" '{"register":{"name":"agent","years":1}}' --amount 1000000uaxm --from bob
send wasm execute "$ZONE" "{\"set_subdomain\":{\"parent\":\"agent\",\"label\":\"bot1\",\"owner\":\"$ANN\"}}" --from alice >/dev/null
[ "$(smart "$ZONE" '{"resolve":{"name":"bot1.agent.axm"}}' | jq -r .owner)" = "$ANN" ] || fail "поддомен"
send wasm execute "$ZONE" '{"set_primary":{"name":"agent"}}' --from alice >/dev/null
[ "$(smart "$ZONE" "{\"primary\":{\"address\":\"$ALICE\"}}" | jq -r .)" = "agent.axm" ] || fail "обратный поиск"
ok "поддомен bot1.agent.axm и обратный поиск alice → agent.axm"
send wasm execute "$ZONE" "{\"approve\":{\"spender\":\"$BOB\",\"token_id\":\"agent\"}}" --from alice >/dev/null
send wasm execute "$ZONE" "{\"transfer_nft\":{\"recipient\":\"$BOB\",\"token_id\":\"agent\"}}" --from bob >/dev/null
[ "$(smart "$ZONE" '{"owner_of":{"token_id":"agent"}}' | jq -r .owner)" = "$BOB" ] || fail "CW721 передача"
[ "$(smart "$ZONE" '{"resolve":{"name":"bot1.agent"}}')" = "null" ] || fail "поддомены продавца остались"
[ "$(smart "$ZONE" "{\"primary\":{\"address\":\"$ALICE\"}}")" = "null" ] || fail "обратный поиск продавца остался"
refused "продавец меняет записи" wasm execute "$ZONE" '{"set_records":{"name":"agent","records":{"endpoint":{"host":"evil.org","path":"/"}}}}' --from alice
ok "продажа через approve + transfer_nft: записи продавца сброшены, поддомены сняты"

say "ИТОГ"
echo "все проверки на axmd $V прошли"
