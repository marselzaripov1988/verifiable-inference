#!/usr/bin/env python3
"""Раздача своих связок — только участникам задания.

Прежде связки раздавал `python3 -m http.server`: `<номер>.json` с
вопросом и ответом отдавался любому, кто спросит, и хранился вечно.
Номера заданий идут подряд, так что перебором с узлов скачивались все
вопросы и ответы сети.

Теперь:

  * отдаётся только `<номер>.json` и `/` (ответ «жив» для проверок);
  * несуществующий файл — 404 ДО проверки подписи: так бот по-прежнему
    отличает живой сервер от снятой машины (`bot.reachable`);
  * без подписи — 401, не участнику задания — 403 (правило в sign.py);
  * связка закрытого задания хранится `--retain` секунд после ответа,
    чтобы опоздавший заказчик успел её забрать, и затем стирается —
    и при запросе, и обходом раз в `--sweep` секунд.

Запуск (его делает start.sh):
  python3 serve_bundles.py --dir БАНДЛЫ --port 8081 --rest … --contract …
"""

import argparse
import hashlib
import http.server
import json
import os
import re
import sys
import tempfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import chain  # noqa: E402
import delivery  # noqa: E402
import sign  # noqa: E402

NAME = re.compile(r"^/(\d+)\.json$")
UPLOAD = re.compile(r"/upload/([1-9]\d{0,19})/([a-f0-9]{64})")


def expired(job, retain, now):
    """Закрыто и ответ сдан дольше `retain` секунд назад."""
    if str(job.get("state", "")).lower() != "settled":
        return False
    at = job.get("answered_at") or job.get("claimed_at") or 0
    return now - int(at) > retain


