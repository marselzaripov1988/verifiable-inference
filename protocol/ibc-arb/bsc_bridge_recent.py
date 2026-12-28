#!/usr/bin/env python3
"""Короткая проверка моста BSC в BNB Chain по свежим блокам: код владельца
(EIP-7702 или мультиподпись), свежие переводы USDT на мост и с него, события
моста. Каждый публичный узел пробуется отдельно. Только чтение."""
import json
import sys
import urllib.request

BRIDGE = sys.argv[1]
USDT = "0x55d398326f99059fF775485246999027B3197955"
T = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
RPCS = ["https://bsc-rpc.publicnode.com", "https://bsc-dataseed.bnbchain.org", "https://bsc-dataseed1.defibit.io",
        "https://bsc.drpc.org", "https://bsc-mainnet.public.blastapi.io", "https://binance.llamarpc.com", "https://bsc.meowrpc.com"]


def rpc(url, m, p):
    req = urllib.request.Request(url, data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": m, "params": p}).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "bridge-check"})
    with urllib.request.urlopen(req, timeout=30) as r:
        d = json.load(r)
    if "error" in d:
        raise RuntimeError(str(d["error"])[:150])
    return d["result"]


w = lambda a: "0x" + "0" * 24 + a.lower()[2:]
u = RPCS[0]
owner = "0x" + rpc(u, "eth_call", [{"to": BRIDGE, "data": "0x8da5cb5b"}, "latest"])[-40:]
code = rpc(u, "eth_getCode", [owner, "latest"])
print(f"owner {owner} code {code}")
if code.startswith("0xef0100"):
    dlg = "0x" + code[8:48]
    print(f"EIP-7702: обычный кошелёк (один ключ), делегирован на {dlg}, код делегата {len(rpc(u, 'eth_getCode', [dlg, 'latest'])) // 2 - 1} байт")
print("nonce владельца", int(rpc(u, "eth_getTransactionCount", [owner, "latest"]), 16))
head = int(rpc(u, "eth_blockNumber", []), 16)
for url in RPCS:
    for span, back in ((5000, 200000), (1000, 60000), (100, 20000)):
        got, err, n = [], None, 0
        frm = head - back
        try:
            while frm < head:
                to = min(frm + span - 1, head)
                for tp in ([T, None, w(BRIDGE)], [T, w(BRIDGE)]):
                    got += rpc(url, "eth_getLogs", [{"fromBlock": hex(frm), "toBlock": hex(to), "address": USDT, "topics": tp}])
                got += [dict(x, own=1) for x in rpc(url, "eth_getLogs", [{"fromBlock": hex(frm), "toBlock": hex(to), "address": BRIDGE}])]
                frm = to + 1
                n += 1
        except Exception as e:  # noqa: BLE001
            err = str(e)[:150]
        print(f"{url} span {span} back {back}: {len(got)} логов, {n} кусков, ошибка {err}")
        if err is None:
            for x in got:
                b = int(x["blockNumber"], 16)
                if x.get("own"):
                    print(f"  событие моста блок {b} topic {x['topics'][0][:18]} topics {len(x['topics'])} data {x['data'][:200]} tx {x['transactionHash']}")
                else:
                    print(f"  USDT блок {b} {int(x['data'], 16) / 1e18:g} от 0x{x['topics'][1][-40:]} к 0x{x['topics'][2][-40:]} tx {x['transactionHash']}")
            sys.exit(0)
