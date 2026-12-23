#!/bin/bash
# Локальная цепочка из одного узла для замера газа. Только для стенда.
set -e
cp /lab/libwasmvm.x86_64.so /lib/
cp /lab/axmd /usr/local/bin/axmd; chmod +x /usr/local/bin/axmd
H=/chain
if [ ! -f $H/config/genesis.json ]; then
  axmd init lab --chain-id gaslab --home $H 
  axmd keys add val --keyring-backend test --home $H 
  axmd genesis add-genesis-account $(axmd keys show val -a --keyring-backend test --home $H) 1000000000000000000uaxm --home $H
  VAL=$(axmd keys show val -a --keyring-backend test --home $H)
  python3 - <<P
import json
p="$H/config/genesis.json"; g=json.load(open(p))
s=json.dumps(g).replace('"stake"','"uaxm"'); g=json.loads(s)
w=g["app_state"].get("wasm",{}).get("params")
if w is not None:
    w["code_upload_access"]={"permission":"Everybody","addresses":[]}
    w["instantiate_default_permission"]="Everybody"
g["app_state"]["vote"]["government"]=["$VAL"]
g["app_state"]["referral"]["top_level_accounts"]=[{"address":"$VAL","status":"STATUS_LEADER"}]
json.dump(g,open(p,"w"))
P
  axmd genesis gentx val 100000000000000uaxm --chain-id gaslab --keyring-backend test --home $H 
  axmd genesis collect-gentxs --home $H 
  sed -i 's/timeout_commit = ".*"/timeout_commit = "1s"/' $H/config/config.toml
  sed -i 's/^minimum-gas-prices = .*/minimum-gas-prices = "0uaxm"/' $H/config/app.toml
fi
exec axmd start --home $H > /lab/node.log 2>&1
