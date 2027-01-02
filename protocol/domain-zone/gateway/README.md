# Web2-шлюз зоны .axm

Имена зоны открываются в любом браузере и внутри Telegram без расширений и
смены DNS: `https://spot.axm.artery-testnet.online`,
`https://bot1.spot.axm.artery-testnet.online`. Устроено так же, как eth.limo
для `.eth`.

| Запись имени | Что отдаёт шлюз |
|---|---|
| текст `ipfs` = CID | сайт из IPFS с этого же адреса (через локальный Kubo или публичный шлюз) |
| текст `redirect` = `https://…` | 302 на этот адрес (например, `https://t.me/…`) |
| `endpoint` | 302 на `https://host/path` из записи |
| ничего из этого, имя свободно или истекло | 404 |

Порядок проверки — сверху вниз. Сайты по `endpoint` перенаправляются, а не
проксируются: иначе чужой сайт отдавался бы с нашего домена и под нашим
сертификатом. Записи кешируются на 2 минуты (`--ttl`), так что смена записи в
блокчейне доходит до шлюза за это время, без правки конфигов. Отдельных типов
для IPFS и редиректа в контракте нет, а обновить его нельзя, поэтому это
текстовые записи по договорённости.

## Состав

- `gateway.py` — резолвер и сервер (только стандартная библиотека Python):
  имя из заголовка Host, чтение `resolve` через LCD, кеш, отдача по таблице
  выше, `/ask` для Caddy.
- `Caddyfile` — HTTPS. Сертификат выпускается по требованию на каждое имя,
  только если `/ask` подтвердил, что имя действует и у него есть что отдать.
  API-токен DNS не нужен; `bot1.spot.axm.…` работает так же, как
  `spot.axm.…` (wildcard-сертификат покрыл бы только один уровень).
- `test_gateway.py` — проверки на подставном реестре и IPFS.

## Запуск

DNS: одна запись `A  *.axm.artery-testnet.online → IP сервера`. Порты 80 и
443 сервера должны быть у Caddy.

```sh
python3 gateway.py --lcd https://axm-lcd.trickle.pro \
  --contract axm1ujt8ahf9sjk770advk7688k6xfwkphyhvr5hfhf00feu28p5c8rqe9ttd2 \
  --base artery-testnet.online --ipfs-gateway https://ipfs.io
AXM_BASE=artery-testnet.online caddy run --config Caddyfile
```

systemd-служба шлюза:

```ini
[Unit]
Description=axm web2 gateway
After=network-online.target

[Service]
ExecStart=/usr/bin/python3 /opt/axm-gateway/gateway.py --lcd https://axm-lcd.trickle.pro --contract axm1ujt8ahf9sjk770advk7688k6xfwkphyhvr5hfhf00feu28p5c8rqe9ttd2 --base artery-testnet.online --ipfs-gateway https://ipfs.io
DynamicUser=yes
Restart=always

[Install]
WantedBy=multi-user.target
```

Проверка: `curl -sI https://spot.axm.artery-testnet.online` → `302` и
`Location` из записи spot.axm.

Если на сервере 443 уже занят nginx, есть два пути: отдать имена шлюза
отдельному серверу или поставить Caddy перед nginx и передавать nginx
остальные домены.
