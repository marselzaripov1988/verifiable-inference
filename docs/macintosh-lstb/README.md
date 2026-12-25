# Macintosh LSTB: установка дополнения к узлу

Нужно собрать axmd v2.3.0 с одним дополнением, заменить им программу узла и перезапустить узел. Ключ валидатора, кошелёк оператора и сервер остаются у вас. Нам не нужны ни ключи, ни сид-фраза, ни пароль от сервера.

**Что делает дополнение.** Когда ваш валидатор собирает блок, он может поставить транзакцию нашего бота сразу после указанной чужой сделки. Поставить её раньше сделки, выкинуть или задержать чужую транзакцию оно не умеет. Правила сети не меняются, остальные валидаторы принимают такие блоки как обычные. Весь код в файле [axm-node-backrun-lane.patch](https://raw.githubusercontent.com/marselzaripov1988/verifiable-inference/macintosh-lstb-node/docs/macintosh-lstb/axm-node-backrun-lane.patch), его можно прочитать до установки.

**Простой.** Готовьте всё заранее, узел останавливается только на шаге 5. На тестовой сети перезапуск стоил двух блоков. Запас около 4,5 минуты: если пропустить больше 50 блоков из 100, сеть отключит валидатор на 10 минут, и его придётся возвращать командой unjail.

**Главное правило.** Не запускайте второй узел с тем же `priv_validator_key.json`, даже для проверки. Файл `data/priv_validator_state.json` не трогайте и не восстанавливайте из копии.

## 1. Проверить, что стоит сейчас

```
uname -m
ldd --version | head -1
axmd version --long | grep -E '^(version|commit|go)'
axmd q wasm libwasmvm-version
```

Должно быть: `x86_64`, commit `e23133463d2cef2917060c0503fb64e52213af2e`, libwasmvm `2.3.7`. Если что-то отличается, остановитесь и пришлите нам вывод.

## 2. Собрать программу

Нужны git и Docker. Лучше собирать на другой машине: сборка нагружает процессор и память. Первая команда скачивает патч, вторая сверяет его.

```
curl -fLO https://raw.githubusercontent.com/marselzaripov1988/verifiable-inference/macintosh-lstb-node/docs/macintosh-lstb/axm-node-backrun-lane.patch
echo "120d15a8fb3fc960b654e4547679b87b9a96a09bd0044c0b375182e73c5caf98  axm-node-backrun-lane.patch" | sha256sum -c
git clone --depth 1 --branch v2.3.0 https://github.com/axiome-pro/axm-node.git
cd axm-node
git -c user.name=node -c user.email=node@localhost am ../axm-node-backrun-lane.patch
```

Дальше одна из двух команд, по версии glibc из шага 1.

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

Готовый файл: `builds/linux_amd64/axmd` или `builds/linux_amd64-glibc2.31/axmd`. Скопируйте его на сервер валидатора как `/root/axmd-lane` и проверьте:

```
chmod +x /root/axmd-lane
/root/axmd-lane version                    # начинается с v2.3.0-1-g
/root/axmd-lane q wasm libwasmvm-version   # 2.3.7
```

## 3. Подготовить настройки

Узел пока работает. Команды создают отдельный файл с настройками и случайным токеном:

```
umask 077
cat > /root/backrun.toml <<EOF

[backrun]
enabled = true
listen = "127.0.0.1:26680"
token = "$(openssl rand -hex 32)"
allowed-signers = ["axm1j25h7ee8xzh2xjfstlwe0v75eaqyg2znjj82zk"]
EOF
```

`listen` оставьте на 127.0.0.1, порт 26680 наружу не открывайте.

## 4. Проверить настройки, не трогая узел

С ошибкой в этом разделе узел не запустится, поэтому проверяем его в пустой временной папке. Рабочий ключ здесь не участвует.

```
/root/axmd-lane init check --home /tmp/axm-check --chain-id check >/dev/null 2>&1
cat /root/backrun.toml >> /tmp/axm-check/config/app.toml
/root/axmd-lane export --home /tmp/axm-check 2>&1 | grep backrun || echo "настройки в порядке"
rm -rf /tmp/axm-check
```

Нужен ответ «настройки в порядке». Если вместо него строка со словом backrun, в ней написано, что исправить.

## 5. Заменить программу и перезапустить

Команды для systemd. В первых трёх строках поставьте свои значения:

```
SERVICE=axmd
BIN=$(which axmd)
NODE_HOME=/root/.axmd

cp -p "$BIN" /root/axmd-stock
cp -p "$NODE_HOME/config/app.toml" /root/app.toml.before
grep -n '^\[backrun\]' "$NODE_HOME/config/app.toml"   # должно быть пусто

systemctl stop $SERVICE
cat /root/backrun.toml >> "$NODE_HOME/config/app.toml"
chmod 600 "$NODE_HOME/config/app.toml"
chown --reference=/root/app.toml.before "$NODE_HOME/config/app.toml"
install -m 755 /root/axmd-lane "$BIN"
systemctl start $SERVICE
```

- **cosmovisor:** `BIN` — это файл `cosmovisor/current/bin/axmd` в папке узла.
- **Docker или другой запуск:** не подбирайте наугад, напишите нам, как запускается узел.

## 6. Проверить

```
axmd status | jq '.sync_info | {latest_block_height, catching_up}'
journalctl -u $SERVICE -n 300 --no-pager | grep -i backrun
TOKEN=$(grep '^token' /root/backrun.toml | cut -d'"' -f2)
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:26680/status
```

- Высота растёт, `catching_up` равно `false`.
- В журнале есть `the lane listens`.
- Последняя команда отвечает вроде `{"height":…,"inserted":0,"proposals":0,"waiting":0}`.
- В обозревателе валидатор активен и подписывает новые блоки.

Ноль в `inserted` — это нормально: пока бот не подключён, дополнение ничего не делает.

## 7. Открыть боту закрытый канал

Боту нужен только порт 26680, через SSH. Заводим пользователя без командной строки. Открытый ключ бота уже подставлен:

```
useradd -r -m -d /home/axm-lane -s /usr/sbin/nologin axm-lane
install -d -m 700 -o axm-lane -g axm-lane /home/axm-lane/.ssh
echo 'restrict,port-forwarding,permitopen="127.0.0.1:26680" ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINPGSxBMvpSG5j4RQunf8A4eR2peM6B3XG5USR+NQubE axm-lane-bot' > /home/axm-lane/.ssh/authorized_keys
chown axm-lane: /home/axm-lane/.ssh/authorized_keys
chmod 600 /home/axm-lane/.ssh/authorized_keys
```

С этим ключом нельзя выполнять команды на сервере и нельзя попасть на другие порты. Если в `sshd_config` есть `AllowUsers` или `AllowTcpForwarding no`, разрешите проброс для `axm-lane`.

## 8. Что прислать нам

- вывод команд из шагов 1 и 6;
- адрес сервера, порт SSH и вывод `ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub` (по этому отпечатку бот узнает ваш сервер);
- токен из `/root/backrun.toml`, личным сообщением, не в общий чат.

Токен не даёт доступа к серверу или деньгам: без ключа канала он бесполезен, а узел принимает только транзакции, подписанные нашим адресом.

## Как вернуть всё назад

```
systemctl stop $SERVICE
install -m 755 /root/axmd-stock "$BIN"
cp -p /root/app.toml.before "$NODE_HOME/config/app.toml"
systemctl start $SERVICE
```

Данные узла дополнение не меняет. Чтобы закрыть доступ боту: `userdel -r axm-lane`.

При следующем обновлении сети ставьте обычную новую версию axmd и напишите нам: дополнение под неё нужно собрать заново.
