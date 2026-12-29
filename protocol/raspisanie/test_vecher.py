"""Проверки того, что в vecher.py решается без сети и без vast.ai."""

import json
import os
import tempfile
import unittest
from pathlib import Path
from subprocess import CompletedProcess, TimeoutExpired
from unittest.mock import patch

import vecher

KEY = "ab" * 32


class RelayNetwork(unittest.TestCase):
    def test_ssh_without_bundle_port(self):
        inst = {"ssh_host": "ssh.example.org", "ssh_port": 34567}
        self.assertEqual(vecher.addr(inst, True), ("ssh.example.org", 34567, None))
        self.assertIsNone(vecher.addr(inst))

    def test_launch_sets_both_addresses(self):
        url = "https://example.org/relay"
        cmd = vecher.launch_cmd({"contract": "registry", "relay_url": url}, url)
        self.assertIn("ENDPOINT=" + url, cmd)
        self.assertIn("RELAY_URL=" + url, cmd)

    def test_worker_link_waits_for_forwarded_chain_and_runs_under_systemd(self):
        status = json.dumps({"result": {"node_info": {"network": "axiome-3"},
                                       "sync_info": {"catching_up": False}}})
        with patch.object(vecher.subprocess, "run", return_value=CompletedProcess([], 0)) as run, \
             patch.object(vecher, "ssh", side_effect=[(7, "connection refused"), (0, status)]) as remote, \
             patch.object(vecher.time, "sleep"):
            self.assertTrue(vecher.start_worker_link(72, "worker.example.org", 2222))
        command = run.call_args.args[0]
        self.assertIn("--property=Restart=always", command)
        self.assertIn("vi-gpu-axiome-72.service", command)
        self.assertIn("127.0.0.1:31317:127.0.0.1:1317", command)
        self.assertIn("127.0.0.1:31657:127.0.0.1:26657", command)
        self.assertIn("31317", remote.call_args.args[2])
        self.assertIn("31657", remote.call_args.args[2])

    def test_worker_link_rejects_other_chain(self):
        # После 9 декабря узел axiome-1 остаётся архивным: связь с ним не годится.
        status = json.dumps({"result": {"node_info": {"network": "axiome-1"},
                                       "sync_info": {"catching_up": False}}})
        with patch.object(vecher.subprocess, "run", return_value=CompletedProcess([], 0)), \
             patch.object(vecher, "ssh", return_value=(0, status)), \
             patch.object(vecher.time, "sleep"):
            self.assertFalse(vecher.start_worker_link(72, "worker.example.org", 2222))

    def test_gas_prices_from_conf(self):
        cmd = vecher.launch_cmd({"contract": "axm1x", "gas_prices": "0.05uaxm"},
                                "http://1.2.3.4:1")
        self.assertIn("GAS_PRICES=0.05uaxm", cmd)
        self.assertNotIn("GAS_PRICES", vecher.launch_cmd({"contract": "axm1x"},
                                                         "http://1.2.3.4:1"))

    def test_chain_id_from_conf(self):
        conf = {"contract": "axm1x", "chain_id": "axiome-2"}
        self.assertIn("CHAIN_ID=axiome-2", vecher.launch_cmd(conf, "http://1.2.3.4:1"))
        self.assertIn("CHAIN_ID=axiome-3", vecher.launch_cmd({"contract": "axm1x"},
                                                             "http://1.2.3.4:1"))
        sh = vecher.CONF_SH.format(contract="axm1x", rpc="https://r", chain_id="axiome-2")
        self.assertIn("--chain-id axiome-2", sh)
        self.assertNotIn("axiome-1", sh)

    def test_failed_probe_stops_worker_link(self):
        with patch.object(vecher.subprocess, "run", return_value=CompletedProcess([], 0)) as run, \
             patch.object(vecher, "ssh", return_value=(7, "connection refused")), \
             patch.object(vecher.time, "sleep"):
            self.assertFalse(vecher.start_worker_link(72, "worker.example.org", 2222))
        self.assertEqual(run.call_args.args[0], ["systemctl", "stop", "vi-gpu-axiome-72.service"])


