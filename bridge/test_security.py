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
from unittest import mock

TMP = Path(tempfile.mkdtemp(prefix="bas-sec-"))
os.environ["BAS_ASSISTANT_HOME"] = str(TMP / "home")
os.environ["BAS_ASSISTANT_CONFIG"] = str(TMP / "data" / "config.json")
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bas_bridge as b  # noqa: E402
import bas_config as bc  # noqa: E402
import bas_guard as g  # noqa: E402

bc._secret_store = {}  # паролі тестових баз — у памʼяті, а не у сховищі Windows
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
        run(b.settings_base("demo", "add", {"type": "file", "path": r"D:\Copies\Demo", "config_access": "edit"}))
        r = reqs("pending")[0]
        self.assertEqual(r["after"]["path"], r"D:\Copies\Demo")
        self.assertFalse(r["before"]["copy"])
        self.assertEqual(set(r["raised"]), {"copy", "config_access"})

    def test_path_swap_cancels_request(self):
        run(b.settings_base("demo", "add", {"type": "file", "path": r"D:\Copies\Demo"}))
        rid = reqs("pending")[0]["id"]
        res = run(b.settings_base("demo", "update", {"path": r"D:\PROD\Work"}))
        self.assertEqual(res["cancelled_requests"], [rid])
        with self.assertRaises(bc.ConfigError):
            bc.resolve_request(rid, True)
        self.assertFalse(view("demo")["copy"])
        run(b.settings_base("demo", "update", {"copy": True}))  # новий запит показує вже новий шлях
        self.assertEqual(reqs("pending")[0]["after"]["path"], r"D:\PROD\Work")

    def test_ref_swap_on_allowed_server_cancels_request(self):
        reset(servers=["127.0.0.1"])
        run(b.settings_base("srv", "add", {"type": "server", "server": "127.0.0.1", "ref": "COPY"}))
        rid = reqs("pending")[0]["id"]
        run(b.settings_base("srv", "update", {"ref": "PROD"}))
        with self.assertRaises(bc.ConfigError):
            bc.resolve_request(rid, True)
        self.assertFalse(view("srv")["copy"])

    def test_swap_outside_bridge_is_caught_on_approve(self):
        run(b.settings_base("demo", "add", {"type": "file", "path": r"D:\Copies\Demo"}))
        rid = reqs("pending")[0]["id"]
        edit(lambda cfg, reg: reg["databases"][0].update(path=r"D:\PROD\Work"))
        with self.assertRaises(bc.ConfigError):
            bc.resolve_request(rid, True)
        self.assertFalse(view("demo")["copy"])

    def test_new_server_is_shown(self):
        run(b.settings_base("srv", "add", {"type": "server", "server": "new-srv", "ref": "COPY"}))
        r = reqs("pending")[0]
        self.assertEqual((r["new_servers"], r["after"]["server"]), (["new-srv"], "new-srv"))

    def test_second_request_keeps_first(self):
        run(b.settings_base("demo", "add", {"type": "file", "path": r"D:\Copies\Demo"}))
        first = reqs("pending")[0]["id"]
        run(b.settings_base("demo", "update", {"access": "data"}))
        self.assertEqual(len(reqs("pending")), 1)
        with self.assertRaises(bc.ConfigError):  # старою карткою нових прав не схвалити
            bc.resolve_request(first, True)
        bc.resolve_request(reqs("pending")[0]["id"], True)
        self.assertEqual((view("demo")["copy"], view("demo")["access"]), (True, "data"))

    def test_removed_base_is_not_recreated(self):
        run(b.settings_base("demo", "add", {"type": "file", "path": r"D:\Copies\Demo"}))
        rid = reqs("pending")[0]["id"]
        edit(lambda cfg, reg: cfg["bases"].pop("demo"))
        with self.assertRaises(bc.ConfigError):
            bc.resolve_request(rid, True)
        self.assertNotIn("demo", bc.load()[0]["bases"])

    def test_registry_only_base_can_be_confirmed(self):
        reset(dbs=[{"id": "old", "type": "file", "path": r"D:\Copies\Old"}])
        run(b.settings_base("old", "add", {}))
        bc.resolve_request(reqs("pending")[0]["id"], True)
        self.assertTrue(view("old")["copy"])

    def test_history_keeps_values_of_that_moment(self):
        run(b.settings_base("demo", "add", {"type": "file", "path": r"D:\Copies\Demo", "config_access": "edit"}))
        rid = reqs("pending")[0]["id"]
        bc.resolve_request(rid, True)
        edit(lambda cfg, reg: cfg["bases"]["demo"].update(config_access="load", access="data", extensions=True))
        r = next(x for x in reqs() if x["id"] == rid)
        self.assertEqual((r["before"]["config_access"], r["after"]["config_access"], r["after"]["access"]), ("read", "edit", "read"))

    def test_old_format_request_cannot_be_approved(self):
        run(b.settings_base("demo", "add", {"type": "file", "path": r"D:\Copies\Demo"}))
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
                  "Д = '20260101'; Сообщить(\"НачатьТранзакцию\"); М = Новый Массив(2);",
                  'З = Новый ЗаписьXML; З.УстановитьСтроку(); З.ЗаписатьНачалоЭлемента("a"); Р = З.Закрыть();',
                  'З = Новый ЗаписьJSON; З.УстановитьСтроку(); Ч = Новый ЧтениеXML; Ч.УстановитьСтроку("<a/>");'):
            self.good(c)

    def test_writers_cannot_open_files(self):
        for c in ('З = Новый ЗаписьXML; З.ОткрытьФайл("c:\\x.xml");', 'З = Новый ЗаписьJSON; З.openfile("x");',
                  'Ч = Новый ЧтениеXML; Ч.ОткрытьФайл("x");'):
            self.bad(c)
        self.assertIn("params", g.explain(g.check_code('З.ОткрытьФайл("x");')))


