"""Экран «Имена» кабинета: доменная зона .axm (protocol/domain-zone).

Всё, что показывается, прочитано из контракта зоны: свободно ли имя, цена,
владелец, срок, записи, поддомены, основное имя кошелька. Каждое действие —
строка `axiomesign://` и команда `axmd`, подписывает владелец в своём
кошельке, как и остальные действия кабинета.

Проверки здесь повторяют проверки контракта, чтобы человек узнал об ошибке
до подписи, а не после неудачной сделки с платой за газ.
"""

import re
import time
import urllib.parse

import server

#: Зона в axiome-3, выложена 18 декабря 2026 (protocol/domain-zone/README.md).
ZONE = "axm1ujt8ahf9sjk770advk7688k6xfwkphyhvr5hfhf00feu28p5c8rqe9ttd2"

LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
PATH = re.compile(r"/[A-Za-z0-9/._~-]{0,511}")
TEXT_KEY = re.compile(r"[a-z0-9._-]{1,32}")


def check_label(label):
    if not LABEL.fullmatch(label or "") or label[2:4] == "--":
        raise ValueError(f"имя {label!r}: строчные латинские буквы, цифры и "
                         f"дефис, до 63 знаков, без дефиса в начале и конце")
    return label


def split_name(name, zone="axm"):
    """«agent», «agent.axm», «bot.agent.axm» → (agent, bot|None)."""
    name = (name or "").strip().lower()
    if name.endswith("." + zone):
        name = name[:-len(zone) - 1]
    parts = name.split(".")
    if len(parts) > 2:
        raise ValueError("не больше двух уровней: bot.agent.axm")
    label = check_label(parts[-1])
    sub = check_label(parts[0]) if len(parts) == 2 else None
    return label, sub


def parse_endpoint(url):
    """«https://host/path» → {"host", "path"} в форме контракта."""
    u = urllib.parse.urlsplit((url or "").strip())
    host = (u.hostname or "").lower()
    labels = host.split(".")
    if (u.scheme != "https" or u.port or u.username or u.query or u.fragment
            or len(labels) < 2 or not all(LABEL.fullmatch(x) for x in labels)
            or not any(c.isalpha() for c in labels[-1])):
        raise ValueError("адрес сервиса вида https://домен/путь, без порта "
                         "и параметров")
    path = u.path or "/"
    if not PATH.fullmatch(path) or path.startswith("//"):
        raise ValueError("в пути только буквы, цифры и / . _ ~ -")
    return {"host": host, "path": path}


def years_of(args, cfg):
    try:
        years = int(args.get("years") or 1)
    except ValueError:
        raise ValueError("число лет — целое")
    if not 1 <= years <= int(cfg["max_years"]):
        raise ValueError(f"от 1 до {cfg['max_years']} лет")
    return years


def address_arg(args, key, what):
    a = (args.get(key) or "").strip().lower()
    if not server.valid_address(a):
        raise ValueError(f"{what}: адрес axm1… с верной контрольной суммой")
    return a