class KeyHex(unittest.TestCase):
    def file(self, data):
        f = tempfile.NamedTemporaryFile(delete=False)
        f.write(data)
        f.close()
        self.addCleanup(os.unlink, f.name)
        return f.name

    def test_plain(self):
        self.assertEqual(vecher.key_hex(self.file(KEY.encode())), KEY)

    def test_windows_bom_crlf(self):
        self.assertEqual(vecher.key_hex(self.file(b"\xef\xbb\xbf" + KEY.encode() + b"\r\n")), KEY)

    def test_utf16(self):
        self.assertEqual(vecher.key_hex(self.file(KEY.encode("utf-16"))), KEY)

    def test_key_file_lines(self):
        data = ("address=axm1abcdef\npubkey_hex=02" + "cd" * 32 +
                "\nprivkey_hex=" + KEY + "\n").encode()
        self.assertEqual(vecher.key_hex(self.file(data)), KEY)

    def test_wrong_length_refused(self):
        with self.assertRaises(RuntimeError):
            vecher.key_hex(self.file(KEY[:-2].encode()))
        # лишний hex — тоже отказ, а не обрезка
        with self.assertRaises(RuntimeError):
            vecher.key_hex(self.file(("node1 " + KEY).encode()))


class Instance(unittest.TestCase):
    INST = {"public_ipaddr": "1.2.3.4 ",
            "ports": {"22/tcp": [{"HostIp": "0.0.0.0", "HostPort": "40022"}],
                      "8081/tcp": [{"HostIp": "0.0.0.0", "HostPort": "40081"}]}}

    def test_addr(self):
        self.assertEqual(vecher.addr(self.INST), ("1.2.3.4", 40022, 40081))

    def test_addr_without_bundle_port(self):
        inst = {**self.INST, "ports": {"22/tcp": self.INST["ports"]["22/tcp"]}}
        self.assertIsNone(vecher.addr(inst))

    def test_addr_stopped(self):
        self.assertIsNone(vecher.addr({"public_ipaddr": "1.2.3.4", "ports": None}))

    def test_stale_image(self):
        conf = {"image": "ghcr.io/x/node@sha256:new"}
        self.assertEqual(vecher.stale_image({"image_uuid": "ghcr.io/x/node@sha256:old"}, conf),
                         "ghcr.io/x/node@sha256:old")
        self.assertIsNone(vecher.stale_image({"image_uuid": "ghcr.io/x/node@sha256:new"}, conf))
        # поле не пришло — машину не губим из-за неизвестности
        self.assertIsNone(vecher.stale_image({}, conf))


class Offers(unittest.TestCase):
    OFFERS = [{"id": 1, "machine_id": 10, "dph_total": 0.30},
              {"id": 2, "machine_id": 11, "dph_total": 0.40},
              {"id": 3, "machine_id": 12, "dph_total": 0.70}]

    CONF = {"max_dph": 0.6, "disk": 60}

    def test_download_price_counts(self):
        # Настоящие цены: дешёвая карта с дорогим трафиком проигрывает.
        cheap = {"id": 1, "machine_id": 1, "dph_total": 0.31,
                 "dph_base": 0.3067, "storage_cost": 0.2,
                 "inet_down_cost": 0.039}
        far = {"id": 2, "machine_id": 2, "dph_total": 0.45,
               "dph_base": 0.4486, "storage_cost": 0.2,
               "inet_down_cost": 0.0026}
        self.assertEqual(vecher.pick_offer([cheap, far], self.CONF, set(),
                                           set())["id"], 2)

    def test_cheapest(self):
        self.assertEqual(vecher.pick_offer(self.OFFERS, self.CONF, set(), set())["id"], 1)

    def test_skips_used_machine_and_tried_offer(self):
        self.assertEqual(vecher.pick_offer(self.OFFERS, self.CONF, {10}, set())["id"], 2)
        self.assertEqual(vecher.pick_offer(self.OFFERS, self.CONF, set(), {1})["id"], 2)

    def test_price_cap(self):
        self.assertIsNone(vecher.pick_offer(self.OFFERS, self.CONF, {10, 11}, set()))


