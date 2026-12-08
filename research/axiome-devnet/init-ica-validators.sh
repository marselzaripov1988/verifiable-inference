#!/bin/sh
# Run inside a fresh Docker volume with the official v2.2.1 binary and test fixtures.
set -eu

chain=${1:-axm-ica-multi}
case "$chain" in
    *[!A-Za-z0-9_-]*) echo "invalid test chain identifier" >&2; exit 1 ;;
esac
count=${2:-3}
case "$count" in
    3|4) ;;
    *) echo "expected 3 or 4 validators" >&2; exit 1 ;;
esac
others=$(seq 2 "$count")
first="/data/$chain"
test ! -e "$first"
for i in $others; do
    test ! -e "/data/v$i"
done
sh /fixture/init-single.sh "$chain"
genesis="$first/config/genesis.json"
referrer=$(axmd keys show alice -a --home "$first" --keyring-backend test)

for i in $others; do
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

for i in $others; do
    home="/data/v$i"
    cp "$first/config/genesis.json" "$home/config/genesis.json"
    axmd genesis gentx validator 23529411764uaxm --home "$home" --chain-id "$chain" \
        --keyring-backend test --output-document "$first/config/gentx/validator-$i.json"
done
axmd genesis collect-gentxs --home "$first" >/dev/null 2>&1
axmd genesis validate-genesis --home "$first"

for i in $others; do
    cp "$first/config/genesis.json" "/data/v$i/config/genesis.json"
done

{
    for i in $(seq 1 "$count"); do
        home="/data/v$i"
        if [ "$i" = 1 ]; then home="$first"; fi
        node=$(axmd comet show-node-id --home "$home")
        printf '%s@v%s:26656\n' "$node" "$i"
        sed -i 's/^addr_book_strict = true/addr_book_strict = false/' "$home/config/config.toml"
        sed -i 's/^timeout_commit = "5s"/timeout_commit = "1s"/' "$home/config/config.toml"
    done
} > /data/ica-peers