class Names:
    def __init__(self, rest, zone=ZONE, chainmod=server.chain):
        self.rest, self.zone, self.chain = rest, zone, chainmod
        self._cfg = None

    def q(self, msg):
        return self.chain.query_smart(self.rest, self.zone, msg)

    def config(self):
        if self._cfg and time.time() - self._cfg[0] < 300:
            return self._cfg[1]
        cfg = self.q({"config": {}})
        self._cfg = (time.time(), cfg)
        return cfg

    def per_year(self, label):
        p = self.config()["prices"]
        return int(p["short"] if len(label) <= 3 else
                   p["four"] if len(label) == 4 else p["base"])

    def full(self, label, sub=None):
        z = self.config()["zone"]
        return f"{sub}.{label}.{z}" if sub else f"{label}.{z}"

    def info(self):
        cfg = self.config()
        p = {k: server.fmt(v) for k, v in cfg["prices"].items()}
        return {"zone": cfg["zone"], "contract": self.zone,
                "prices": p, "grace_days": int(cfg["grace_seconds"]) // 86400,
                "max_years": cfg["max_years"]}

    def lookup(self, name):
        label, sub = split_name(name, self.config()["zone"])
        out = {"name": self.full(label, sub)}
        if sub:
            out["record"] = self.q({"resolve": {"name": out["name"]}})
            out["state"] = "active" if out["record"] else "available"
            return out
        d = self.q({"domain": {"name": label}})
        out.update(state=d["state"], owner=d.get("owner"),
                   expires=d.get("expires"),
                   price=self.per_year(label),
                   price_text=server.fmt(self.per_year(label)))
        if d["state"] == "active":
            out["record"] = self.q({"resolve": {"name": label}})
        return out

    def of(self, address):
        if not server.valid_address(address):
            raise ValueError("адрес кошелька axm1… с ошибкой")
        tokens = self.q({"tokens": {"owner": address, "limit": 100}})["tokens"]
        names = []
        for label in tokens:
            rec = self.q({"resolve": {"name": label}})
            if rec is None:
                continue
            subs = self.q({"subdomains": {"parent": label, "limit": 100}})
            names.append({"label": label, "name": rec["name"],
                          "expires": rec["expires"],
                          "address": rec["address"],
                          "endpoint": rec.get("endpoint"),
                          "texts": rec.get("texts") or {},
                          "per_year": server.fmt(self.per_year(label)),
                          "subdomains": [{"name": s["name"],
                                          "owner": s["owner"]} for s in subs]})
        primary = self.q({"primary": {"address": address}})
        return {"address": address, "names": names, "primary": primary}

    def action(self, kind, args):
        cfg = self.config()
        z = cfg["zone"]
        if kind == "register":
            label, sub = split_name(args.get("name"), z)
            if sub:
                raise ValueError("поддомен выдаёт владелец имени, "
                                 "он бесплатный")
            state = self.q({"domain": {"name": label}})["state"]
            if state != "available":
                raise ValueError({"reserved": "имя зарезервировано",
                                  "active": "имя занято",
                                  "grace": "имя в льготном периоде прежнего "
                                           "владельца"}[state])
            years = years_of(args, cfg)
            msg = {"register": {"name": label, "years": years}}
            if args.get("endpoint"):
                msg["register"]["records"] = {
                    "endpoint": parse_endpoint(args["endpoint"])}
            due = self.per_year(label) * years
            return {"title": f"Купить {label}.{z} на {years} г. за "
                             f"{server.fmt(due)} AXM",
                    "contract": self.zone, "msg": msg,
                    "funds": [{"denom": cfg["denom"], "amount": str(due)}],
                    "note": "Имя запишется на кошелёк, который подпишет "
                            "сделку. Оплата уходит в казну зоны."}
        if kind == "renew":
            label, _ = split_name(args.get("name"), z)
            years = years_of(args, cfg)
            due = self.per_year(label) * years
            return {"title": f"Продлить {label}.{z} на {years} г. за "
                             f"{server.fmt(due)} AXM",
                    "contract": self.zone,
                    "msg": {"renew": {"name": label, "years": years}},
                    "funds": [{"denom": cfg["denom"], "amount": str(due)}],
                    "note": f"Срок считается от текущего окончания. После "
                            f"окончания ещё {int(cfg['grace_seconds']) // 86400}"
                            f" дней продлить можете только вы."}
        if kind == "records":
            label, sub = split_name(args.get("name"), z)
            records = {"texts": {}}
            if args.get("address"):
                records["address"] = address_arg(args, "address", "кошелёк")
            if args.get("endpoint"):
                records["endpoint"] = parse_endpoint(args["endpoint"])
            tg = (args.get("telegram") or "").strip()
            if tg:
                if not re.fullmatch(r"@?[A-Za-z0-9_]{5,32}", tg):
                    raise ValueError("Telegram вида @username")
                records["texts"]["telegram"] = "@" + tg.lstrip("@")
            return {"title": f"Записи {self.full(label, sub)}",
                    "contract": self.zone,
                    "msg": {"set_records": {"name": self.full(label, sub),
                                            "records": records}},
                    "note": "Записи заменяются целиком: пустое поле "
                            "стирается. Пустой кошелёк — имя указывает на "
                            "владельца."}
        if kind == "subdomain":
            label, sub = split_name(args.get("parent"), z)
            if sub:
                raise ValueError("поддомен выдаётся только от имени "
                                 "второго уровня")
            child = check_label((args.get("label") or "").strip().lower())
            owner = address_arg(args, "owner", "владелец поддомена")
            return {"title": f"Выдать {child}.{label}.{z}",
                    "contract": self.zone,
                    "msg": {"set_subdomain": {"parent": label,
                                              "label": child,
                                              "owner": owner}},
                    "note": "Например, кошельку агента. Поддомен бесплатный "
                            "и живёт, пока действует и не продано "
                            "родительское имя."}
        if kind == "remove_subdomain":
            label, sub = split_name(args.get("name"), z)
            if not sub:
                raise ValueError("укажите поддомен: bot.agent.axm")
            return {"title": f"Отозвать {self.full(label, sub)}",
                    "contract": self.zone,
                    "msg": {"remove_subdomain": {"parent": label,
                                                 "label": sub}}}
        if kind == "primary":
            name = (args.get("name") or "").strip()
            if name:
                label, sub = split_name(name, z)
                name = self.full(label, sub)
            return {"title": f"Основное имя кошелька: {name}" if name else
                             "Снять основное имя",
                    "contract": self.zone,
                    "msg": {"set_primary": {"name": name or None}},
                    "note": "Подписывайте тем кошельком, на который "
                            "указывает имя. Так агента узнают по имени, "
                            "а не по адресу."}
        if kind == "transfer":
            label, sub = split_name(args.get("name"), z)
            if sub:
                raise ValueError("передаётся имя второго уровня")
            to = address_arg(args, "recipient", "получатель")
            return {"title": f"Передать {label}.{z}",
                    "contract": self.zone,
                    "msg": {"transfer_nft": {"recipient": to,
                                             "token_id": label}},
                    "note": "Необратимо. Получатель станет владельцем, "
                            "поддомены отзовутся, кошелёк в записи "
                            "сбросится на получателя."}
        raise ValueError(f"неизвестное действие {kind!r}")