class FakeVast:
    """vast.ai в памяти: `reply` — что ответить на create, `born` —
    появилась ли при этом машина."""

    def __init__(self, reply, born, stuck=False, hang=False):
        self.reply, self.born, self.stuck = reply, born, stuck
        self.hang = hang
        self.live, self.args = {7: {"id": 7, "label": "чужая"}}, None

    def vast(self, conf, *a, timeout=120):
        if a[:2] == ("destroy", "instance"):
            if self.hang:
                raise TimeoutExpired("vastai", timeout)
            if not self.stuck:
                self.live.pop(a[2], None)
            return 0, "ok"
        if a[:2] == ("show", "instances"):
            return 0, json.dumps(list(self.live.values())) + "\nDEPRECATED"
        if a[:2] == ("show", "instance"):
            return 0, json.dumps(self.live.get(a[2]))
        if a[0] == "search":
            return 0, json.dumps([{
                "id": 1, "machine_id": 5, "dph_total": 0.4, "dph_base": 0.39,
                "storage_cost": 0.2, "inet_down_cost": 0.026}])
        self.args = a
        if self.born:
            self.live[55] = {"id": 55, "label": a[a.index("--label") + 1]}
        return 0, self.reply


class Rent(unittest.TestCase):
    CONF = {"max_dph": 0.6, "disk": 60, "offer_query": "", "image": "i"}
    SECRET = "ab12" * 16
    REFUSED = json.dumps({"instance_api_key": SECRET, "new_contract": 55,
                          "success": False})

    def rent(self, fake):
        log, told = [], []
        with tempfile.TemporaryDirectory() as d, patch.multiple(
                vecher, HOME=Path(d), vast=fake.vast,
                log=lambda n, m: log.append(m),
                notify=lambda c, t: told.append(t)), \
                patch.object(vecher.time, "sleep"):
            got = vecher.rent(self.CONF, "node1", set(), set())
            return got, vecher.load_state(), "\n".join(log), told

    def test_refusal_with_a_machine_is_destroyed(self):
        fake = FakeVast(self.REFUSED, True)
        got, st, log, told = self.rent(fake)
        self.assertIsNone(got)
        self.assertEqual((set(fake.live), st, told), ({7}, {}, []))
        self.assertNotIn(self.SECRET, log)
        self.assertIn("--cancel-unavail", fake.args)

    def test_machine_is_found_when_the_answer_is_lost(self):
        fake = FakeVast("не JSON " + self.REFUSED, True)
        got, _, log, _ = self.rent(fake)
        self.assertIsNone(got)
        self.assertEqual(set(fake.live), {7})
        self.assertNotIn(self.SECRET, log)

    def test_hanging_destroy_does_not_break_the_start(self):
        got, _, _, told = self.rent(FakeVast(self.REFUSED, True, hang=True))
        self.assertIsNone(got)
        self.assertEqual(len(told), 1)

    def test_admin_hears_about_a_machine_that_stays(self):
        told = self.rent(FakeVast(self.REFUSED, True, stuck=True))[3]
        self.assertEqual(len(told), 1)
        self.assertIn("55", told[0])

    def test_success_keeps_the_price(self):
        fake = FakeVast('{"success": true, "new_contract": 55}', True)
        got, st, _, _ = self.rent(fake)
        self.assertEqual((got, set(fake.live)), (55, {7, 55}))
        # Счёт за 29.12.2026: скачивание 14,5 ГБ по 0,026 — 0,378 $.
        self.assertAlmostEqual(st["node1"]["price"]["download"], 0.377)
        self.assertAlmostEqual(st["node1"]["price"]["disk"], 1 / 60)

    def test_sweep_spares_known_and_foreign_machines(self):
        fake = FakeVast("", False)
        ours = vecher.our_label() + "node1-1"
        for i, label in ((8, ours), (9, ours),
                         (10, "vi-node-00000000-node1-1")):  # другая папка
            fake.live[i] = {"id": i, "label": label}
        for hang in (True, False):
            fake.hang = hang
            with patch.multiple(vecher, vast=fake.vast,
                                log=lambda n, m: None, load_state=lambda: {
                                    "node1": {"instance": 8}}):
                vecher.sweep({})
        self.assertEqual(set(fake.live), {7, 8, 10})

    def test_label_belongs_to_the_folder(self):
        with patch.object(vecher, "HOME", Path("/opt/other")):
            other = vecher.our_label()
        self.assertNotEqual(other, vecher.our_label())


