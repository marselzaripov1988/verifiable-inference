#!/usr/bin/env python3
"""Что есть из IBC в живой сети. Только чтение, без транзакций.

    python3 ibc_probe.py [LCD ...] [-o probe.md] [--json probe.json]
    IBC_PROBE_LCD="http://127.0.0.1:1317,https://axm-lcd.trickle.pro"

Отвечает на вопросы, от которых зависит межсетевой арбитраж:
  * включён ли IBC вообще (запросы модуля отвечают, а не «unknown query path»);
  * какие каналы открыты и с какими сетями (chain_id контрагента из клиента);
  * какие IBC-номиналы уже ходят в сети (denoms / denom_traces);
  * включены ли контроллер и хост ICA и что разрешено хосту;
  * есть ли пересылка пакетов (packet-forward-middleware);
  * есть ли у контракта IBC-порт (--contract axm1…, можно несколько раз).

Ответ «нет модуля» (501, 404, код SDK 6/12 «unknown query path», «Not
Implemented») отличается от сбоя сети: первое — признак, второе — повод
спросить другой LCD.
"""
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

LCDS = os.environ.get("IBC_PROBE_LCD",
                      "http://127.0.0.1:1317,https://axm-lcd.trickle.pro").split(",")

ABSENT = "нет"         # модуль не отвечает: в сборке его нет
FAIL = "сбой"          # сеть, таймаут, 5xx кроме 501


class Lcd:
    def __init__(self, url, opener=None):
        self.url = url.rstrip("/")
        self.opener = opener or urllib.request.urlopen

    def get(self, path):
        """(статус, данные): статус "ok", ABSENT или FAIL."""
        req = urllib.request.Request(self.url + path,
                                     headers={"User-Agent": "ibc-probe",
                                              "Accept-Encoding": "identity"})
        try:
            with self.opener(req, timeout=20) as r:
                return "ok", json.load(r)
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")
            except Exception:  # noqa: BLE001
                pass
            if e.code in (404, 501) or absent_text(body):
                return ABSENT, body[:200]
            return FAIL, f"HTTP {e.code} {body[:200]}"
        except Exception as e:  # noqa: BLE001 — сеть, таймаут, не JSON
            return FAIL, str(e)[:200]


def absent_text(body):
    b = body.lower()
    return ("unknown query path" in b or "not implemented" in b
            or '"code":12' in b.replace(" ", ""))


def paged(lcd, path, key):
    """Все страницы списка; (статус, список)."""
    out, nxt = [], None
    while True:
        p = path + ("&" if "?" in path else "?") + "pagination.limit=200"
        if nxt:
            p += "&pagination.key=" + urllib.parse.quote(nxt)
        st, d = lcd.get(p)
        if st != "ok":
            return st, (out if out else d)
        out += d.get(key, [])
        nxt = (d.get("pagination") or {}).get("next_key")
        if not nxt:
            return "ok", out


def counterparty_chain(lcd, port, channel):
    st, d = lcd.get(f"/ibc/core/channel/v1/channels/{channel}/ports/{port}/client_state")
    if st != "ok":
        return None
    cs = (d.get("identified_client_state") or {}).get("client_state") or {}
    return cs.get("chain_id")


def probe(lcd, contracts=()):
    r = {"lcd": lcd.url, "t": int(time.time())}
    st, info = lcd.get("/cosmos/base/tendermint/v1beta1/node_info")
    if st != "ok":
        r["error"] = f"LCD не ответил: {info}"
        return r
    ni = info.get("default_node_info") or {}
    r["chain_id"] = ni.get("network")
    r["version"] = (info.get("application_version") or {}).get("version")

    st, chans = paged(lcd, "/ibc/core/channel/v1/channels", "channels")
    r["ibc"] = st
    r["channels"] = []
    if st == "ok":
        for c in chans:
            port, ch = c.get("port_id"), c.get("channel_id")
            r["channels"].append({
                "port": port, "channel": ch, "state": c.get("state"),
                "ordering": c.get("ordering"), "version": c.get("version"),
                "connection": (c.get("connection_hops") or [None])[0],
                "counterparty": (c.get("counterparty") or {}).get("channel_id"),
                "counterparty_chain": counterparty_chain(lcd, port, ch),
            })
    st, conns = paged(lcd, "/ibc/core/connection/v1/connections", "connections")
    r["connections"] = len(conns) if st == "ok" else st

    st, d = lcd.get("/ibc/apps/transfer/v1/params")
    r["transfer"] = d if st == "ok" else st
    denoms = []
    for path, key in (("/ibc/apps/transfer/v1/denoms", "denoms"),
                      ("/ibc/apps/transfer/v1/denom_traces", "denom_traces")):
        st, lst = paged(lcd, path, key)
        if st == "ok":
            denoms = lst
            break
    r["ibc_denoms"] = len(denoms)
    r["ibc_denoms_sample"] = denoms[:20]

    st, d = lcd.get("/ibc/apps/interchain_accounts/controller/v1/params")
    r["ica_controller"] = (d.get("params") or {}).get("controller_enabled") if st == "ok" else st
    st, d = lcd.get("/ibc/apps/interchain_accounts/host/v1/params")
    if st == "ok":
        p = d.get("params") or {}
        r["ica_host"] = p.get("host_enabled")
        r["ica_host_allow"] = p.get("allow_messages") or []
    else:
        r["ica_host"] = st
    st, d = lcd.get("/ibc/apps/packetforward/v1/params")
    r["pfm"] = "ok" if st == "ok" else st

    r["contracts"] = {}
    for c in contracts:
        st, d = lcd.get(f"/cosmwasm/wasm/v1/contract/{c}")
        r["contracts"][c] = ((d.get("contract_info") or {}).get("ibc_port_id") or "без IBC-порта"
                             if st == "ok" else st)
    return r