class Params(unittest.TestCase):
    def test_valid(self):
        p = {"Сума": 1.5, "Список": [1, "a", None, {"Ч": True}], "Дата": "2026-01-02"}
        self.assertEqual(b.check_params(p), p)
        self.assertEqual(b.check_params(None), {})

    def test_invalid(self):
        for p in ({"не імʼя": 1}, {"А": {"1x": 2}}, [1, 2], {"А": object()}, {"А": "x" * (b.PARAMS_LIMIT + 1)}):
            with self.assertRaises(b.BridgeError):
                b.check_params(p)

    def test_human_sees_params(self):
        shown = b._shown_code("А = 1;", {"Сума": 5})
        self.assertTrue(shown.startswith("А = 1;"))
        self.assertIn('//  "Сума": 5', shown)
        self.assertEqual(b._shown_code("А = 1;", {}), "А = 1;")
        self.assertEqual(g.check_code(shown), [])  # параметри йдуть коментарем і не міняють перевірку


class Uuids(unittest.TestCase):
    U = ["%08d-0000-0000-0000-000000000000" % i for i in range(10)]

    def setUp(self):
        self.src = Path(tempfile.mkdtemp(dir=TMP))
        (self.src / "Catalogs").mkdir()
        (self.src / "ConfigDumpInfo.xml").write_text(
            f'<ConfigVersions><Metadata name="Catalog.А" id="{self.U[1]}" configVersion="x">'
            f'<Metadata name="Catalog.А.Attribute.Р" id="{self.U[2]}"/></Metadata></ConfigVersions>', encoding="utf-8")

    def obj(self, name, own, attrs=(), types=()):
        body = "".join(f'<Attribute uuid="{a}"/>' for a in attrs) + "".join(f"<xr:TypeId>{t}</xr:TypeId>" for t in types)
        (self.src / "Catalogs" / f"{name}.xml").write_text(f'<Catalog uuid="{own}">{body}</Catalog>', encoding="utf-8")
        return f"Catalogs/{name}.xml"

    def test_existing_object_is_fine(self):
        f = self.obj("А", self.U[1], [self.U[2], self.U[3]], [self.U[1]])  # TypeId = uuid обʼєкта: так буває
        self.assertEqual(g.uuid_conflicts(self.src, [f])[0], [])

    def test_copied_object(self):
        f = self.obj("Б", self.U[5], [self.U[2]])
        self.assertIn("Catalog.А", " ".join(g.uuid_conflicts(self.src, [f])[0]))

    def test_duplicate_inside_object(self):
        f = self.obj("Б", self.U[5], [self.U[6], self.U[6]])
        self.assertIn(self.U[6], " ".join(g.uuid_conflicts(self.src, [f])[0]))

    def test_duplicate_between_files_and_types(self):
        a = self.obj("Б", self.U[5], [self.U[6]], [self.U[8]])
        c = self.obj("В", self.U[7], [self.U[6]], [self.U[8]])
        text = " ".join(g.uuid_conflicts(self.src, [a, c])[0])
        self.assertIn(self.U[6], text)
        self.assertIn("TypeId", text)