class Unfinished(unittest.TestCase):
    def test_states(self):
        jobs = [
            {"job_id": 1, "job": {"state": "settled", "paid": True}},
            {"job_id": 2, "job": {"state": "claimed", "paid": False}},
            {"job_id": 3, "job": {"state": "answered", "paid": False}},
            {"job_id": 4, "job": {"state": "answered", "paid": True}},
            {"job_id": 5, "job": {"state": "open", "paid": False}},
        ]
        self.assertEqual(vecher.unfinished(jobs), [2, 3])


class Launch(unittest.TestCase):
    def test_key_not_in_command(self):
        conf = {"contract": "axm1x"}
        cmd = vecher.launch_cmd(conf, "http://1.2.3.4:40081")
        self.assertIn("read -r KEY_HEX", cmd)
        self.assertIn("ENDPOINT=http://1.2.3.4:40081", cmd)
        self.assertNotIn(KEY, cmd)

    def test_pgrep_patterns_do_not_match_own_shell(self):
        # шаблон «[l]oop.py» не должен встречаться буквально как «loop.py»
        for cmd in (vecher.RUNNING, vecher.WIPE):
            self.assertNotIn("'loop.py", cmd)


class State(unittest.TestCase):
    def test_save_and_clear(self):
        d = tempfile.mkdtemp()
        old = vecher.HOME
        vecher.HOME = Path(d)
        try:
            vecher.save_instance("node1", 123)
            vecher.save_instance("node2", 456)
            vecher.save_instance("node1", None)
            self.assertEqual(json.loads((Path(d) / "state.json").read_text()),
                             {"node2": {"instance": 456}})
        finally:
            vecher.HOME = old


class ConfScript(unittest.TestCase):
    def test_formats(self):
        sh = vecher.CONF_SH.format(contract="axm1p", rpc="https://r", chain_id="axiome-1")
        self.assertIn("C=axm1p;", sh)
        self.assertIn('{"config":{}}', sh)
        self.assertIn("ref_version", sh)


class StakeScript(unittest.TestCase):
    def test_formats(self):
        sh = vecher.STAKE_SH.format(contract="axm1t", bartr="axm1b", rpc="https://r", amount=300000, chain_id="axiome-1")
        self.assertIn('{"deposit_stake":{}}', sh)
        self.assertIn('\\"amount\\":\\"300000\\"', sh)


