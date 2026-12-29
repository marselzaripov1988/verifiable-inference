# Дополнение к узлу валидатора LSTB

Инструкция для администратора. Она самостоятельная: читать что-то ещё не нужно. Нужно поставить на узел axmd v2.3.0 с одним дополнением и перезапустить узел. Займёт около часа, почти всё это время уйдёт на сборку, узел простаивает меньше минуты.

**Что делает дополнение.** Когда ваш валидатор собирает блок, он может поставить транзакцию нашего бота сразу после указанной чужой сделки. Поставить её раньше сделки, выкинуть или задержать чужую транзакцию оно не умеет. Правила сети не меняются, остальные валидаторы принимают такие блоки как обычные. Весь код в файле [axm-node-backrun-lane.patch](https://raw.githubusercontent.com/marselzaripov1988/verifiable-inference/macintosh-lstb-node/docs/macintosh-lstb/axm-node-backrun-lane.patch).

**Что остаётся у вас.** Ключ валидатора, кошелёк оператора и сервер. Ключи, сид-фразы и пароли нам не нужны, не присылайте их.

**Правила безопасности:**

- **Не запускайте второй узел с тем же `priv_validator_key.json`**, даже для проверки, и не трогайте `data/priv_validator_state.json`.
- **Если у вас несколько валидаторов, ставьте по одному.** Следующий трогайте не раньше чем через час и только если предыдущий подписывает блоки.
- **Запас на остановку около 4,5 минуты.** Если пропустить больше 50 блоков из 100, сеть отключит валидатор минимум на 10 минут, и его придётся возвращать командой `unjail`.
- **Что-то не совпало с инструкцией:** остановитесь и пришлите вывод. До шага 5 узел работает как обычно.

Шаги 1, 2 и 4–8 проходите для каждого валидатора отдельно. Шаг 3 нужен один раз на сервер.

## 1. Назвать узел и выбрать порт

Дайте узлу короткое имя: строчная латиница, цифры, дефис. Выберите порт: первому валидатору на сервере 26680, следующим на том же сервере 26681, 26682 и так далее. Порты на одном сервере не должны повторяться.

```
NAME=falcon
PORT=26680
SERVICE=axmd-falcon
NODE_HOME=/root/.axmd-falcon
BIN=/usr/local/bin/axmd

uname -m                      # x86_64
ldd --version | head -1       # версия glibc, понадобится в шаге 3
ss -ltn | grep ":$PORT " || echo "порт свободен"
systemctl cat $SERVICE | grep -E '^(ExecStart|User|Environment)'
```

Значения выше для примера, поставьте свои. `BIN` и `NODE_HOME` должны совпасть с тем, что показано в `ExecStart`. Если узел работает через cosmovisor, `BIN` это файл `cosmovisor/current/bin/axmd` в папке узла. Если через Docker или как-то иначе, напишите нам, как он запускается.

Все команды ниже выполняйте в этом же окне. Если открыли новое, снова задайте пять строк.

## 2. Проверить программу

```
$BIN version
$BIN q wasm libwasmvm-version
```

- **Версия `2.3.0` или похожая, без `-1-g`:** обычная программа, идите к шагу 3.
- **Версия начинается с `v2.3.0-1-g`:** программа уже с дополнением, потому что общая с другим вашим валидатором. Шаг 3 и строку `install` в шаге 5 пропустите.
- **Другая версия узла или libwasmvm не `2.3.7`:** остановитесь и пришлите вывод.

## 3. Собрать программу, один раз на сервер

Если `/root/axmd-lane` на этом сервере уже есть, переходите к проверке в конце шага.

Нужны git и Docker. Собирайте лучше на другой машине: сборка нагружает процессор и память.

```
curl -fLO https://raw.githubusercontent.com/marselzaripov1988/verifiable-inference/macintosh-lstb-node/docs/macintosh-lstb/axm-node-backrun-lane.patch
echo "120d15a8fb3fc960b654e4547679b87b9a96a09bd0044c0b375182e73c5caf98  axm-node-backrun-lane.patch" | sha256sum -c
git clone --depth 1 --branch v2.3.0 https://github.com/axiome-pro/axm-node.git
cd axm-node
git -c user.name=node -c user.email=node@localhost am ../axm-node-backrun-lane.patch
```

Дальше одна из двух команд, по версии glibc на сервере валидатора.

glibc 2.34 и новее (Ubuntu 22.04+, Debian 12+):

```
docker run --rm -v "$PWD:/axm-node" -w /axm-node golang:1.26.11-bookworm \
  sh ./scripts/build-all.sh linux_amd64
```

glibc 2.31–2.33 (Ubuntu 20.04, Debian 11):

```
docker run --rm -v "$PWD:/axm-node" -w /axm-node \
  -e GO_VERSION=1.26.11 \
  -e GO_SHA256=9849f4e04ee35303714e34fbc3ac8ab44ea3e448a95aa182f91e3b9b79c710ec \
  ubuntu:20.04 sh ./scripts/build-all.sh linux_amd64-glibc2.31
```

Скопируйте `builds/linux_amd64/axmd` (или `builds/linux_amd64-glibc2.31/axmd`) на сервер валидатора как `/root/axmd-lane`. На другие свои серверы с такой же или более новой glibc копируйте тот же файл.

Проверка на сервере валидатора:

```
chmod +x /root/axmd-lane
/root/axmd-lane version                    # начинается с v2.3.0-1-g
/root/axmd-lane q wasm libwasmvm-version   # 2.3.7
```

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

Нужен ответ «настройки в порядке». Если вместо него строка со словом backrun, в ней написано, что исправить. Порт из шага 1 наружу не открывайте.

## 5. Включить и перезапустить

```
[ -e /root/axmd-before-$NAME ] || cp -p "$BIN" /root/axmd-before-$NAME
[ -e /root/app.toml.before-$NAME ] || cp -p "$NODE_HOME/config/app.toml" /root/app.toml.before-$NAME
grep -n '^\[backrun\]' "$NODE_HOME/config/app.toml"   # должно быть пусто, иначе остановитесь

systemctl stop $SERVICE
cat /root/backrun-$NAME.toml >> "$NODE_HOME/config/app.toml"
chmod 600 "$NODE_HOME/config/app.toml"
chown --reference=/root/app.toml.before-$NAME "$NODE_HOME/config/app.toml"
install -m 755 /root/axmd-lane "$BIN"
systemctl start $SERVICE
```

Если в шаге 2 версия уже была с `-1-g`, строку `install` не выполняйте.

**Несколько валидаторов с одной программой `BIN`.** Замена файла не останавливает остальные узлы. Они возьмут новую программу при своём следующем перезапуске, а без раздела `[backrun]` она работает как обычная.

## 6. Проверить

```
RPC=$(sed -n '/^\[rpc\]/,/^\[/s/^laddr = "tcp:\/\/\(.*\)"/\1/p' "$NODE_HOME/config/config.toml")
curl -s "http://${RPC/0.0.0.0/127.0.0.1}/status" | jq '.result.sync_info | {latest_block_height, catching_up}'
journalctl -u $SERVICE -n 300 --no-pager | grep -i backrun
TOKEN=$(grep '^token' /root/backrun-$NAME.toml | cut -d'"' -f2)
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:$PORT/status
```

Высота растёт, `catching_up` равно `false`, в журнале есть `the lane listens`, последняя команда отвечает вроде `{"height":…,"inserted":0,"proposals":0,"waiting":0}`. В обозревателе валидатор активен и подписывает новые блоки. Ноль в `inserted` это нормально: пока бот не подключён, дополнение ничего не делает.

Если узел не поднялся за две минуты, сразу верните всё назад, раздел в конце.

## 7. Открыть боту порт

Боту нужен только этот порт, через SSH. Заведите пользователя без командной строки. **Первый валидатор на сервере:**

```
useradd -r -m -d /home/axm-lane -s /usr/sbin/nologin axm-lane
install -d -m 700 -o axm-lane -g axm-lane /home/axm-lane/.ssh
echo "restrict,port-forwarding,permitopen=\"127.0.0.1:$PORT\" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINPGSxBMvpSG5j4RQunf8A4eR2peM6B3XG5USR+NQubE axm-lane-bot" > /home/axm-lane/.ssh/authorized_keys
chown axm-lane: /home/axm-lane/.ssh/authorized_keys
chmod 600 /home/axm-lane/.ssh/authorized_keys
```

**Следующий валидатор на том же сервере.** Пользователь `axm-lane` уже есть, добавьте ему ещё один порт:

```
KEYS=/home/axm-lane/.ssh/authorized_keys
grep -q "127.0.0.1:$PORT\"" $KEYS || sed -i "s/^restrict,port-forwarding,/&permitopen=\"127.0.0.1:$PORT\",/" $KEYS
cat $KEYS
```

Должна остаться одна строка, в ней `permitopen` для каждого порта, прежние на месте.

С этим ключом нельзя выполнять команды на сервере и нельзя попасть на другие порты. Если в `sshd_config` есть `AllowUsers` или `AllowTcpForwarding no`, разрешите проброс для `axm-lane`. Если SSH открыт только для избранных адресов, спросите у нас адрес сервера бота и добавьте его.

## 8. Что прислать

По каждому валидатору одно сообщение:

```
Валидатор: название в обозревателе
Имя и порт: из шага 1
Сервер: адрес и порт SSH
Отпечаток: вывод ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
Проверка: вывод шагов 2 и 6
```

Токен из `/root/backrun-$NAME.toml` отправьте **отдельным личным сообщением** тому, кто прислал вам эту инструкцию, и подпишите, от какого он валидатора. Не в общий чат. Токен не даёт доступа к серверу или деньгам.

## Вернуть как было

Достаточно вернуть настройки, без раздела `[backrun]` дополнение выключено:

```
systemctl stop $SERVICE
cp -p /root/app.toml.before-$NAME "$NODE_HOME/config/app.toml"
systemctl start $SERVICE
```

Если узел не запускается с новой программой, верните и её, между `stop` и `start`:

```
install -m 755 /root/axmd-before-$NAME "$BIN"
```

**Если `BIN` общий для нескольких валидаторов,** сначала верните настройки у всех, где есть раздел `[backrun]`, и только потом программу: прежняя программа этот раздел не использует, и бот останется без ответа. Прежняя программа лежит в копии самого первого валидатора, с которого вы начали.

Данные узла дополнение не меняет. Чтобы закрыть доступ боту: `userdel -r axm-lane`.

При следующем обновлении сети ставьте обычную новую версию axmd и напишите нам: дополнение под неё нужно собрать заново.