class CheckLog(unittest.TestCase):
    LOG = ("{МодульСеанса(2,5)}: Очікується вираз\n\tА =<<?>> ; (Перевірка: Сервер)\n"
           "{ОбщийМодуль.М.Модуль(10,1)}: Змінна не визначена (Х)\n")

    def test_entries_and_baseline(self):
        self.assertEqual(len(b._check_entries(self.LOG)), 2)
        self.assertEqual(b._check_entries("Синтаксических ошибок не обнаружено!"), [])
        bf = TMP / "baseline.json"
        job: dict = {}
        b._summarize_check(job, self.LOG, False, "save", bf)
        self.assertEqual(job["errors_total"], 2)
        moved = self.LOG.replace("(2,5)", "(7,5)") + "{ОбщийМодуль.М.Модуль(12,1)}: Нова помилка\n"
        job = {"log": "x"}
        b._summarize_check(job, moved, False, "compare", bf)
        self.assertEqual(job["errors"], ["{ОбщийМодуль.М.Модуль(12,1)}: Нова помилка"])  # зсув рядків — не нова помилка
        self.assertNotIn("log", job)
        job = {}
        b._summarize_check(job, "", True, "compare", bf)
        self.assertEqual(job["result"], "помилок не виявлено")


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
    def test_git_does_not_hang_on_mcp_stdin(self):
        """Як у Мості: stdin процесу — канал MCP, з якого інший потік саме читає. Git for Windows, що успадкував
        такий stdin, висів до наступного повідомлення агента (2026-12-10)."""
        self.git("init", "-q")
        code = ("import sys,threading,time; sys.path.insert(0, sys.argv[1]); import bas_guard as g; "
                "threading.Thread(target=sys.stdin.read, daemon=True).start(); time.sleep(0.5); t=time.time(); "
                "g._git(__import__('pathlib').Path(sys.argv[2]), 'rev-parse', '--is-inside-work-tree'); "
                "print(round(time.time()-t, 1), flush=True)")
        p = subprocess.Popen([sys.executable, "-c", code, str(Path(__file__).parent), str(self.dir)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        got: list[str] = []
        reader = threading.Thread(target=lambda: got.append(p.stdout.readline()), daemon=True)
        reader.start()
        reader.join(60)  # stdin не закриваємо й нічого не пишемо: інакше читання завершиться і баг не видно
        try:
            self.assertTrue(got and got[0].strip(), "git завис на успадкованому stdin")
            self.assertLess(float(got[0]), 30)
        finally:
            p.kill()
            p.wait(10)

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


class Passwords(unittest.TestCase):
    def setUp(self):
        reset({"tst": {"copy": True}}, [{"id": "tst", "type": "file", "path": r"D:\Copies\T", "password": "Pw-Т1"}])

    def test_password_is_not_in_registry_file(self):
        cfg, path = bc.load()
        rf = bc.registry_path(cfg, path)
        self.assertNotIn("Pw-Т1", rf.read_text(encoding="utf-8"))
        self.assertEqual(bc.load_registry(cfg, path)["databases"][0]["password"], "Pw-Т1")
        self.assertTrue(view("tst")["has_password"])

    def test_migration_moves_plain_password_and_scrubs_backups(self):
        cfg, path = bc.load()
        rf = bc.registry_path(cfg, path)
        bc._secret_store.clear()
        plain = {"databases": [{"id": "tst", "type": "file", "path": r"D:\Copies\T", "password": "Old-Pw"}]}
        rf.write_text(json.dumps(plain), encoding="utf-8")
        bak = bc.data_dir(cfg, path) / "backups" / f"{rf.name}.20260101-000000.bak"
        bak.parent.mkdir(parents=True, exist_ok=True)
        bak.write_text(json.dumps(plain), encoding="utf-8")
        proj = TMP / "pwproj"
        proj.mkdir(exist_ok=True)
        (proj / ".v8-project.json").write_text(json.dumps(plain), encoding="utf-8")
        edit(lambda c, r: c["bases"]["tst"].setdefault("dev", {}).update(project_dir=str(proj)))
        cfg, path = bc.load()
        rf.write_text(json.dumps(plain), encoding="utf-8")  # edit() уже переніс — повертаємо відкритий пароль
        with bc.locked():
            bc.migrate_passwords(cfg, path)
        for f in (*bak.parent.glob(f"{rf.name}.*.bak"), rf, proj / ".v8-project.json"):
            self.assertNotIn("Old-Pw", f.read_text(encoding="utf-8"), f)
        self.assertEqual(bc.load_registry(cfg, path)["databases"][0]["password"], "Old-Pw")

    def test_removed_base_password_is_deleted(self):
        edit(lambda cfg, reg: reg.update(databases=[]))
        self.assertEqual(bc._secret_store, {})

    def test_project_file_has_no_password(self):
        import bas_project as bp
        self.assertNotIn('**d, "configSrc"', Path(bp.__file__).read_text(encoding="utf-8"))


class Jobs(unittest.TestCase):
    def test_ids_are_unique(self):
        self.assertEqual(len({b._stamp() for _ in range(500)}), 500)


PW = "S3cr3t-pw!"
FAKE_1C = '''import sys, time
from pathlib import Path
_, log, xdir, param = sys.argv[1].split("|", 3)
if param == "hang":
    time.sleep(300)
if param.startswith("post-test-"):  # ніби BASPostTest: 2-й з помилкою (причина лише в журналі платформи), 3-й SKIP
    docs = [x for x in Path(xdir, param).read_text(encoding="utf-8-sig").splitlines() if x]
    st = {2: ("ERROR", "Не вдалося провести"), 3: ("SKIP", "проведення заборонене в метаданих документа"),
          4: ("ERROR", "Проведение документа отключено")}
    lines = ["СТАРТ"] + [f"{i}\\t{st.get(i, ('OK', ''))[0]}\\t{d}\\tДок {i}\\t{st.get(i, ('OK', ''))[1]}"
                        for i, d in enumerate(docs, 1)] + ["ИТОГ\\t1\\t2\\t1"]
    Path(log).write_text("\\n".join(lines), encoding="utf-8")
    Path(log[:-4] + ".platform.log").write_text(
        "BAS-DOC 1\\nBAS-DOC 2\\nНе заполнено значение реквизита \\"Договор контрагента\\"\\nBAS-DOC 3\\nBAS-DOC-END\\n",
        encoding="utf-8")
    sys.exit(0)
if param in ("crashonce", "stuckonce") and not Path(xdir, "seen-" + param).exists():  # лише перший запуск
    Path(xdir, "seen-" + param).write_text("1", encoding="utf-8")
    if param == "crashonce":
        sys.exit(-1073741819)  # 0xC0000005, лог порожній
    time.sleep(300)
Path(xdir, "out.txt").write_text(param, encoding="utf-8")
Path(log).write_text("OK " + param + " " + sys.argv[2], encoding="utf-8")  # ніби платформа вивела пароль
'''


class EnterpriseRun(unittest.TestCase):
    """enterprise_run без 1С: замість платформи — підставний процес Python."""

    def setUp(self):
        self.v8 = TMP / "fakev8"
        self.v8.mkdir(exist_ok=True)
        (self.v8 / "1cv8.exe").write_bytes(b"")
        self.proj, self.xdir = TMP / "eproj", TMP / "xch"
        shutil.rmtree(self.proj, ignore_errors=True)
        shutil.rmtree(self.xdir, ignore_errors=True)
        (self.proj / "epf").mkdir(parents=True)
        (self.proj / "epf" / "t.epf").write_bytes(b"v1")
        self.fake = TMP / "fake1c.py"
        self.fake.write_text(FAKE_1C, encoding="utf-8")
        self.base()
        self.old_cmd = b._enterprise_cmd
        b._enterprise_cmd = lambda db, epf, cparam, mode, out: (
            f'"{sys.executable}" "{self.fake}" "{cparam}" {db.get("password", "")}')
        for k in [k for k, j in b._jobs.items() if j["kind"] == "enterprise"]:
            b._jobs.pop(k)

    def tearDown(self):
        b._enterprise_cmd = self.old_cmd

    def base(self, **prof):
        p = {"copy": True, "run_epf": "each", "exchange_dir": str(self.xdir), "dev": {"project_dir": str(self.proj)}}
        p.update(prof)
        reset({"tst": p}, [{"id": "tst", "type": "file", "path": str(TMP / "none"), "v8path": str(self.v8),
                            "user": "Адмін", "password": PW}])

    def call(self, param="x", epf="t.epf", **kw):
        return run(b.enterprise_run("tst", epf, param, mode="managed", **{"wait": 0, **kw}))

    def approved_run(self, param="x", **kw):
        r = self.call(param)
        self.assertTrue(r.get("needs_approval"), r)
        bc.resolve_request(r["request"], True)
        return self.call(param, wait=60, **kw)

    def test_post_test_in_client(self):
        self.base(run_epf="free")
        ids = [f"Реализация:0a1b2c3d-0000-0000-0000-00000000000{i}" for i in range(1, 5)]
        r = run(b.post_test("tst", documents=ids, via="client", wait=60))
        self.assertEqual((r["state"], r["total"], r["ok"], r["errors_count"], r["skipped_count"]),
                         ("done", 4, 1, 1, 2), r)
        self.assertIn("Договор контрагента", r["errors"][0]["error"])  # причина з журналу платформи — до документа
        self.assertNotIn("platform_log", r)
        self.assertTrue((self.proj / "epf" / "_bas" / "BASPostTest.epf").exists())
        self.assertNotIn("log", r)
        self.assertIn("error", run(b.post_test("tst", documents=["Реализация:не-uuid"], via="client")))
        self.assertIn("error", run(b.post_test("tst", via="client")))

    def test_post_code_needs_full_access_and_checked_code(self):
        self.base(run_epf="free", access="data", confirm="each")
        self.assertIn("повним доступом", run(b.post_test("tst", code="Результат = 1;")).get("error", ""))
        self.base(run_epf="free", access="data", confirm="none")
        with mock.patch.object(b, "_forms_kind", lambda *a: "звичайні"):
            self.assertIn("error", run(b.post_test("tst", code="ОтменитьТранзакцию();")))
        with mock.patch.object(b, "_forms_kind", lambda *a: "керовані"):
            self.assertIn("preview_code", run(b.post_test("tst", code="Результат = 1;")).get("error", ""))
        self.assertEqual([j for j in b._jobs.values() if j["kind"] == "enterprise"], [])

    def test_post_test_com_needs_data_access(self):
        self.base(run_epf="free")  # access за замовчуванням read
        r = run(b.post_test("tst", documents=["Реализация:0a1b2c3d-0000-0000-0000-000000000001"], via="com"))
        self.assertIn("data", r.get("error", ""), r)

    def test_crash_on_start_is_retried_once(self):
        self.base(run_epf="free")
        r = self.call("crashonce", wait=60)
        self.assertEqual(r["state"], "done", r)
        self.assertIn("0xC0000005", r["retried"][0])

    def test_stuck_start_is_retried_once(self):
        self.base(run_epf="free")
        r = self.call("stuckonce", wait=120, start_timeout=30)
        self.assertEqual(r["state"], "done", r)
        self.assertIn("порожнім", r["retried"][0])
        self.assertIn("OK stuckonce", r["log"])

    def test_off_refuses_without_request(self):
        self.base(run_epf="off")
        self.assertIn("run_epf", self.call()["error"])
        self.assertEqual(reqs(), [])

    def test_not_copy_refuses(self):
        self.base(copy=False)
        self.assertIn("error", self.call())
        self.assertEqual(reqs(), [])

    def test_no_exchange_dir_refuses(self):
        self.base(exchange_dir="")
        self.assertIn("exchange_dir", self.call()["error"])

    def test_epf_only_from_project_epf_dir(self):
        (self.proj / "evil.epf").write_bytes(b"x")
        (self.proj / "epf" / "t.txt").write_bytes(b"x")
        for bad in (r"..\evil.epf", str(self.proj / "evil.epf"), "t.txt", "missing.epf"):
            r = self.call(epf=bad)
            self.assertIn("error", r, bad)
        self.assertEqual(reqs(), [])

    def test_param_is_checked(self):
        for bad in ('a"b', "a\nb", "x" * (b.EPF_PARAM_LIMIT + 1)):
            self.assertIn("error", self.call(bad))
        self.assertEqual(reqs(), [])

    def test_each_asks_before_every_run(self):
        r = self.approved_run("p 1")
        self.assertEqual(r["state"], "done", r)
        self.assertEqual(r["files"], ["out.txt"])
        self.assertTrue(self.call("p 1").get("needs_approval"))  # дозвіл одноразовий

    def test_rejected_run_is_not_started(self):
        r = self.call()
        bc.resolve_request(r["request"], False)
        self.assertIn("відхилила", self.call()["error"])
        self.assertFalse((self.xdir / "out.txt").exists())

    def test_allowed_asks_again_after_hash_change(self):
        self.base(run_epf="allowed")
        self.assertEqual(self.approved_run()["state"], "done")
        self.assertEqual(self.call(wait=60)["state"], "done")  # та сама версія — без питань
        (self.proj / "epf" / "t.epf").write_bytes(b"v2")
        self.assertTrue(self.call().get("needs_approval"))

    def test_free_runs_new_and_changed_without_request(self):
        self.base(run_epf="free")
        self.assertEqual(self.call(wait=60)["state"], "done")
        (self.proj / "epf" / "t.epf").write_bytes(b"v2")
        self.assertEqual(self.call(wait=60)["state"], "done")
        self.assertEqual(reqs(), [])
        (self.proj / "evil.epf").write_bytes(b"x")
        self.assertIn("error", self.call(epf=r"..\evil.epf"))  # каталог обробок обмежений і тут

    def test_agent_cannot_set_free(self):
        run(b.settings_base("tst", "update", {"run_epf": "free"}))
        self.assertEqual(len(reqs("pending")), 1)
        self.assertEqual(view("tst")["run_epf"], "each")

    def test_trust_is_dropped_when_exchange_dir_changes(self):
        self.base(run_epf="allowed")
        self.approved_run()
        edit(lambda cfg, reg: cfg["bases"]["tst"].update(exchange_dir=str(TMP / "other")))
        self.assertTrue(self.call().get("needs_approval"))

    def test_file_changed_before_approval(self):
        rid = self.call()["request"]
        (self.proj / "epf" / "t.epf").write_bytes(b"v2")
        with self.assertRaises(bc.ConfigError):
            bc.resolve_request(rid, True)
        self.assertEqual(reqs()[0]["status"], "stale")

    def test_agent_cannot_enable_or_widen(self):
        self.base(run_epf="off", exchange_dir="")
        run(b.settings_base("tst", "update", {"run_epf": "allowed", "exchange_dir": str(TMP / "x2")}))
        self.assertEqual(len(reqs("pending")), 1)
        self.assertEqual((view("tst")["run_epf"], view("tst")["exchange_dir"]), ("off", ""))
        self.base(run_epf="allowed")
        res = run(b.settings_base("tst", "update", {"epf_trusted": [{"epf": "t.epf", "sha256": "0"}]}))
        cfg, _ = bc.load()
        self.assertNotIn("epf_trusted", cfg["bases"]["tst"], res)

    def test_password_not_in_job_journal_or_requests(self):
        r = self.approved_run()
        self.assertEqual(r["state"], "done", r)
        self.assertIn("***", r["log"])
        cfg, path = bc.load()
        for f in (bc.journal_file(cfg, path), *(f for f in Path(path).parent.glob("*.json*") if f.name != "bases.json")):  # у реєстрі пароль і має бути
            self.assertNotIn(PW, f.read_text(encoding="utf-8"), f)
        self.assertNotIn(PW, json.dumps(r, ensure_ascii=False))

    def test_timeout_kills_only_own_process(self):
        other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        try:
            t = time.time()
            r = self.approved_run("hang", timeout=10)
            self.assertEqual(r["state"], "timeout", r)
            self.assertLess(time.time() - t, 60)
            self.assertIsNone(other.poll())  # чужий процес живий
        finally:
            other.kill()
            other.wait()

    def test_one_operation_per_base(self):
        b._jobs["busy"] = {"job": "busy", "base": "tst", "kind": "dump", "state": "running"}
        try:
            self.assertIn("ще виконується", self.call()["error"])
        finally:
            b._jobs.pop("busy")

    def test_command_line_keeps_param_whole(self):
        db = {"exe": r"C:\1C\bin\1cv8.exe", "type": "file", "path": r"D:\Копії\Тест", "user": "Адмін", "password": PW}
        cmd = self.old_cmd(db, Path(r"D:\p\epf\t.epf"), r"BAS|D:\l.log|D:\Обмін KD|a b", "managed", Path(r"D:\o.log"))
        self.assertIn(r'/C "BAS|D:\l.log|D:\Обмін KD|a b"', cmd)
        self.assertIn("/RunModeManagedApplication", cmd)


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
        self.assertTrue(r["error"], r)
        self.assertNotIn("data_may_have_changed", r)
        self.assertEqual(self.value(), "base")

    def test_errors_are_never_success(self):
        for code in ('Выполнить("А = 1 / 0;");', 'Попытка А = 1/0; Исключение ВызватьИсключение "зовнішня"; КонецПопытки;',
                     'ВызватьИсключение "";'):
            r = self.raw(SET % "x" + code, False)
            self.assertFalse(r["success"], code)
            self.assertTrue(r["error"], code)
        self.assertEqual(self.value(), "base")

    def test_event_log_errors_are_returned(self):
        r = self.raw('ЗаписьЖурналаРегистрации("bas.test", УровеньЖурналаРегистрации.Ошибка, , , "справжня причина");'
                     'ВызватьИсключение "У цій транзакції вже відбувалися помилки";')
        self.assertIn("справжня причина", r.get("event_log", ""), r)
        self.assertIn("перехопив код конфігурації", r.get("warning", ""))

    def test_event_log_is_read_after_successful_preview(self):
        r = run(b.preview_code("tst", 'ЗаписьЖурналаРегистрации("bas.test", УровеньЖурналаРегистрации.Ошибка, , , "тиха помилка");'))
        self.assertTrue(r["success"], r)
        self.assertIn("тиха помилка", r.get("event_log", ""), r)
        r = run(b.preview_code("tst", "Результат = 1;"))  # помилка попереднього запуску сюди не потрапляє
        self.assertNotIn("event_log", r)
        self.assertEqual(r["data_written"], [])
        self.assertTrue(r["read_only"], r)

    def test_test_run(self):
        r = run(b.preview_code("tst", SET % "x", test=True))
        self.assertTrue(r["success"] and r["test"], r)
        self.assertNotIn("change_id", r)
        self.assertEqual(self.value(), "base")

    def test_this_node_gets_a_fresh_connection(self):
        run(b.preview_code("tst", "Результат = 1;", test=True))
        self.assertIn("tst", b._connections)
        r = run(b.preview_code("tst", 'А = "ЭтотУзел"; Результат = А;', test=True))
        self.assertTrue(r["success"], r)
        self.assertNotIn("tst", b._connections)

    def test_params(self):
        code = ('Результат = Параметры.Значение + " " + Параметры.Список.Количество() + " " '
                '+ Формат(Параметры.Дата, "ДФ=yyyy-MM-dd") + " " + Параметры.Вкладено.Ч;' + SET.replace('"%s"', "Параметры.Значение"))
        p = run(b.preview_code("tst", code, {"Значение": "p1", "Список": [1, {"а": 1}], "Дата": "2026-01-02",
                                             "Вкладено": {"Ч": 5}, "Н": None}))
        self.assertEqual(p.get("result"), "p1 2 2026-01-02 5", p)
        self.assertEqual(self.value(), "base")
        self.assertTrue(run(b.apply_code("tst", p["change_id"]))["success"])
        self.assertEqual(self.value(), "p1")

    def test_params_are_part_of_the_approval(self):
        edit(lambda cfg, reg: cfg["bases"]["tst"].update(confirm="each"))
        p = run(b.preview_code("tst", SET.replace('"%s"', "Параметры.В"), {"В": "з параметра"}))
        r = run(b.apply_code("tst", p["change_id"], wait=0))
        self.assertIn('"В": "з параметра"', reqs("pending")[0]["code"])
        bc.resolve_request(r["request"], True)
        self.assertTrue(run(b.apply_code("tst", p["change_id"], wait=0))["success"])
        self.assertEqual(self.value(), "з параметра")

    def test_query_date_param_is_not_shifted(self):
        r = run(b.run_query("tst", "ВЫБРАТЬ &Д КАК Д", {"Д": "2026-01-02"}))
        self.assertTrue(str(r["rows"][0][0]).startswith("2026-01-02"), r)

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

    def test_load_with_check_reports_only_new_errors(self):
        b._safe_mode_warned.clear()
        edit(lambda cfg, reg: cfg["bases"]["tst"].update(dev={"project_dir": str(TMP / "proj")}))
        try:
            self.assertEqual(run(b.designer_check("tst", baseline="save", wait=200))["state"], "done")
            src = TMP / "proj" / "src" / "cf"
            self.assertEqual(run(b.designer_dump("tst", wait=200))["state"], "done")
            (src / "Ext").mkdir(exist_ok=True)
            (src / "Ext" / "SessionModule.bsl").write_text("Процедура П()\n\tА = ;\nКонецПроцедуры\n", encoding="utf-8-sig")
            r = run(b.designer_load("tst", update_db=True, check=True, wait=300))
            self.assertEqual(r["state"], "check_failed", r)
            self.assertTrue(r["check"]["errors"] and all("МодульСеанса" in e for e in r["check"]["errors"]), r)
            self.assertNotIn("log", r["check"])
        finally:
            (TMP / "proj" / "src" / "cf" / "Ext" / "SessionModule.bsl").write_text("", encoding="utf-8-sig")
            run(b.designer_load("tst", update_db=True, wait=300))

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