class SshRefused(unittest.TestCase):
    """Машину, к которой не пускает ssh, уничтожают и берут другую."""

    def run_up(self, ssh_ok, rent_tries=3, empty_searches=0):
        from unittest import mock
        conf = {"rent_tries": rent_tries, "rent_wait_min": 1}
        rented, destroyed = [], []
        empty = [empty_searches]

        def rent(conf, name, avoid, tried):
            if empty[0]:
                empty[0] -= 1
                return None
            rented.append(100 + len(rented))
            return rented[-1]

        def running(conf, name, inst_id, minutes):
            return {"id": inst_id, "machine_id": inst_id}

        with mock.patch.multiple(
                vecher,
                key_hex=lambda path: KEY,
                load_state=lambda: {},
                save_instance=lambda name, inst_id: None,
                rent=rent,
                wait_running=running,
                addr=lambda inst, relay=False: ("1.2.3.%d" % inst["id"], 22, 8081),
                wait_ssh=lambda ip, port: ip in ssh_ok,
                destroy=lambda conf, name, inst_id: destroyed.append(inst_id),
                ssh=lambda *a, **k: (0, "да")),              mock.patch.object(vecher, "RENT_RETRY_PAUSE", 0):
            results = {}
            vecher.node_up(conf, {"name": "node1", "key": "k"}, set(), set(), results)
        return results["node1"], rented, destroyed

    def test_second_machine_used(self):
        ok, rented, destroyed = self.run_up({"1.2.3.101"})
        self.assertTrue(ok)
        self.assertEqual(rented, [100, 101])
        self.assertEqual(destroyed, [100])

    def test_gives_up_after_tries(self):
        ok, rented, destroyed = self.run_up(set(), rent_tries=2)
        self.assertFalse(ok)
        self.assertEqual(rented, [100, 101])
        self.assertEqual(destroyed, [100, 101])


    def test_empty_search_retried(self):
        ok, rented, destroyed = self.run_up({"1.2.3.100"}, empty_searches=1)
        self.assertTrue(ok)
        self.assertEqual(rented, [100])

    def test_empty_search_counts_as_try(self):
        ok, rented, destroyed = self.run_up(set(), rent_tries=2, empty_searches=5)
        self.assertFalse(ok)
        self.assertEqual(rented, [])


class LaunchFailed(unittest.TestCase):
    """Машину, на которой узел не завёлся, не держат: ключ стирают,
    машину уничтожают, хост запоминают плохим и берут другую."""

    def run_up(self, fails, rent_tries=3):
        from unittest import mock
        conf = {"rent_tries": rent_tries, "rent_wait_min": 1}
        rented, destroyed, bad, wiped = [], [], [], []
        left = [fails]

        def rent(conf, name, avoid, tried):
            rented.append(100 + len(rented))
            return rented[-1]

        def ssh(ip, port, cmd, stdin=None, timeout=120):
            if cmd == vecher.WIPE:
                wiped.append(ip)
                return 0, "ключ-стёрт"
            if cmd == vecher.RUNNING:
                return 0, "нет"
            return 0, "запущено"

        def launch_wait(conf, ip, p22):
            if left[0]:
                left[0] -= 1
                return "ОТКАЗ: сервер не поднялся за 10 минут"
            return None

        with mock.patch.multiple(
                vecher,
                key_hex=lambda path: KEY,
                load_state=lambda: {},
                save_instance=lambda name, inst_id: None,
                rent=rent,
                wait_running=lambda c, n, i, m: {"id": i, "machine_id": i},
                addr=lambda inst, relay=False: ("1.2.3.%d" % inst["id"], 22, 8081),
                wait_ssh=lambda ip, port: True,
                destroy=lambda conf, name, inst_id: destroyed.append(inst_id),
                ssh=ssh,
                launch_cmd=lambda conf, endpoint: "start",
                launch_wait=launch_wait,
                ensure_conformance=lambda *a: True,
                mark_bad=lambda mid, why, now=None: bad.append(mid)):
            results = {}
            vecher.node_up(conf, {"name": "node1", "key": "k"}, set(), set(), results)
        return results["node1"], rented, destroyed, bad, wiped

    def test_failed_machine_replaced(self):
        ok, rented, destroyed, bad, wiped = self.run_up(fails=1)
        self.assertTrue(ok)
        self.assertEqual(rented, [100, 101])
        self.assertEqual(destroyed, [100])
        self.assertEqual(bad, [100])
        self.assertEqual(wiped, ["1.2.3.100"])

    def test_gives_up_after_tries(self):
        ok, rented, destroyed, bad, wiped = self.run_up(fails=5, rent_tries=2)
        self.assertFalse(ok)
        self.assertEqual(rented, [100, 101])
        self.assertEqual(destroyed, [100, 101])

    def test_bad_machines_remembered_and_expire(self):
        import tempfile
        from pathlib import Path
        old = vecher.HOME
        with tempfile.TemporaryDirectory() as d:
            vecher.HOME = Path(d)
            try:
                vecher.mark_bad(57, "ОТКАЗ: сервер не поднялся", now=1000)
                self.assertIn(57, vecher.bad_machines(now=1000 + 86400))
                self.assertNotIn(57, vecher.bad_machines(
                    now=1000 + (vecher.BAD_DAYS + 1) * 86400))
                vecher.mark_bad(None, "x", now=1000)   # без хоста — не падает
            finally:
                vecher.HOME = old