def denom_text(d):
    """denoms (v10): {"base", "trace": [{"port_id", "channel_id"}]};
    denom_traces (старые): {"path", "base_denom"}."""
    if "base" in d:
        path = "/".join(f"{h.get('port_id')}/{h.get('channel_id')}" for h in d.get("trace") or [])
        return f"{d['base']} ({path})" if path else d["base"]
    return f"{d.get('base_denom')} ({d.get('path')})"


def yes(v):
    return {True: "да", False: "выключен", ABSENT: "нет в сборке", FAIL: "не удалось проверить",
            None: "неизвестно"}.get(v, str(v))


def report(r):
    if "error" in r:
        return f"# IBC: {r['lcd']}\n\n{r['error']}\n"
    when = time.strftime("%d.%m.%Y %H:%M UTC", time.gmtime(r["t"]))
    L = [f"# IBC в сети {r.get('chain_id')}", "",
         f"LCD {r['lcd']}, версия узла {r.get('version')}, {when}.", ""]
    if r["ibc"] == "ok":
        open_ = [c for c in r["channels"] if c["state"] == "STATE_OPEN"]
        L.append(f"- Модуль IBC отвечает. Каналов {len(r['channels'])}, открытых {len(open_)}, "
                 f"соединений {r['connections']}.")
    else:
        L.append(f"- Модуль IBC: {yes(r['ibc'])}.")
    L.append(f"- Переводы ICS-20: " + (
        "включены" if isinstance(r["transfer"], dict) and
        (r["transfer"].get("params") or {}).get("send_enabled") else yes(
            r["transfer"] if not isinstance(r["transfer"], dict) else False)) + ".")
    L.append(f"- IBC-номиналов в сети: {r['ibc_denoms']}"
             + (": " + ", ".join(denom_text(d) for d in r["ibc_denoms_sample"])
                if r["ibc_denoms_sample"] else "") + ".")
    L.append(f"- ICA, контроллер: {yes(r['ica_controller'])}; хост: {yes(r['ica_host'])}"
             + (f", разрешено: {', '.join(r.get('ica_host_allow') or []) or 'ничего'}"
                if r['ica_host'] in (True, False) else "") + ".")
    L.append(f"- Пересылка пакетов (PFM): {'есть' if r['pfm'] == 'ok' else yes(r['pfm'])}.")
    for c, v in r["contracts"].items():
        L.append(f"- Контракт {c}: {v if isinstance(v, str) else yes(v)}.")
    if r["channels"]:
        L += ["", "| Порт | Канал | Состояние | Сеть контрагента | Канал там | Соединение |",
              "|---|---|---|---|---|---|"]
        for c in r["channels"]:
            L.append(f"| {c['port']} | {c['channel']} | {c['state']} | "
                     f"{c['counterparty_chain'] or '?'} | {c['counterparty'] or '?'} | "
                     f"{c['connection'] or '?'} |")
    return "\n".join(L) + "\n"


def main(argv):
    args, outp, outj, contracts = [], None, None, []
    it = iter(argv)
    for a in it:
        if a == "-o":
            outp = next(it)
        elif a == "--json":
            outj = next(it)
        elif a == "--contract":
            contracts.append(next(it))
        else:
            args.append(a)
    results = []
    for url in (args or LCDS):
        r = probe(Lcd(url), contracts)
        results.append(r)
        if not args and "error" not in r:
            break           # из списка по умолчанию хватит первого живого
    text = "\n".join(report(r) for r in results)
    if outp:
        open(outp, "w", encoding="utf-8").write(text)
    if outj:
        json.dump(results, open(outj, "w"), ensure_ascii=False, indent=1)
    print(text)


if __name__ == "__main__":
    main(sys.argv[1:])
