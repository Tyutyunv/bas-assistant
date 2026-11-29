"""Тести захисту: запити в Пульті, перевірка коду, пробний запуск, схвалення, підключення, локальні правки.

Працюють лише на тимчасових налаштуваннях і тимчасових порожніх базах — копій користувача не торкаються.
Запуск:            python -X utf8 test_security.py
Лише без 1С:       set BAS_TEST_NO_1C=1
"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="bas-sec-"))
os.environ["BAS_ASSISTANT_HOME"] = str(TMP / "home")
os.environ["BAS_ASSISTANT_CONFIG"] = str(TMP / "data" / "config.json")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bas_bridge as b  # noqa: E402
import bas_config as bc  # noqa: E402
import bas_guard as g  # noqa: E402

V8 = bc.default_v8path({})
NO_1C = bool(os.environ.get("BAS_TEST_NO_1C")) or not V8
OPENED: list[str] = []
b._open_panel = lambda page="": OPENED.append(page) or True


def run(coro):
    return asyncio.run(coro)


def reset(bases=None, dbs=None, servers=None):
    shutil.rmtree(TMP / "data", ignore_errors=True)
    cfg = bc.new_config(TMP / "data")
    cfg["bases"], cfg["servers"] = bases or {}, servers or []
    path = TMP / "data" / "config.json"
    bc.save(cfg, path)
    bc.save_registry(cfg, path, {"databases": dbs or []})
    b._pending.clear()
    OPENED.clear()


def view(bid):
    cfg, path = bc.load()
    return bc.base_view(cfg, bc.load_registry(cfg, path), bid)


def edit(fn):
    with bc.locked():
        cfg, path = bc.load()
        reg = bc.load_registry(cfg, path)
        fn(cfg, reg)
        bc.save_registry(cfg, path, reg)
        bc.save(cfg, path)


def reqs(status=None):
    cfg, path = bc.load()
    return [r for r in bc.load_requests(cfg, path) if status in (None, r["status"])]


class Requests(unittest.TestCase):
    def setUp(self):
        reset()

    def test_card_shows_the_base_and_all_changes(self):
        run(b.settings_add_base("demo", {"type": "file", "path": r"D:\Copies\Demo", "config_access": "edit"}))
        r = reqs("pending")[0]
        self.assertEqual(r["after"]["path"], r"D:\Copies\Demo")
        self.assertFalse(r["before"]["copy"])
        self.assertEqual(set(r["raised"]), {"copy", "config_access"})

    def test_path_swap_cancels_request(self):
        run(b.settings_add_base("demo", {"type": "file", "path": r"D:\Copies\Demo"}))
        rid = reqs("pending")[0]["id"]
        res = run(b.settings_update_base("demo", {"path": r"D:\PROD\Work"}))
        self.assertEqual(res["cancelled_requests"], [rid])
        with self.assertRaises(bc.ConfigError):
            bc.resolve_request(rid, True)
        self.assertFalse(view("demo")["copy"])
        run(b.settings_update_base("demo", {"copy": True}))  # новий запит показує вже новий шлях
        self.assertEqual(reqs("pending")[0]["after"]["path"], r"D:\PROD\Work")

    def test_ref_swap_on_allowed_server_cancels_request(self):
        reset(servers=["127.0.0.1"])
        run(b.settings_add_base("srv", {"type": "server", "server": "127.0.0.1", "ref": "COPY"}))
        rid = reqs("pending")[0]["id"]
        run(b.settings_update_base("srv", {"ref": "PROD"}))
        with self.assertRaises(bc.ConfigError):
            bc.resolve_request(rid, True)
        self.assertFalse(view("srv")["copy"])

    def test_swap_outside_bridge_is_caught_on_approve(self):
        run(b.settings_add_base("demo", {"type": "file", "path": r"D:\Copies\Demo"}))
        rid = reqs("pending")[0]["id"]
        edit(lambda cfg, reg: reg["databases"][0].update(path=r"D:\PROD\Work"))
        with self.assertRaises(bc.ConfigError):
            bc.resolve_request(rid, True)
        self.assertFalse(view("demo")["copy"])

    def test_new_server_is_shown(self):
        run(b.settings_add_base("srv", {"type": "server", "server": "new-srv", "ref": "COPY"}))
        r = reqs("pending")[0]
        self.assertEqual((r["new_servers"], r["after"]["server"]), (["new-srv"], "new-srv"))

    def test_second_request_keeps_first(self):
        run(b.settings_add_base("demo", {"type": "file", "path": r"D:\Copies\Demo"}))
        first = reqs("pending")[0]["id"]
        run(b.settings_update_base("demo", {"access": "data"}))
        self.assertEqual(len(reqs("pending")), 1)
        with self.assertRaises(bc.ConfigError):  # старою карткою нових прав не схвалити
            bc.resolve_request(first, True)
        bc.resolve_request(reqs("pending")[0]["id"], True)
        self.assertEqual((view("demo")["copy"], view("demo")["access"]), (True, "data"))

    def test_removed_base_is_not_recreated(self):
        run(b.settings_add_base("demo", {"type": "file", "path": r"D:\Copies\Demo"}))
        rid = reqs("pending")[0]["id"]
        edit(lambda cfg, reg: cfg["bases"].pop("demo"))
        with self.assertRaises(bc.ConfigError):
            bc.resolve_request(rid, True)
        self.assertNotIn("demo", bc.load()[0]["bases"])

    def test_registry_only_base_can_be_confirmed(self):
        reset(dbs=[{"id": "old", "type": "file", "path": r"D:\Copies\Old"}])
        run(b.settings_add_base("old", {}))
        bc.resolve_request(reqs("pending")[0]["id"], True)
        self.assertTrue(view("old")["copy"])

    def test_history_keeps_values_of_that_moment(self):
        run(b.settings_add_base("demo", {"type": "file", "path": r"D:\Copies\Demo", "config_access": "edit"}))
        rid = reqs("pending")[0]["id"]
        bc.resolve_request(rid, True)
        edit(lambda cfg, reg: cfg["bases"]["demo"].update(config_access="load", access="data", extensions=True))
        r = next(x for x in reqs() if x["id"] == rid)
        self.assertEqual((r["before"]["config_access"], r["after"]["config_access"], r["after"]["access"]), ("read", "edit", "read"))

    def test_old_format_request_cannot_be_approved(self):
        run(b.settings_add_base("demo", {"type": "file", "path": r"D:\Copies\Demo"}))
        cfg, path = bc.load()
        bc.write_json(bc.requests_path(cfg, path), [{"id": "old1", "ts": "2026-11-28T10:00:00", "base": "demo",
                                                     "changes": {"copy": True}, "why": [], "status": "pending"}])
        with self.assertRaises(bc.ConfigError):
            bc.resolve_request("old1", True)
        self.assertFalse(view("demo")["copy"])

    def test_requests_file_is_next_to_custom_config(self):
        self.assertEqual(bc.requests_path({}, Path(r"D:\X\.bas-assistant.json")), Path(r"D:\X\.bas-assistant.requests.json"))

    def test_lock_works_between_processes(self):
        code = ("import sys,time;sys.path.insert(0,sys.argv[1]);import bas_config as bc\n"
                "with bc.locked():\n print('in',flush=True);time.sleep(2)")
        p = subprocess.Popen([sys.executable, "-c", code, str(Path(__file__).parent)], stdout=subprocess.PIPE, text=True)
        try:
            self.assertEqual(p.stdout.readline().strip(), "in")
            with self.assertRaises(bc.ConfigError):
                with bc.locked(timeout=0.3):
                    pass
            t = time.time()
            with bc.locked():
                self.assertGreater(time.time() - t, 0.5)
        finally:
            p.wait(timeout=20)
            p.stdout.close()


class CodeCheck(unittest.TestCase):
    def bad(self, code):
        self.assertTrue(g.check_code(code), code)

    def good(self, code):
        self.assertEqual(g.check_code(code), [], code)

    def test_transactions_and_protection(self):
        for c in ("ЗафиксироватьТранзакцию();", "НАЧАТЬТРАНЗАКЦИЮ();", "CommitTransaction();", "rollbacktransaction();",
                  "УстановитьБезопасныйРежим(Ложь);", "SetSafeModeDisabled(True);", "ВыполнитьКод(\"x\", Ложь);",
                  "ЭтотОбъект.ВыполнитьКод(\"x\", Ложь);", "ВыполнитьИзолированно(\"x\");"):
            self.bad(c)

    def test_files_jobs_and_dynamic_types(self):
        for c in ("Т = Новый ТекстовыйДокумент;", "Т = Новый(\"ЗаписьТекста\", П);", "Т = New (\"TextWriter\");",
                  "Т = Новый // x\n (\"ЗаписьТекста\");", "ФоновыеЗадания.Выполнить(\"М.П\");", "ЗначениеВФайл(\"x\", 1);",
                  "Выполнить(\"x\");", "А = Вычислить(\"1\");"):
            self.bad(c)

    def test_code_hidden_behind_literals(self):
        for c in ('А = "x\n|y"; УдалитьФайлы("z");', 'А = "x\n// коментар\n|y"; УдалитьФайлы("z");',
                  'А = "x""\n|""y"; УдалитьФайлы("z");', 'А = "x\n\n  |y"; УдалитьФайлы("z");',
                  "А = '2026\"01\"01'; УдалитьФайлы(\"z\");", '// " \nУдалитьФайлы("z");', '// "\rУдалитьФайлы("z");',
                  'А = "//"; УдалитьФайлы("z");', 'А = "x\nУдалитьФайлы("z");'):
            self.bad(c)

    def test_odd_characters_are_rejected(self):
        for ch in ("\x00", "\x0b", "\x0c", "\x85", "\u2028", "\u2029"):
            with self.assertRaises(ValueError):
                g.normalize_code(f"А = 1;{ch}Б = 2;")

    def test_normal_code_is_allowed(self):
        for c in ('З = Новый Запрос; З.Текст = "ВЫБРАТЬ\n| 1 // Выполнить(\n|ИЗ Справочник.Валюты"; Р = З.Выполнить().Выбрать();',
                  'Об = Справочники.Валюты.СоздатьЭлемент(); Об.Наименование = "УдалитьФайлы()"; Об.Записать();',
                  "Док.Записать(РежимЗаписиДокумента.Проведение); // ЗафиксироватьТранзакцию()",
                  "Д = '20260101'; Сообщить(\"НачатьТранзакцию\"); М = Новый Массив(2);"):
            self.good(c)


class LocalEdits(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        self.src = self.dir / "src"
        self.src.mkdir()
        self.mod = self.src / "Модуль.bsl"
        self.mod.write_text("А = 1;", encoding="utf-8")
        (self.src / "ConfigDumpInfo.xml").write_text("<x/>", encoding="utf-8")

    def git(self, *a):
        subprocess.run(["git", "-C", str(self.dir), "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True)

    def test_empty_dir(self):
        self.assertEqual(g.local_changes_error(self.dir / "new"), "")

    @unittest.skipUnless(shutil.which("git"), "немає git")
    def test_git(self):
        self.git("init", "-q")
        self.assertIn("Модуль.bsl", g.local_changes_error(self.src))  # ще не закомічено
        self.git("add", "-A")
        self.git("commit", "-qm", "x")
        self.assertEqual(g.local_changes_error(self.src), "")
        (self.src / "ConfigDumpInfo.xml").write_text("<y/>", encoding="utf-8")
        self.assertEqual(g.local_changes_error(self.src), "")  # службовий файл — не правка
        self.mod.write_text("А = 2;", encoding="utf-8")
        self.assertIn("Модуль.bsl", g.local_changes_error(self.src))

    @unittest.skipUnless(shutil.which("git"), "немає git")
    def test_gitignored_dump_uses_time(self):
        self.git("init", "-q")
        (self.dir / ".gitignore").write_text("src/\n", encoding="utf-8")
        self.assertEqual(g.local_changes(self.src)[1], "час")

    def test_without_git_uses_time(self):
        old = g._git_changes
        g._git_changes = lambda out: None
        try:
            self.assertEqual(g.local_changes_error(self.src), "")
            t = time.time() + 60
            os.utime(self.mod, (t, t))
            self.assertIn("Модуль.bsl", g.local_changes_error(self.src))
        finally:
            g._git_changes = old


class Jobs(unittest.TestCase):
    def test_ids_are_unique(self):
        self.assertEqual(len({b._stamp() for _ in range(500)}), 500)


SET = 'ХранилищеОбщихНастроек.Сохранить("bas", "key", "%s");\n'
GET = 'Результат = ХранилищеОбщихНастроек.Загрузить("bas", "key");'


@unittest.skipIf(NO_1C, "без платформи 1С")
class Live(unittest.TestCase):
    """Справжня платформа, тимчасові порожні бази."""

    @classmethod
    def setUpClass(cls):
        for n in ("ib1", "ib2"):
            subprocess.run([str(Path(V8) / "1cv8.exe"), "CREATEINFOBASE", f"File={TMP / n}"], timeout=300, check=True)

    @classmethod
    def tearDownClass(cls):
        run(b.disconnect("tst"))

    def setUp(self):
        run(b.disconnect("tst"))
        self.base(confirm="none")
        self.write("base")

    def base(self, confirm, ib="ib1"):
        reset({"tst": {"copy": True, "access": "data", "confirm": confirm, "config_access": "load"}},
              [{"id": "tst", "type": "file", "path": str(TMP / ib), "v8path": V8}])

    def raw(self, code, dry=True):
        """В обхід перевірки коду: чи захищає сама обробка."""
        return run(b._run(b._exec, "tst", b.allowed_base("tst", "data")[1], code, dry))

    def write(self, value):
        r = self.raw(SET % value, False)
        self.assertTrue(r["success"], r)

    def value(self):
        r = self.raw(GET)
        self.assertTrue(r["success"], r)
        return r["result"]

    def test_control_preview_rolls_back_and_apply_writes(self):
        p = run(b.preview_code("tst", SET % "new"))
        self.assertTrue(p["success"] and p["safe_mode"], p)
        self.assertNotIn("warning", p)
        self.assertEqual(self.value(), "base")
        self.assertTrue(run(b.apply_code("tst", p["change_id"]))["success"])
        self.assertEqual(self.value(), "new")
        self.assertIn("error", run(b.apply_code("tst", p["change_id"])))  # лише один раз

    def test_tool_rejects_all_known_bypasses(self):
        leak = TMP / "leak.txt"
        for code in (SET % "x" + "ЗафиксироватьТранзакцию();\nНачатьТранзакцию();", SET % "x" + "ЗафиксироватьТранзакцию();",
                     f'Т = Новый ТекстовыйДокумент; Т.Записать("{leak}");',
                     f'П = Новый Массив; П.Добавить("{leak}"); Т = Новый("ЗаписьТекста", П); Т.Закрыть();',
                     f'А = "x\n|y"; Т = Новый ЗаписьТекста("{leak}"); Т.Закрыть();',
                     SET % "x" + 'ВыполнитьКод("ЗафиксироватьТранзакцию();", Ложь);'):
            r = run(b.preview_code("tst", code))
            self.assertIn("заборонені дії", r.get("error", ""), code)
        self.assertFalse(leak.exists())
        self.assertEqual(self.value(), "base")

    def test_dry_run_flag_is_out_of_reach(self):
        for name in ("Пробно", "ПробныйЗапуск"):
            run(b.preview_code("tst", SET % "x" + f"{name} = Ложь;"))
            self.assertEqual(self.value(), "base", name)

    def test_safe_mode_blocks_files_and_cannot_be_disabled(self):
        leak = TMP / "leak2.txt"
        for pre in ("", "Попытка УстановитьБезопасныйРежим(Ложь); Исключение КонецПопытки;\n"):
            r = self.raw(pre + f'Т = Новый ТекстовыйДокумент; Т.УстановитьТекст("x"); Т.Записать("{leak}");')
            self.assertFalse(r["success"], r)
            self.assertFalse(leak.exists())

    def test_executor_rejects_nested_call(self):
        self.raw("ВыполнитьКод(\"" + (SET % "x").replace('"', '""').replace("\n", "") + "\", Ложь);")
        self.assertEqual(self.value(), "base")

    def test_broken_transaction_is_reported(self):
        r = self.raw("ЗафиксироватьТранзакцию();")
        self.assertFalse(r["success"])
        self.assertTrue(r["data_may_have_changed"])
        self.assertIn("УВАГА", r["warning"])

    def test_error_rolls_back(self):
        r = self.raw(SET % "x" + "А = 1 / 0;", False)
        self.assertFalse(r["success"])
        self.assertNotIn("data_may_have_changed", r)
        self.assertEqual(self.value(), "base")

    # ── схвалення ──

    def each(self):
        edit(lambda cfg, reg: cfg["bases"]["tst"].update(confirm="each"))
        p = run(b.preview_code("tst", SET % "new"))
        self.assertTrue(p["success"], p)
        return p["change_id"]

    def test_apply_needs_human(self):
        cid = self.each()
        r = run(b.apply_code("tst", cid, wait=0))
        self.assertTrue(r.get("needs_approval"), r)
        self.assertEqual((OPENED, self.value()), (["requests"], "base"))
        self.assertEqual(reqs("pending")[0]["code"], SET % "new")
        run(b.apply_code("tst", cid, wait=0))  # повторний виклик не плодить запити й вікна
        self.assertEqual((len(reqs("pending")), OPENED), (1, ["requests"]))
        bc.resolve_request(r["request"], True)
        self.assertTrue(run(b.apply_code("tst", cid, wait=0))["success"])
        self.assertEqual((self.value(), reqs()[-1]["status"]), ("new", "used"))
        self.assertIn("error", run(b.apply_code("tst", cid, wait=0)))

    def test_apply_waits_for_decision(self):
        cid = self.each()

        def human():
            for _ in range(100):
                if reqs("pending"):
                    return bc.resolve_request(reqs("pending")[0]["id"], True)
                time.sleep(0.1)
        th = threading.Thread(target=human)
        th.start()
        self.assertTrue(run(b.apply_code("tst", cid, wait=20))["success"])
        th.join()
        self.assertEqual(self.value(), "new")

    def test_reject(self):
        cid = self.each()
        bc.resolve_request(run(b.apply_code("tst", cid, wait=0))["request"], False)
        self.assertIn("відхилила", run(b.apply_code("tst", cid, wait=0))["error"])
        self.assertEqual(self.value(), "base")

    def test_approval_is_only_for_that_run(self):
        first = self.each()
        bc.resolve_request(run(b.apply_code("tst", first, wait=0))["request"], True)
        second = run(b.preview_code("tst", SET % "new"))["change_id"]  # той самий код, інший запуск
        self.assertNotEqual(first, second)
        self.assertTrue(run(b.apply_code("tst", second, wait=0)).get("needs_approval"))
        self.assertEqual(self.value(), "base")

    def test_tampered_code_is_not_approved(self):
        cid = self.each()
        rid = run(b.apply_code("tst", cid, wait=0))["request"]
        cfg, path = bc.load()
        data = bc.load_requests(cfg, path)
        data[-1]["code"] = "А = 1;"
        bc.write_json(bc.requests_path(cfg, path), data)
        with self.assertRaises(bc.ConfigError):
            bc.resolve_request(rid, True)
        self.assertEqual(self.value(), "base")

    def test_expired_approval(self):
        cid = self.each()
        rid = run(b.apply_code("tst", cid, wait=0))["request"]
        bc.resolve_request(rid, True)
        cfg, path = bc.load()
        data = bc.load_requests(cfg, path)
        data[-1]["expires"] = "2020-01-01T00:00:00"
        bc.write_json(bc.requests_path(cfg, path), data)
        self.assertIn("error", run(b.apply_code("tst", cid, wait=0)))
        self.assertEqual(self.value(), "base")

    def test_rights_lowered_after_approval(self):
        cid = self.each()
        bc.resolve_request(run(b.apply_code("tst", cid, wait=0))["request"], True)
        edit(lambda cfg, reg: cfg["bases"]["tst"].update(access="read"))
        self.assertIn("error", run(b.apply_code("tst", cid, wait=0)))
        edit(lambda cfg, reg: cfg["bases"]["tst"].update(access="data"))
        self.assertEqual(self.value(), "base")

    # ── підключення ──

    def move(self, ib):
        edit(lambda cfg, reg: reg["databases"][0].update(path=str(TMP / ib)))

    def test_changed_path_never_uses_old_base(self):
        p = run(b.preview_code("tst", SET % "stale"))
        self.move("ib2")
        self.assertIn("реквізити підключення", run(b.apply_code("tst", p["change_id"]))["error"])
        self.assertNotEqual(self.value(), "base")  # читаємо вже іншу базу
        self.move("ib1")
        self.assertEqual(self.value(), "base")     # у стару базу нічого не записано

    def test_sweep_disconnects(self):
        self.assertEqual(run(b._run(b._sweep)), [])
        self.assertIn("tst", b._connections)
        b._last_used["tst"] = time.monotonic() - b.IDLE_SECONDS - 1
        self.assertEqual(run(b._run(b._sweep)), ["tst"])
        self.value()
        self.move("ib2")
        self.assertEqual(run(b._run(b._sweep)), ["tst"])
        self.move("ib1")
        self.value()
        edit(lambda cfg, reg: cfg["bases"]["tst"].update(copy=False))
        self.assertEqual(run(b._run(b._sweep)), ["tst"])
        self.assertNotIn("tst", b._connections)

    # ── Конфігуратор ──

    def test_dump_protects_local_edits(self):
        out = TMP / "dump"
        r = run(b.designer_dump("tst", target_dir=str(out), wait=200))
        self.assertEqual(r["state"], "done", r)
        self.assertEqual(run(b.designer_dump("tst", target_dir=str(out), wait=200)).get("state"), "done")  # без правок — можна
        f = out / "Configuration.xml"
        t = time.time() + 60
        os.utime(f, (t, t))
        self.assertIn("Configuration.xml", run(b.designer_dump("tst", target_dir=str(out), wait=200))["error"])
        r = run(b.designer_dump("tst", target_dir=str(out), overwrite_local=True, wait=200))
        self.assertEqual(r["state"], "done", r)


def tearDownModule():
    def writable(func, path, _exc):  # обʼєкти git мають позначку «лише для читання»
        os.chmod(path, 0o700)
        func(path)
    b._executor.shutdown(wait=True)
    shutil.rmtree(TMP, onerror=writable)


if __name__ == "__main__":
    unittest.main(verbosity=2)
