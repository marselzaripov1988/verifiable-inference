#!/usr/bin/env python3
"""Доставка текста вне цепочки — и сверка его С цепочкой.

В цепочке лежат только хэши: `prompt_hash` у задания и `answer_hash` со
`logprobs_hash` после сдачи. Сами тексты ходят мимо неё, и это
осознанный выбор — вектор на ответ это ~120 чисел, а запрос с ответом
могут быть любой длины.

Отсюда главное свойство, на котором всё держится: **доставка не требует
доверия**. Подмена ловится сверкой с хэшем из задания, поэтому брать
текст можно откуда угодно — из каталога, у соседа, у самого
исполнителя, — и пробовать можно всех подряд. Если бы доставке
приходилось доверять, протокол нуждался бы в доверенном складе, а это
ровно то, от чего он уходит.

Вынесено в свой модуль затем, что этим пользуются ОБЕ стороны:
`loop.py` — узел, которому нужны запрос и чужая связка, и `client.py` —
заказчик, которому нужен свой ответ. Разойдись у них сверка, одна из
сторон считала бы верным то, что другая отвергает.
"""

import json
import hashlib
import os
import re
import urllib.parse
import urllib.request

import chain
import sign

#: Ключ, которым подписываются запросы по http(s). Раздающая сторона
#: отдаёт текст только участникам задания (см. sign.py), поэтому без
#: подписи узел и заказчик получили бы 401. Задаётся `set_sign_key` либо
#: файлом из VI_SIGN_KEY_FILE — так подписывает и `client.py`.
_SIGN_KEY = None
MAX_BUNDLE_BYTES = 4 * 1024 * 1024


def relay_origin(url):
    parts = urllib.parse.urlsplit(url)
    if (parts.scheme != "https" or not parts.hostname or parts.username
            or parts.password or not re.fullmatch(r"(?:/[A-Za-z0-9_-]+)*/?", parts.path)
            or parts.query or parts.fragment):
        raise ValueError("ретранслятору нужен публичный HTTPS-адрес")
    return url.rstrip("/")


def publish_bundle(origin, job_id, path, timeout=15):
    key = _sign_key()
    if key is None:
        raise ValueError("для публикации связки нужен ключ подписи")
    with open(path, "rb") as file:
        body = file.read(MAX_BUNDLE_BYTES + 1)
    if not body or len(body) > MAX_BUNDLE_BYTES:
        raise ValueError("недопустимый размер связки")
    digest = hashlib.sha256(body).hexdigest()
    url = f"{origin}/upload/{int(job_id)}/{digest}"
    headers = sign.headers_for(key, url)
    headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method="PUT")
    with urllib.request.urlopen(req, timeout=timeout) as response:
        if response.status != 204 or response.headers.get("X-VI-Bundle") != digest:
            raise OSError("ретранслятор не подтвердил запись связки")


def set_sign_key(priv):
    global _SIGN_KEY
    _SIGN_KEY = priv


def _sign_key():
    global _SIGN_KEY
    if _SIGN_KEY is None and os.environ.get("VI_SIGN_KEY_FILE"):
        _SIGN_KEY = sign.load_key(os.environ["VI_SIGN_KEY_FILE"])
    return _SIGN_KEY


def read_source(src, name, timeout=30):
    """Один источник: каталог на диске либо http(s)-адрес."""
    if src.startswith(("http://", "https://")):
        url = f"{src.rstrip('/')}/{name}"
        headers = {"User-Agent": "verifiable-inference/0.1"}
        key = _sign_key()
        if key is not None:
            headers.update(sign.headers_for(key, url))
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
            if r.headers.get(sign.H_SEALED) == "1":
                # Шифр ключом подписи: вскрыть может только тот, кто
                # спросил. Метка не сошлась — это подмена, а не текст.
                if key is None:
                    raise sign.SealError("ответ зашифрован, а ключа нет")
                data = sign.open_sealed(key, data)
            return data.decode("utf-8")
    with open(os.path.join(src, name), encoding="utf-8") as f:
        return f.read()


def sources_with(first, rest):
    """Адрес ИЗ ЦЕПОЧКИ первым, свои источники за ним.

    Первым он не потому, что ему доверяют, — доверия нет ни к одному
    источнику, всё решает сверка с хэшем. Первым он потому, что его
    назвала сторона, которая обязалась отдавать: заказчик у задания,
    исполнитель у связки. Там вероятнее всего и лежит.

    Свои источники остаются ЗА ним, а не вместо: адрес в цепочке может
    молчать (машина переехала, порт закрыт), и тогда сосед или зеркало
    спасают задание. Повторы убираются — один источник дважды значил бы
    двойной запрос и двойную строку в причинах отказа.
    """
    out = []
    for s in (first,) + tuple(rest):
        if s and s not in out:
            out.append(s)
    return tuple(out)


def fetch_verified(sources, names, check, timeout=30):
    """Взять один из `names` из любого источника и проверить ПО ЦЕПОЧКЕ.

    Возвращает (данные, откуда, причины отказов). Данные None — ни один
    источник не дал того, что сходится с цепочкой; причины перечислены
    все, потому что «не найдено» и «найдено, но не то» требуют от
    человека разного.

    Имён несколько по делу. Номер заданию присваивает контракт, то есть
    заказчик узнаёт его ТОЛЬКО ПОСЛЕ отправки, а запрос надо выложить до
    того — иначе между объявлением и выкладкой задание берут, и работать
    исполнителю нечем. Поэтому запрос лежит под именем своего хэша, а
    `<номер>.txt` остаётся как второе имя. Выбор имени ничего не решает:
    решает сверка с хэшем из задания.

    Порядок источников — порядок предпочтения, но доверия нет ни к
    одному.
    """
    if isinstance(names, str):
        names = (names,)
    why = []
    for src in sources:
        for name in names:
            try:
                raw = read_source(src, name, timeout)
            except Exception as e:
                why.append(f"{src}/{name}: не прочитано: {e}")
                continue
            bad = check(raw)
            if bad:
                why.append(f"{src}/{name}: {bad}")
                continue
            return raw, f"{src}/{name}", why
    return None, None, why


def prompt_check(job):
    """Проверка запроса: его хэш обязан совпасть с хэшем из задания.

    Хвостовой перевод строки пробуется ОТДЕЛЬНО, и это не догадка:
    решает хэш из цепочки, а не мы. Нужно затем, что редактор и `echo`
    добавляют его сами, и совпадающий по смыслу файл давал бы отказ.
    """
    def check(raw):
        want = job.get("prompt_hash")
        if not want:
            return "в задании нет хэша запроса: сверять нечем"
        if chain.text_hash(raw) == want:
            return None
        if raw.endswith("\n") and chain.text_hash(raw[:-1]) == want:
            return None
        return f"хэш запроса не тот: цепочка ждёт {want}"
    return check


def prompt_text(raw, job):
    """Тот из двух видов запроса, который сошёлся с цепочкой."""
    if chain.text_hash(raw) == job.get("prompt_hash"):
        return raw
    return raw[:-1]


def bundle_check(job):
    """Проверка связки: запрос И ответ обязаны сойтись с заданием."""
    def check(raw):
        try:
            b = json.loads(raw)
        except ValueError as e:
            return f"не разобрано как JSON: {e}"
        if not isinstance(b, dict) or "prompt" not in b or "answer" not in b:
            return "в связке нет запроса или ответа"
        bad = chain.job_problems(job, b["prompt"], b["answer"])
        return "; ".join(bad) if bad else None
    return check
