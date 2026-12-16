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