class ConfScript(unittest.TestCase):
    def test_bash_syntax(self):
        import shutil, subprocess
        sh = vecher.CONF_SH.format(contract="axm1x", rpc="https://rpc", chain_id="axiome-1")
        self.assertEqual(sh.count("echo \"проба в цепочке\""), 2)
        bash = shutil.which("bash")
        if bash:
            r = subprocess.run([bash, "-n"], input=sh, text=True, capture_output=True)
            self.assertEqual(r.returncode, 0, r.stderr)


class Down(unittest.TestCase):
    """После часа работы машина уничтожается, а не останавливается:
    за диск остановленной vast.ai берёт деньги круглые сутки."""

    def test_destroyed_and_forgotten(self):
        from unittest import mock
        calls, saved, destroyed = [], [], []
        with mock.patch.multiple(
                vecher,
                load_state=lambda: {"node1": {"instance": 7}},
                show=lambda conf, i: {"actual_status": "running"},
                addr=lambda inst, relay=False: ("1.2.3.4", 22, 8081),
                ssh=lambda *a, **k: (0, "ключ стёрт"),
                vast=lambda conf, *a, **k: calls.append(a) or (0, ""),
                destroy=lambda conf, name, i: destroyed.append(i),
                save_instance=lambda name, i: saved.append((name, i))):
            vecher.node_down({}, {"name": "node1"})
        self.assertEqual(destroyed, [7])
        self.assertEqual(saved, [("node1", None)])
        self.assertFalse([a for a in calls if "stop" in a], "stop не вызывается")


class Balance(unittest.TestCase):
    def conf(self, tmp, env="TG_TOKEN=t\nADMINS=11, 22\n"):
        p = Path(tmp) / "env"
        p.write_text(env, encoding="utf-8")
        return {"balance_alert": 5.0, "evening_cost": 2.5, "tg_env": str(p)}

    def run_check(self, user, env="TG_TOKEN=t\nADMINS=11, 22\n"):
        from unittest import mock
        sent = []
        with tempfile.TemporaryDirectory() as tmp, mock.patch.multiple(
                vecher, vast_json=lambda conf, *a: user,
                notify=lambda conf, text: sent.append(text) or True):
            conf = self.conf(tmp, env)
            return vecher.check_balance(conf), sent, conf

    def test_debt_counts(self):
        left, sent, _ = self.run_check({"credit": 0, "balance": -2.76})
        self.assertAlmostEqual(left, -2.76)
        self.assertEqual(len(sent), 1)
        self.assertIn("не поднимет", sent[0])

    def test_low_warns_with_nights(self):
        left, sent, _ = self.run_check({"credit": 4.0, "balance": 0})
        self.assertIn("1 вечер", sent[0])

    def test_enough_is_silent(self):
        left, sent, _ = self.run_check({"credit": 20.0, "balance": 0})
        self.assertEqual((left, sent), (20.0, []))

    def test_up_refuses_without_money(self):
        from unittest import mock
        with mock.patch.multiple(vecher, check_balance=lambda conf: -1.0,
                                 node_up=lambda *a: self.fail("аренда без денег")):
            self.assertEqual(vecher.cmd_up({"nodes": [{"name": "node1"}]}), 1)

    def test_tg_conf(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = self.conf(tmp, "# x\nTG_TOKEN=abc\nADMINS=11,-22\nOTHER=1\n")
            self.assertEqual(vecher.tg_conf(conf), ("abc", [11, -22]))
            conf["tg_env"] = str(Path(tmp) / "нет")
            self.assertEqual(vecher.tg_conf(conf), (None, []))


if __name__ == "__main__":
    unittest.main()
