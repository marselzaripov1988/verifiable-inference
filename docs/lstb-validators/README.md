# Другие валидаторы LSTB: то же дополнение к узлу

Инструкция для администратора, у которого дополнение уже стоит на Macintosh LSTB. Здесь то, что отличается, если ставить его на следующие валидаторы. Подробности и пояснения в [первой инструкции](../macintosh-lstb/README.md).

**Начинайте, только когда М подтвердит установку и назовёт валидаторы.** Ключи, сид-фразы и пароли нам не нужны.

**Два правила:**

- **По одному.** Следующий валидатор трогайте не раньше чем через час после предыдущего и только если тот подписывает блоки. Не останавливайте два валидатора одновременно.
- **Не запускайте второй узел с тем же `priv_validator_key.json`** и не трогайте `data/priv_validator_state.json`.

Запас на каждый узел около 4,5 минуты: если пропустить больше 50 блоков из 100, сеть отключит валидатор.

## 1. Назвать узел и выбрать порт

Дайте узлу короткое имя латиницей и выберите порт. На одном сервере порты должны быть разными: у Macintosh LSTB уже занят 26680, следующим дайте 26681, 26682, 26683. На отдельном сервере подойдёт 26680.

```
NAME=falcon
PORT=26681
SERVICE=axmd-falcon
NODE_HOME=/root/.axmd-falcon
BIN=/usr/local/bin/axmd

ss -ltn | grep ":$PORT " || echo "порт свободен"
systemctl cat $SERVICE | grep -E '^(ExecStart|User|Environment)'
```

Значения выше для примера, поставьте свои. `BIN` и `NODE_HOME` должны совпасть с тем, что показано в `ExecStart`. Если узел запущен через Docker или cosmovisor, напишите нам.

Все команды ниже выполняйте в этом же окне. Если открыли новое, снова задайте пять строк.

## 2. Проверить программу

```
$BIN version
$BIN q wasm libwasmvm-version
```

- **Версия начинается с `v2.3.0-1-g`:** программа уже с дополнением, например потому, что она общая с Macintosh LSTB. Шаг 3 пропустите.
- **Версия `2.3.0` или похожая без `-1-g`:** нужен шаг 3.
- **libwasmvm не `2.3.7` или другая версия узла:** остановитесь и пришлите вывод.

## 3. Взять готовую программу

Собирать заново не нужно. На том же сервере она лежит в `/root/axmd-lane`. На другой сервер скопируйте этот файл и сравните на обоих `sha256sum /root/axmd-lane`: строки должны совпасть.

```
/root/axmd-lane version                    # начинается с v2.3.0-1-g
/root/axmd-lane q wasm libwasmvm-version   # 2.3.7
```

Если на новом сервере файл не запускается с ошибкой про `GLIBC`, соберите его там же по шагу 2 первой инструкции.

## 4. Подготовить и проверить настройки

Узел пока работает. У каждого узла свой файл и свой токен.

```
umask 077
cat > /root/backrun-$NAME.toml <<EOF

[backrun]
enabled = true
listen = "127.0.0.1:$PORT"
token = "$(openssl rand -hex 32)"
allowed-signers = ["axm1j25h7ee8xzh2xjfstlwe0v75eaqyg2znjj82zk"]
EOF

/root/axmd-lane init check --home /tmp/axm-check --chain-id check >/dev/null 2>&1
cat /root/backrun-$NAME.toml >> /tmp/axm-check/config/app.toml
/root/axmd-lane export --home /tmp/axm-check 2>&1 | grep backrun || echo "настройки в порядке"
rm -rf /tmp/axm-check
```

Нужен ответ «настройки в порядке». Порт 26680–26683 наружу не открывайте.

## 5. Включить и перезапустить

```
cp -p "$BIN" /root/axmd-before-$NAME
cp -p "$NODE_HOME/config/app.toml" /root/app.toml.before-$NAME
grep -n '^\[backrun\]' "$NODE_HOME/config/app.toml"   # должно быть пусто

systemctl stop $SERVICE
cat /root/backrun-$NAME.toml >> "$NODE_HOME/config/app.toml"
chmod 600 "$NODE_HOME/config/app.toml"
chown --reference=/root/app.toml.before-$NAME "$NODE_HOME/config/app.toml"
install -m 755 /root/axmd-lane "$BIN"
systemctl start $SERVICE
```

Если шаг 3 вы пропустили, строку `install` не выполняйте.

Если программа `BIN` общая для нескольких узлов, остальные узлы сами её не подхватят: они получат новую программу при своём следующем перезапуске. Без раздела `[backrun]` она работает как обычная.

## 6. Проверить

```
RPC=$(sed -n '/^\[rpc\]/,/^\[/s/^laddr = "tcp:\/\/\(.*\)"/\1/p' "$NODE_HOME/config/config.toml")
curl -s "http://${RPC/0.0.0.0/127.0.0.1}/status" | jq '.result.sync_info | {latest_block_height, catching_up}'
journalctl -u $SERVICE -n 300 --no-pager | grep -i backrun
TOKEN=$(grep '^token' /root/backrun-$NAME.toml | cut -d'"' -f2)
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:$PORT/status
```

Высота растёт, `catching_up` равно `false`, в журнале есть `the lane listens`, последняя команда отвечает вроде `{"height":…,"inserted":0,"proposals":0,"waiting":0}`. В обозревателе валидатор активен и подписывает новые блоки.

## 7. Открыть боту порт

**На сервере Macintosh LSTB** пользователь `axm-lane` уже есть, добавьте ему ещё один порт:

```
KEYS=/home/axm-lane/.ssh/authorized_keys
grep -q "127.0.0.1:$PORT\"" $KEYS || sed -i "s/^restrict,port-forwarding,/&permitopen=\"127.0.0.1:$PORT\",/" $KEYS
cat $KEYS
```

Должна остаться одна строка, в ней `permitopen` для каждого порта, старый 26680 на месте.

**На другом сервере** заведите пользователя:

```
useradd -r -m -d /home/axm-lane -s /usr/sbin/nologin axm-lane
install -d -m 700 -o axm-lane -g axm-lane /home/axm-lane/.ssh
echo "restrict,port-forwarding,permitopen=\"127.0.0.1:$PORT\" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINPGSxBMvpSG5j4RQunf8A4eR2peM6B3XG5USR+NQubE axm-lane-bot" > /home/axm-lane/.ssh/authorized_keys
chown axm-lane: /home/axm-lane/.ssh/authorized_keys
chmod 600 /home/axm-lane/.ssh/authorized_keys
```

## 8. Что прислать

По каждому валидатору:

- его название и порт из шага 1;
- вывод шагов 2 и 6, без токена;
- если сервер другой: адрес, порт SSH и вывод `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub`.

Токен из `/root/backrun-$NAME.toml` передайте М отдельно, личным сообщением, и подпишите, от какого он валидатора.

## Вернуть как было

```
systemctl stop $SERVICE
cp -p /root/app.toml.before-$NAME "$NODE_HOME/config/app.toml"
systemctl start $SERVICE
```

Этого достаточно: без раздела `[backrun]` дополнение выключено. Прежняя программа лежит в `/root/axmd-before-$NAME`. Если `BIN` общий, менять её обратно нужно только вместе с остальными узлами на этом сервере.
