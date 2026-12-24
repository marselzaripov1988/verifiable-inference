#!/usr/bin/env python3
"""Один IBC-канал Axiome целиком: с кем он, кто его обслуживает, что по нему
ходит и где эти токены торгуются на споте. Только чтение, без транзакций.

    python3 channel_check.py channel-1 [-o report.md] [--json out.json]
    CHECK_LCD=https://axm-lcd.trickle.pro  — LCD Axiome
    REMOTE_LCD=авто по chain_id контрагента (Terra, Terra Classic, Osmosis…)

Что выясняется:
  * сеть по ту сторону (chain_id из клиента) и канал там, состояние;
  * сколько пакетов ушло и пришло (next_sequence, история транзакций),
    когда был последний пакет и какие адреса их доставляли — это и есть
    релееры канала, сколько их;
  * какие IBC-номиналы пришли через канал, сколько их в обращении в Axiome
    и сколько AXM заперто в escrow канала;
  * пулы спота (код 2) с этими номиналами: резервы, комиссия, цена;
  * то же с той стороны: релееры и пакеты канала-контрагента.
"""
import base64
import json
import os
import sys
import time
import urllib.parse
import urllib.request

LCD = os.environ.get("CHECK_LCD", "https://axm-lcd.trickle.pro").rstrip("/")
POOL_CODE = int(os.environ.get("POOL_CODE", "2"))
REMOTE = {
    "phoenix-1": "https://terra-rest.publicnode.com",
    "columbus-5": "https://terra-classic-lcd.publicnode.com",
    "osmosis-1": "https://osmosis-rest.publicnode.com",
    "cosmoshub-4": "https://cosmos-rest.publicnode.com",
}