def make_handler(directory, access, retain, now=time.time,
                 log=lambda s: print(s, file=sys.stderr), uploads=False, prefix=""):
    directory = os.path.abspath(directory)

    class H(http.server.BaseHTTPRequestHandler):
        def do_PUT(self):
            match = (UPLOAD.fullmatch(self.path.removeprefix(prefix))
                     if uploads and self.path.startswith(prefix + "/") else None)
            if not match:
                self.send_error(404)
                return
            job_id, digest = match.groups()
            try:
                who = sign.requester(self.headers, self.path, now(), access.hrp)
            except sign.Unsigned:
                self.send_error(401, "signature required")
                return
            except sign.BadSignature:
                self.send_error(403, "bad signature")
                return
            try:
                job = chain.job_or_none(access.rest, access.contract, int(job_id))
            except chain.ChainUnavailable:
                self.send_error(503, "chain unavailable")
                return
            if (not job or job.get("state") != "claimed"
                    or job.get("executor") not in access.identities(who)):
                self.send_error(403, "not the current executor")
                return
            sizes = self.headers.get_all("Content-Length") or []
            if (len(sizes) != 1 or not re.fullmatch(r"[0-9]{1,8}", sizes[0])
                    or self.headers.get("Transfer-Encoding")):
                self.send_error(400, "invalid content length")
                return
            size = int(sizes[0])
            if not 0 < size <= delivery.MAX_BUNDLE_BYTES:
                self.send_error(413)
                return
            self.connection.settimeout(15)
            try:
                body = self.rfile.read(size)
            except TimeoutError:
                self.send_error(408)
                return
            if len(body) != size or hashlib.sha256(body).hexdigest() != digest:
                self.send_error(400, "bundle digest mismatch")
                return
            try:
                bundle = json.loads(body.decode("utf-8"))
                if (not isinstance(bundle["prompt"], str)
                        or not isinstance(bundle["answer"], str)
                        or chain.text_hash(bundle["prompt"]) != job["prompt_hash"]
                        or chain.text_hash(bundle["answer"]) != bundle["answer_hash"]):
                    raise ValueError("invalid bundle")
            except (KeyError, TypeError, ValueError):
                self.send_error(400, "invalid bundle")
                return
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=directory, delete=False) as file:
                    temporary = file.name
                    file.write(body)
                os.replace(temporary, os.path.join(directory, f"{job_id}.json"))
            except OSError:
                if temporary:
                    try:
                        os.unlink(temporary)
                    except OSError:
                        pass
                self.send_error(503, "bundle storage unavailable")
                return
            self.send_response(204)
            self.send_header("X-VI-Bundle", digest)
            self.end_headers()

        def _send(self, code, body=b"", sealed=False):
            self.send_response(code)
            self.send_header("Content-Type",
                             "application/octet-stream" if sealed
                             else "text/plain; charset=utf-8")
            if sealed:
                self.send_header(sign.H_SEALED, "1")
                self.send_header("Cache-Control", "private, no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path in (prefix, prefix + "/"):
                self._send(200, b"")
                return
            m = (NAME.fullmatch(self.path.removeprefix(prefix))
                 if self.path.startswith(prefix + "/") else None)
            p = m and os.path.join(directory, f"{int(m.group(1))}.json")
            if not p or not os.path.isfile(p):
                self.send_error(404)
                return
            try:
                who = sign.requester(self.headers, self.path, now(),
                                     access.hrp)
            except sign.Unsigned:
                self.send_error(401, "signature required")
                return
            except sign.BadSignature as e:
                log(f"отказ {self.path}: {e}")
                self.send_error(403, "bad signature")
                return
            try:
                job = access.job(int(m.group(1)))
            except chain.ChainUnavailable:
                self.send_error(503, "chain unavailable")
                return
            if expired(job, retain, now()):
                try:
                    os.remove(p)
                except FileNotFoundError:
                    pass
                self.send_error(404)
                return
            try:
                allowed, why = access.may_read("bundle", job, who)
            except chain.ChainUnavailable:
                self.send_error(503, "chain unavailable")
                return
            if not allowed:
                log(f"отказ {self.path}: {why}")
                self.send_error(403, "not a job participant")
                return
            try:
                with open(p, "rb") as f:
                    body = f.read()
            except FileNotFoundError:
                self.send_error(404)
                return
            if uploads and delivery.bundle_check(job)(body.decode("utf-8")):
                self.send_error(404, "committed bundle unavailable")
                return
            # Ключ из запроса уже проверен подписью: шифр — для того, кто
            # спросил, и ни для кого больше.
            self._send(200, sign.seal(bytes.fromhex(self.headers[sign.H_KEY]),
                                      body), sealed=True)

        def log_message(self, *a):
            pass

    return H


def sweep(directory, access, retain, now=time.time):
    """Стереть связки закрытых заданий. Возвращает, сколько стёрто."""
    n = 0
    for name in os.listdir(directory):
        m = re.fullmatch(r"(\d+)\.json", name)
        if not m:
            continue
        try:
            job = access.chain.load_job(access.rest, access.contract,
                                        int(m.group(1)))
        except chain.ChainUnavailable:
            continue
        if expired(job, retain, now()):
            try:
                os.remove(os.path.join(directory, name))
                n += 1
            except FileNotFoundError:
                pass
    return n


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--dir", required=True)
    p.add_argument("--port", type=int, default=8081)
    p.add_argument("--bind", default="0.0.0.0")
    p.add_argument("--prefix", default="", help="путь ретранслятора на публичном сайте")
    p.add_argument("--uploads", action="store_true",
                   help="принимать подписанные публикации от исполнителей")
    p.add_argument("--rest", required=True)
    p.add_argument("--contract", required=True)
    p.add_argument("--agent-account", action="append", default=[],
                   help="доверенный контрактный аккаунт заказчика (повторяемый)")
    p.add_argument("--retain", type=int, default=86400,
                   help="сколько секунд держать связку закрытого задания")
    p.add_argument("--sweep", type=int, default=600,
                   help="как часто обходить каталог, секунды")
    a = p.parse_args()
    if a.prefix and not re.fullmatch(r"(?:/[A-Za-z0-9_-]+)+", a.prefix):
        p.error("--prefix должен начинаться с /, без завершающего /")
    os.makedirs(a.dir, exist_ok=True)
    access = sign.Access(a.rest, a.contract, chain, agent_accounts=a.agent_account)

    def loop():
        while True:
            try:
                n = sweep(a.dir, access, a.retain)
                if n:
                    print(f"стёрто связок закрытых заданий: {n}",
                          file=sys.stderr)
            except Exception as e:
                print(f"обход связок: {e}", file=sys.stderr)
            time.sleep(a.sweep)
    threading.Thread(target=loop, daemon=True).start()
    srv = http.server.ThreadingHTTPServer(
        (a.bind, a.port), make_handler(a.dir, access, a.retain, uploads=a.uploads,
                                      prefix=a.prefix))
    print(f"связки раздаются на :{a.port} только участникам заданий",
          file=sys.stderr)
    srv.serve_forever()


if __name__ == "__main__":
    main()
