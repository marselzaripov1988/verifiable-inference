#!/bin/sh
# Run inside a fresh Docker volume with the official v2.2.1 binary and test fixtures.
set -eu

chain=axm-ica-multi
first="/data/$chain"
test ! -e "$first"
test ! -e /data/v2
test ! -e /data/v3
sh /fixture/init-single.sh "$chain"
genesis="$first/config/genesis.json"
referrer=$(axmd keys show alice -a --home "$first" --keyring-backend test)

for i in 2 3; do
    home="/data/v$i"
    axmd init "v$i" --home "$home" --chain-id "$chain" --default-denom uaxm >/dev/null 2>&1
    axmd keys add validator --home "$home" --keyring-backend test >/dev/null 2>&1
    address=$(axmd keys show validator -a --home "$home" --keyring-backend test)
    axmd genesis add-genesis-account "$address" 100000000000uaxm --home "$first"
    jq --arg referrer "$referrer" --arg address "$address" '
      (.app_state.referral.other_accounts[] | select(.referrer == $referrer) | .referrals)
      += [{address: $address, status: "STATUS_NEW"}]
    ' "$genesis" > "$genesis.tmp"
    mv "$genesis.tmp" "$genesis"
done

for i in 2 3; do
    home="/data/v$i"
    cp "$first/config/genesis.json" "$home/config/genesis.json"
    axmd genesis gentx validator 23529411764uaxm --home "$home" --chain-id "$chain" \
        --keyring-backend test --output-document "$first/config/gentx/validator-$i.json"
done
axmd genesis collect-gentxs --home "$first" >/dev/null 2>&1
axmd genesis validate-genesis --home "$first"

for i in 2 3; do
    cp "$first/config/genesis.json" "/data/v$i/config/genesis.json"
done

node1=$(axmd comet show-node-id --home "$first")
node2=$(axmd comet show-node-id --home /data/v2)
node3=$(axmd comet show-node-id --home /data/v3)
printf '%s\n' "$node1@v1:26656" "$node2@v2:26656" "$node3@v3:26656" > /data/ica-peers
for home in "$first" /data/v2 /data/v3; do
    sed -i 's/^addr_book_strict = true/addr_book_strict = false/' "$home/config/config.toml"
    sed -i 's/^timeout_commit = "5s"/timeout_commit = "1s"/' "$home/config/config.toml"
done