def get(base, path, tries=2):
    last = None
    for _ in range(tries):
        try:
            req = urllib.request.Request(base + path, headers={"User-Agent": "channel-check"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1)
    raise RuntimeError(f"{base}{path}: {last}")


def tryget(base, path):
    try:
        return get(base, path)
    except Exception as e:  # noqa: BLE001
        return {"_error": str(e)[:300]}


def smart(base, contract, q):
    b = urllib.parse.quote(base64.b64encode(json.dumps(q).encode()).decode())
    return get(base, f"/cosmwasm/wasm/v1/contract/{contract}/smart/{b}")["data"]


def txs(base, query, limit=100):
    """Последние транзакции по событию (SDK 0.50+: query=, старые: events=)."""
    q = urllib.parse.quote(query)
    for path in (f"/cosmos/tx/v1beta1/txs?query={q}&order_by=ORDER_BY_DESC&pagination.limit={limit}",
                 f"/cosmos/tx/v1beta1/txs?query={q}&order_by=2&limit={limit}",
                 f"/cosmos/tx/v1beta1/txs?events={q}&order_by=ORDER_BY_DESC&pagination.limit={limit}"):
        d = tryget(base, path)
        if "_error" not in d:
            return d
    return d


def relayers(d, msg_type):
    """{signer: число} по MsgRecvPacket / MsgAcknowledgement в выборке."""
    out, times = {}, []
    for tx, resp in zip(d.get("txs") or [], d.get("tx_responses") or []):
        msgs = (tx.get("body") or {}).get("messages") or []
        hit = [m for m in msgs if m.get("@type", "").endswith(msg_type)]
        if not hit:
            continue
        s = hit[0].get("signer")
        out[s] = out.get(s, 0) + 1
        times.append(resp.get("timestamp"))
    return out, times


def probe_contract(base, a):
    """Ответы контракта-держателя на запросы, которыми обычно описывают пул."""
    out = {}
    for q in ({"info": {}}, {"pool": {}}, {"pair": {}}, {"config": {}}, {"fee": {}}):
        try:
            out[next(iter(q))] = smart(base, a, q)
        except Exception as e:  # noqa: BLE001
            out[next(iter(q))] = "нет: " + str(e)[:80]
    return out


def remote_holders(base, denom):
    """Держатели номинала в сети контрагента, с ответами контрактов-пулов."""
    own = tryget(base, "/cosmos/bank/v1beta1/denom_owners/" + urllib.parse.quote(denom, safe="") + "?pagination.limit=20")
    res = []
    for o in (own.get("denom_owners") or [])[:10]:
        a = o.get("address")
        ci = tryget(base, f"/cosmwasm/wasm/v1/contract/{a}").get("contract_info") or {}
        h = {"address": a, "amount": (o.get("balance") or {}).get("amount"),
             "code_id": ci.get("code_id"), "label": ci.get("label")}
        if ci.get("code_id"):
            h["queries"] = probe_contract(base, a)
        res.append(h)
    if "_error" in own:
        res.append({"error": own["_error"]})
    return res


def channel_side(base, port, ch):
    r = {}
    c = tryget(base, f"/ibc/core/channel/v1/channels/{ch}/ports/{port}")
    r["channel"] = c.get("channel", c)
    cs = tryget(base, f"/ibc/core/channel/v1/channels/{ch}/ports/{port}/client_state")
    st = (cs.get("identified_client_state") or {})
    r["client_id"] = st.get("client_id")
    r["counterparty_chain"] = (st.get("client_state") or {}).get("chain_id")
    if r["client_id"]:
        s = tryget(base, f"/ibc/core/client/v1/client_status/{r['client_id']}")
        r["client_status"] = s.get("status", s)
    s = tryget(base, f"/ibc/core/channel/v1/channels/{ch}/ports/{port}/next_sequence_send")
    r["next_send"] = s.get("next_sequence_send", s)
    s = tryget(base, f"/ibc/core/channel/v1/channels/{ch}/ports/{port}/packet_commitments?pagination.limit=1&pagination.count_total=true")
    r["unrelayed_commitments"] = (s.get("pagination") or {}).get("total", s)
    recv = txs(base, f"recv_packet.packet_dst_channel='{ch}'")
    r["recv_relayers"], r["recv_times"] = relayers(recv, "MsgRecvPacket")
    r["recv_total"] = (recv.get("pagination") or {}).get("total") or recv.get("total")
    ack = txs(base, f"acknowledge_packet.packet_src_channel='{ch}'")
    r["ack_relayers"], r["ack_times"] = relayers(ack, "MsgAcknowledgement")
    r["ack_total"] = (ack.get("pagination") or {}).get("total") or ack.get("total")
    send = txs(base, f"send_packet.packet_src_channel='{ch}'", limit=50)
    r["send_total"] = (send.get("pagination") or {}).get("total") or send.get("total")
    r["send_times"] = [x.get("timestamp") for x in send.get("tx_responses") or []][:5]
    if "_error" in recv:
        r["tx_search_error"] = recv["_error"]
    return r


def denoms_via(base, ch):
    """IBC-номиналы, пришедшие через канал ch (последний переход — transfer/ch)."""
    out = []
    for path, key in (("/ibc/apps/transfer/v1/denoms?pagination.limit=500", "denoms"),
                      ("/ibc/apps/transfer/v1/denom_traces?pagination.limit=500", "denom_traces")):
        d = tryget(base, path)
        if "_error" in d:
            continue
        for x in d.get(key, []):
            if "base" in x:
                trace = x.get("trace") or []
                path_s = "/".join(f"{h['port_id']}/{h['channel_id']}" for h in trace)
                first = trace[0]["channel_id"] if trace else None
                full = f"{path_s}/{x['base']}" if path_s else x["base"]
                base_denom = x["base"]
            else:
                path_s, base_denom = x.get("path", ""), x.get("base_denom")
                first = path_s.split("/")[1] if path_s else None
                full = f"{path_s}/{base_denom}"
            out.append({"path": path_s, "base": base_denom, "via": first, "full": full})
        break
    # хеш ibc/… считается от полного пути
    import hashlib
    for x in out:
        x["ibc"] = "ibc/" + hashlib.sha256(x["full"].encode()).hexdigest().upper()
    return out


def pools_with(base, denoms):
    res, key = [], None
    addrs = []
    while True:
        p = f"/cosmwasm/wasm/v1/code/{POOL_CODE}/contracts?pagination.limit=200"
        if key:
            p += "&pagination.key=" + urllib.parse.quote(key)
        d = get(base, p)
        addrs += d.get("contracts", [])
        key = (d.get("pagination") or {}).get("next_key")
        if not key:
            break
    names = {}
    for a in addrs:
        try:
            i = smart(base, a, {"info": {}})
        except Exception:  # noqa: BLE001
            continue
        t1 = i["token1_denom"].get("native") or i["token1_denom"].get("cw20")
        t2 = i["token2_denom"].get("native") or i["token2_denom"].get("cw20")
        if not (t1 in denoms or t2 in denoms):
            continue
        try:
            f = smart(base, a, {"fee": {}})
            fee = (float(f.get("lp_fee_percent", 0)) + float(f.get("protocol_fee_percent", 0))) / 100
        except Exception:  # noqa: BLE001
            fee = None
        for t in (t1, t2):
            if t.startswith("axm1") and t not in names:
                try:
                    names[t] = smart(base, t, {"token_info": {}}).get("symbol")
                except Exception:  # noqa: BLE001
                    names[t] = t[-6:]
        res.append({"pool": a, "t1": t1, "r1": i["token1_reserve"], "t2": t2,
                    "r2": i["token2_reserve"], "fee": fee})
    return res, len(addrs), names


def main(argv):
    ch = argv[0] if argv and not argv[0].startswith("-") else "channel-1"
    outp = argv[argv.index("-o") + 1] if "-o" in argv else None
    outj = argv[argv.index("--json") + 1] if "--json" in argv else None
    r = {"t": int(time.time()), "lcd": LCD, "channel": ch}
    r["axiome"] = channel_side(LCD, "transfer", ch)
    remote_chain = r["axiome"].get("counterparty_chain")
    remote_ch = ((r["axiome"].get("channel") or {}).get("counterparty") or {}).get("channel_id")
    r["remote_chain"], r["remote_channel"] = remote_chain, remote_ch
    esc = tryget(LCD, f"/ibc/apps/transfer/v1/channels/{ch}/escrow_address")
    if "escrow_address" in esc:
        r["escrow"] = esc["escrow_address"]
        r["escrow_balances"] = tryget(LCD, f"/cosmos/bank/v1beta1/balances/{esc['escrow_address']}").get("balances")
    ds = [d for d in denoms_via(LCD, ch) if d["via"] == ch]
    for d in ds:
        s = tryget(LCD, "/cosmos/bank/v1beta1/supply/by_denom?denom=" + urllib.parse.quote(d["ibc"]))
        d["supply"] = (s.get("amount") or {}).get("amount", s)
    for d in ds:
        own = tryget(LCD, "/cosmos/bank/v1beta1/denom_owners/" + urllib.parse.quote(d["ibc"], safe="") + "?pagination.limit=50")
        owners = []
        for o in own.get("denom_owners") or []:
            a, amt = o.get("address"), (o.get("balance") or {}).get("amount")
            ci = tryget(LCD, f"/cosmwasm/wasm/v1/contract/{a}").get("contract_info") or {}
            o = {"address": a, "amount": amt, "code_id": ci.get("code_id"), "label": ci.get("label")}
            if ci.get("code_id"):
                o["queries"] = probe_contract(LCD, a)
            owners.append(o)
        d["owners"] = sorted(owners, key=lambda o: -int(o["amount"] or 0))
    r["denoms"] = ds
    # промежуточные переходы через сеть контрагента: куда ведут её каналы
    hops = {d["path"].split("/")[3] for d in ds if d["path"].count("/") >= 3}
    r["remote_hops"] = {}
    try:
        r["pools"], r["pools_scanned"], r["names"] = pools_with(LCD, {d["ibc"] for d in ds})
    except Exception as e:  # noqa: BLE001
        r["pools_error"] = str(e)[:300]
    rb = os.environ.get("REMOTE_LCD") or REMOTE.get(remote_chain or "")
    if rb and remote_ch:
        r["remote_lcd"] = rb
        r["remote"] = channel_side(rb.rstrip("/"), "transfer", remote_ch)
        import hashlib
        r["remote_denoms"] = {}
        for d in ds:
            # тот же токен в сети контрагента: путь без нашего первого перехода
            rest = d["full"].split("/", 2)[2] if d["path"] else None
            rd = ("ibc/" + hashlib.sha256(rest.encode()).hexdigest().upper()) if rest and "/" in rest else (rest or d["base"])
            meta = tryget(rb.rstrip("/"), "/cosmos/bank/v1beta1/denoms_metadata/" + urllib.parse.quote(rd, safe=""))
            sup = tryget(rb.rstrip("/"), "/cosmos/bank/v1beta1/supply/by_denom?denom=" + urllib.parse.quote(rd))
            r["remote_denoms"][d["base"]] = {"denom": rd, "metadata": meta.get("metadata", meta),
                                             "supply": (sup.get("amount") or {}).get("amount", sup),
                                             "holders": remote_holders(rb.rstrip("/"), rd)}
        for h in hops:
            cs = tryget(rb.rstrip("/"), f"/ibc/core/channel/v1/channels/{h}/ports/transfer/client_state")
            r["remote_hops"][h] = ((cs.get("identified_client_state") or {}).get("client_state") or {}).get("chain_id")
        esc = tryget(rb.rstrip("/"), f"/ibc/apps/transfer/v1/channels/{remote_ch}/escrow_address")
        if "escrow_address" in esc:
            r["remote_escrow_balances"] = tryget(
                rb.rstrip("/"), f"/cosmos/bank/v1beta1/balances/{esc['escrow_address']}").get("balances")
    text = report(r)
    if outp:
        open(outp, "w", encoding="utf-8").write(text)
    if outj:
        json.dump(r, open(outj, "w"), ensure_ascii=False, indent=1)
    print(text)


def side_lines(name, s):
    ch = s.get("channel") or {}
    L = [f"## {name}", "",
         f"- Состояние канала: {ch.get('state')}, порядок {ch.get('ordering')}, версия {ch.get('version')}, "
         f"соединение {(ch.get('connection_hops') or ['?'])[0]}.",
         f"- Клиент {s.get('client_id')}: {s.get('client_status')}, сеть по ту сторону {s.get('counterparty_chain')}.",
         f"- Отправлено пакетов (next_sequence_send − 1): {s.get('next_send')}; не доставлено сейчас: "
         f"{s.get('unrelayed_commitments')}.",
         f"- По истории транзакций: отправок {s.get('send_total')}, приёмов {s.get('recv_total')}, "
         f"подтверждений {s.get('ack_total')}.",
         f"- Последние отправки: {', '.join(t or '?' for t in s.get('send_times') or []) or 'нет'}.",
         f"- Последние приёмы: {', '.join(t or '?' for t in (s.get('recv_times') or [])[:5]) or 'нет'}.",
         f"- Кто доставляет входящие пакеты (MsgRecvPacket, из последних 100): "
         f"{json.dumps(s.get('recv_relayers'), ensure_ascii=False)}.",
         f"- Кто доставляет подтверждения (MsgAcknowledgement): "
         f"{json.dumps(s.get('ack_relayers'), ensure_ascii=False)}."]
    if s.get("tx_search_error"):
        L.append(f"- Поиск транзакций: {s['tx_search_error']}")
    return L


def report(r):
    when = time.strftime("%d.%m.%Y %H:%M UTC", time.gmtime(r["t"]))
    L = [f"# Канал {r['channel']} Axiome ⇄ {r.get('remote_chain')} {r.get('remote_channel')}", "",
         f"LCD {r['lcd']}, {when}.", ""]
    L += side_lines("Сторона Axiome", r["axiome"])
    L.append(f"- Escrow канала в Axiome: {json.dumps(r.get('escrow_balances'), ensure_ascii=False)}.")
    L += ["", "## Номиналы, пришедшие по каналу", ""]
    for d in r.get("denoms") or []:
        L.append(f"- {d['base']} ({d['path']}) = {d['ibc']}, в обращении {d.get('supply')}.")
        for o in (d.get("owners") or [])[:8]:
            L.append(f"  - держатель {o['address']}: {o['amount']}" + (f", контракт кода {o['code_id']} «{o['label']}»" if o['code_id'] else ""))
            for k, v in (o.get("queries") or {}).items():
                if not (isinstance(v, str) and v.startswith("нет")):
                    L.append(f"    - {k}: {json.dumps(v, ensure_ascii=False)[:600]}")
    if not r.get("denoms"):
        L.append("- нет")
    names = r.get("names") or {}
    nm = lambda t: next((d["base"] for d in r.get("denoms") or [] if d["ibc"] == t), None) or names.get(t) or ("AXM" if t == "uaxm" else t)
    L += ["", f"## Пулы спота с этими номиналами (просмотрено {r.get('pools_scanned')})", ""]
    if r.get("pools_error"):
        L.append(f"- ошибка: {r['pools_error']}")
    for p in r.get("pools") or []:
        L.append(f"- {p['pool']}: {nm(p['t1'])} {p['r1']} / {nm(p['t2'])} {p['r2']}, комиссия {p['fee']}.")
    if r.get("remote"):
        L += [""] + side_lines(f"Сторона {r.get('remote_chain')} ({r.get('remote_lcd')})", r["remote"])
        L.append(f"- Escrow канала там: {json.dumps(r.get('remote_escrow_balances'), ensure_ascii=False)}.")
        for b, rd in (r.get("remote_denoms") or {}).items():
            L.append(f"- {b} там = {rd['denom']}, в обращении {rd['supply']}, метаданные {json.dumps(rd['metadata'], ensure_ascii=False)[:400]}.")
            for h in rd["holders"]:
                L.append(f"  - держатель {h.get('address')}: {h.get('amount')}" + (f", контракт кода {h['code_id']} «{h['label']}»" if h.get('code_id') else "") + (f" {h['error']}" if h.get('error') else ""))
                for k, v in (h.get("queries") or {}).items():
                    if not (isinstance(v, str) and v.startswith("нет")):
                        L.append(f"    - {k}: {json.dumps(v, ensure_ascii=False)[:600]}")
        for h, c in (r.get("remote_hops") or {}).items():
            L.append(f"- Промежуточный канал {h} в {r.get('remote_chain')} ведёт в сеть {c}.")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    main(sys.argv[1:])
