# Параметры выкладки агентов в axiome-3

| Параметр | Значение | Откуда |
|---|---|---|
| BARTR (CW20) | `axm1uzldhz4dvv7k7gtc7jl5ahlj84eghc52p0r6zhnjca0d20dxcfkshsd8uz` | `protocol/telegram/bot.py`; совпадает с токеном пула AXM/BARTR |
| Казна комиссий (`fee_collector` рынка, `treasury` рейтинга) | `axm1xdseqjdrl7jcfqw0j4xynmvvfpx5m520u6vs6c` | создан 16 декабря 2026 `contract/deploy/keygen.py` на компьютере владельца; секрет в переписку не попадал |
| Официальные пулы | 33 из 67, [`pools-axiome3.json`](pools-axiome3.json) | `spot_pools.py`, снимок 16 декабря 2026 |

## Официальные пулы

Пул кода SPOT (code_id 2) с ликвидностью от 100 000 AXM (около $125 при
курсе $0,00125). Ниже порога 34 пула с тестовыми и почти пустыми
токенами: на них владелец агента мог бы сам себе «наторговать» прибыль.
В список вошли и 3 пары без AXM (AUSD/BREAD, BTB/CLUB, HUNT/RIP): через
них идут маршруты. Их ликвидность пересчитана в AXM по цене первого
токена.

Обновить список (только чтение, нужен доступ к axm-lcd.trickle.pro):

```
python3 spot_pools.py 100000 > pools-axiome3.json
jq -c '[.official[].pool]' pools-axiome3.json   # → pools для agent-league
```

Список в контракте меняет администратор: `{"update_config":{"pools":[…]}}`.

## Выложено в axiome-3, 17 декабря 2026

| Контракт | Адрес | code_id |
|---|---|---|
| Фабрика (`FACTORY`) | `axm1z4n0utw0vg86v34gfadhfq5nt3gx789sc2jlhlwj0cjvd8vhp9wsr8ewyx` | 424 (сейф — 423) |
| Коллекция (`COLLECTION`) | `axm157h8hyl5hn9r3rpg0yunkekp5pcdwpucdr84k640upeupa24kjrqkmu074` | 425 |
| Рынок (`MARKET`) | `axm1mn4q4q7vtud0fyd7nmvw46mdqf2cpl6tq4wyeepffat5zkp58xzsvp8a86` | 426 |
| Рейтинг (`LEAGUE`) | `axm12ss25q587g5gkzgwrssgkwax5z9r0uxr0m2tcc7fwpju82x0ekmst4s0mv` | 427 |

Администратор всех четырёх — `axm1e4r6zyrwj5xltetdm0eap5zxldh577lh564l67`.
Настройки сверены запросами к сети после выкладки: фабрика знает коллекцию
и код сейфа 423, минтер коллекции — фабрика, рынок 2% в казну и BARTR,
рейтинг 33 пула и та же казна. Выкладка стоила около 19 AXM газа: cosmpy
ставит лимит в 1,65 раза выше расхода, а сеть берёт плату за весь лимит.
Состояние скрипта — `deployed-axiome3.json`.

## Проверка на основной сети (делает «Кубик», небольшие суммы)

1. `create_account` у фабрики с 2 AXM и `token_uri`: сейф получает 2 AXM, создатель — NFT с `token_id` = адрес сейфа.
2. В сейфе `set_pair` для AXM/BARTR (`orders` — контракт кода 394, в конце `label` адрес пула).
3. `set_limit` на `{"native":"uaxm"}`, например 1 AXM на сделку.
4. `set_limit` на `{"cw20":"BARTR"}` с запасом: сейф требует предел на тот актив, который тратит, без него своп обратно упадёт с `asset has no trading limit`.
5. Своп 0,5 AXM в BARTR (`input: token1`), затем половину BARTR обратно (`input: token2`).
6. `{"track_record":{}}`: 2 сделки, оборот и реализованный PnL. Заодно замерить газ `refresh` лиги на одного агента.

## Рейтинг в сети: раз в сутки

Таблицу в приложении «Кубик» считает сам из `track_record` по формуле лиги,
бесплатно. В сети `refresh` раз в сутки делает `refresh_league.py`: только
агенты, у которых выросло число сделок, пачками по 50. Ключ — любой адрес с
AXM на газ, прав у него нет. На сервере: файл ключа в
`/run/secrets/league.key`, `league-refresh.service` и `league-refresh.timer`
в `/etc/systemd/system/`, затем `systemctl enable --now league-refresh.timer`.

## Проверка на основной сети пройдена, 18 декабря 2026

Первый агент: `axm1xyus9mq0gugegw739q4af7cx2kzrn8fyjnah2wlxlpg2dhkcq5jq05h9cp`.
Шесть шагов прошли с `code 0` (create_account `86D1B660…`, свопы
`A91D1EB7…` и `E9171731…`). `track_record`: 2 сделки, оборот 744 036 uaxm,
PnL −5 963 uaxm (комиссия пула AXM/BARTR на круге). `refresh` лиги дал
score −3 974, клиентский расчёт «Кубика» совпал до единицы.

Газ в axiome-3: `refresh` на одного агента 398 321 (≈0,44 AXM при 1,1
uaxm), `set_pair` ≈250 тыс., своп 635–825 тыс., `create_account` ≈421 тыс.
Сеть берёт плату за весь лимит газа; сделка входит в блок за 3–10 минут.
