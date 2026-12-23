"""Тести без 1С: робоча база, внесення даних, знімки, пакет для клієнта, обʼєднані інструменти.

Запуск: python -X utf8 -m unittest test_roles
"""
import json
import os
import shutil
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import test_security as T
from test_security import TMP, b, bc, edit, reset, run

import bas_entry as entry
import bas_package as pk
import bas_project as pr
import bas_snapshot as snap
import bas_testrunner as tr

FILE = {"type": "file", "path": str(TMP / "ib")}


def prod(**kw):
    reset({"work": {"prod": True, **kw}}, [{"id": "work", "name": "Облік", **FILE}])


def db_file(data=b"0" * 5000):
    (TMP / "ib").mkdir(exist_ok=True)
    f = TMP / "ib" / snap.DB_FILE
    f.write_bytes(snap.MAGIC + data)
    return f


class Production(unittest.TestCase):
    def test_rights_are_cut_even_if_file_says_more(self):
        prod(copy=True, access="data", confirm="none", config_access="load", extensions=True, run_epf="free", exchange_dir="D:\\x")
        _, db = b.allowed_base("work", prod=True)
        self.assertEqual([db[k] for k in ("copy", "access", "confirm", "config_access", "extensions", "run_epf", "exchange_dir")],
                         [False, "read", "each", "none", False, "off", ""])

    def test_only_reading_tools_reach_it(self):
        prod(access="entry")
        calls = [b.preview_code("work", "А = 1;"), b.report_run("work", "Отчет.Х"), b.designer_dump("work"), b.designer_load("work"),
                 b.designer_check("work"), b.epf_build("work", "x"), b.epf_dump("work", "x"), b.enterprise_run("work", "x.epf"),
                 b.post_test("work", "Документ.Х"), b.form_check("work", "x"), b.client_package("work", "x", epf=["x.epf"]),
                 b.base_snapshot("work", "restore"), b.base_snapshot("work", "refresh", source="C:\\x.dt")]
        with mock.patch.object(b, "_connect", side_effect=AssertionError("підключення до робочої бази")):
            for c in calls:
                name = c.__qualname__
                err = run(c).get("error", "")
                self.assertIn("РОБОЧА база", err, name)

    def test_entry_needs_its_right(self):
        prod()
        err = run(b.enter_data("work", [{"create": "Справочник.Х", "fields": {"Наименование": "а"}}]))["error"]
        self.assertIn("Дозволити внесення даних може лише людина в Пульті", err)

    def test_chat_cannot_make_or_change_production(self):
        prod()
        for fields in ({"copy": True}, {"prod": False}, {"config_access": "load"}, {"confirm": "none"}, {"entry_objects": "*"}, {"entry_post": True}):
            self.assertIn("error", run(b.settings_base("work", "update", fields)), fields)
        self.assertIn("error", run(b.settings_base("new", "add", {**FILE, "prod": True})))
        self.assertEqual(bc.load()[0]["bases"]["work"], {"prod": True})

    def test_entry_right_from_chat_only_asks(self):
        prod()
        r = run(b.settings_base("work", "update", {"access": "entry"}))
        self.assertTrue(r.get("needs_approval") or r.get("requested"), r)
        self.assertEqual(b.allowed_base("work", prod=True)[1]["access"], "read")
        self.assertIn("РОБОЧУ", " ".join(T.reqs("pending")[0]["why"]))

    def test_same_base_cannot_have_two_roles(self):
        reset({"work": {"prod": True}, "c": {"copy": True, "access": "data"}},
              [{"id": "work", **FILE}, {"id": "c", "type": "file", "path": str(TMP / "IB").replace("\\", "/") + "/"}])
        for base in ("work", "c"):
            with self.assertRaisesRegex(b.BridgeError, "та сама база"):
                b.allowed_base(base, prod=True)

    def test_same_server_base_by_other_name(self):
        s = lambda srv, ref: {"type": "server", "server": srv, "ref": ref}  # noqa: E731
        self.assertTrue(bc.same_database(s("localhost", "Acc"), s("127.0.0.1:1541", "ACC")))
        self.assertFalse(bc.same_database(s("srv1", "Acc"), s("srv2", "Acc")))
        self.assertFalse(bc.same_database(s("srv1", "Acc"), FILE))

    def test_production_server_is_not_opened_for_copies(self):
        reset({"work": {"prod": True}, "c": {"copy": True}},
              [{"id": "work", "type": "server", "server": "srv", "ref": "A"}, {"id": "c", "type": "server", "server": "srv", "ref": "B"}])
        b.allowed_base("work", prod=True)
        with self.assertRaisesRegex(b.BridgeError, "не в списку дозволених"):
            b.allowed_base("c")
        edit(lambda cfg, reg: bc.apply(cfg, reg, "work", {"server": "srv2"}))
        self.assertEqual(bc.load()[0]["servers"], [])

    def test_snapshot_of_production_waits_for_human(self):
        db_file()
        prod()
        r = run(b.base_snapshot("work", wait=0))
        self.assertTrue(r.get("needs_approval"), r)
        self.assertEqual(snap.listing(bc.load()[0], {"id": "work", **FILE}), [])
        bc.resolve_request(r["request"], True)
        self.assertEqual(run(b.base_snapshot("work", wait=30))["state"], "done")
        self.assertEqual(T.reqs()[0]["status"], "used")

    def test_project_files_are_for_copies(self):
        prod()
        self.assertIn("error", run(b.settings_project_files("work", wait=1)))


class Entry(unittest.TestCase):
    def bad(self, items, text, **kw):
        with self.assertRaisesRegex(entry.EntryError, text):
            entry.check_items(items, **kw)

    def test_only_catalogs_and_documents(self):
        for full in ("РегистрСведений.Курсы", "Константа.Х", "Справочник", "Справочник.Х.У", "Catalog.X; DROP"):
            with self.assertRaises(entry.EntryError, msg=full):
                entry.check_items([{"create": full, "fields": {"Наименование": "а"}}])

    def test_allow_list(self):
        for full, ok in (("Документ.Счет", True), ("Справочник.Товары", False), ("Справочник.Клиенты", True)):
            self.assertEqual(entry.allowed_by_list(full, "Документ.*, справочник.клиенты"), ok, full)
        self.bad([{"create": "Справочник.Товары", "fields": {"Наименование": "а"}}], "дозволила", allow="Документ.*")

    def test_posting_needs_right(self):
        it = [{"create": "Документ.Счет", "fields": {}, "post": True}]
        self.bad(it, "провод", may_post=False)
        entry.check_items(it, may_post=True)

    def test_new_reference_must_exist_earlier(self):
        self.bad([{"create": "Документ.Счет", "fields": {"Контрагент": {"$new": "к1"}}}], "к1")
        rows = entry.check_items([{"create": "Справочник.К", "as": "к1", "fields": {"Наименование": "а"}},
                                  {"create": "Документ.Счет", "fields": {"Контрагент": {"$new": "к1"}}}])
        self.assertEqual(len(rows), 2)

    def test_document_by_number_and_date(self):
        ref = {"$ref": "Документ.Счет", "number": "1", "date": "2026-01-31"}
        entry.check_items([{"update": ref, "fields": {"Сумма": 1}}])
        self.bad([{"update": {**ref, "date": "31.01.2026"}, "fields": {"Сумма": 1}}], "date")
        self.bad([{"update": {"$ref": "Документ.Счет", "date": "2026-01-31"}, "fields": {"Сумма": 1}}], "")

    def test_similar_names(self):
        self.assertEqual(entry._near("Клиент", ["Клієнт", "Сума", "Дата"]), ["Клієнт"])
        self.assertEqual(entry._near("Абракадабра", ["Клієнт", "Сума"]), [])

    def test_size_limits(self):
        self.bad([], "список")
        self.bad([{"create": "Справочник.К", "fields": {"Наименование": "а"}}] * (entry.MAX_ITEMS + 1), "найбільше")

    def test_system_fields_are_closed(self):
        for f in ("Ссылка", "Проведен", "ПометкаУдаления"):
            with self.assertRaises(entry.EntryError, msg=f):
                entry.check_items([{"create": "Документ.Счет", "fields": {f: True}}])


class Snapshots(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(TMP / "_Знімки", ignore_errors=True)
        self.f = db_file()
        self.v = {"id": "c", "copy": True, **FILE}

    def test_restore_and_back(self):
        a = snap.create({}, self.v, "перед пробою")
        db_file(b"1" * 9000)
        r = snap.restore({}, self.v, a["id"])
        self.assertEqual(self.f.stat().st_size, 5008)
        snap.restore({}, self.v, r["previous"]["id"])
        self.assertEqual(self.f.stat().st_size, 9008)
        self.assertEqual([x.name for x in self.f.parent.iterdir()], [snap.DB_FILE])

    def test_damaged_snapshot_changes_nothing(self):
        a = snap.create({}, self.v)
        Path(a["file"]).write_bytes(snap.MAGIC + b"2" * 5000)
        was = self.f.read_bytes()
        with self.assertRaisesRegex(snap.SnapshotError, "пошкоджено"):
            snap.restore({}, self.v, "last")
        self.assertEqual(self.f.read_bytes(), was)
        self.assertEqual(len(snap.listing({}, self.v)), 1)

    def test_busy_base_is_refused(self):
        with open(self.f, "r+b"):
            with self.assertRaisesRegex(snap.SnapshotError, "зайнятий"):
                snap.create({}, self.v)
        self.assertEqual(snap.listing({}, self.v), [])

    def test_prune_keeps_marked_and_manual(self):
        kept = snap.create({}, self.v, keep=True)["id"]
        ids = [snap.create({}, self.v, str(i))["id"] for i in range(3)]
        for _ in range(2):
            snap.restore({}, self.v, kept)
        left = snap.listing({}, self.v)
        self.assertEqual({x["id"] for x in left if not x["auto"]}, {kept, *ids[1:]})
        self.assertEqual(len([x for x in left if x["auto"]]), 1)

    def test_refresh_source_checks(self):
        junk = TMP / "x.1CD"
        junk.write_bytes(b"not a base")
        for src, text in ((str(self.f), "самої копії"), (str(TMP / "ib"), "самої копії"), ("rel.dt", "повний шлях"), (str(junk), "не файл бази")):
            with self.assertRaisesRegex(snap.SnapshotError, text):
                snap.check_source(self.v, src)
        zip_ = TMP / "x.zip"
        zip_.write_bytes(b"PK")
        with self.assertRaisesRegex(snap.SnapshotError, "розпакуйте"):
            snap.check_source(self.v, str(zip_))

    def test_refresh_keeps_previous_state(self):
        new = TMP / "fresh" / snap.DB_FILE
        new.parent.mkdir(exist_ok=True)
        new.write_bytes(snap.MAGIC + b"3" * 100)
        r = snap.refresh({}, self.v, str(new.parent))
        self.assertEqual(self.f.read_bytes(), new.read_bytes())
        self.assertEqual(Path(r["previous"]["file"]).stat().st_size, 5008)

    def test_server_base(self):
        with self.assertRaisesRegex(snap.SnapshotError, "COPY_ONLY"):
            snap.db_file({"id": "s", "type": "server", "server": "x", "ref": "y"})

    def test_delete_only_exact_id(self):
        a = snap.create({}, self.v)
        for bad in ("last", "", "..", "..\\ib"):
            with self.assertRaises(snap.SnapshotError):
                snap.delete({}, self.v, bad)
        snap.delete({}, self.v, a["id"])
        self.assertEqual(snap.listing({}, self.v), [])

    def test_other_bridge_is_asked_to_release(self):
        reset({"c": {"copy": True}}, [{"id": "c", **FILE}])
        cfg, path = bc.load()
        with mock.patch.dict(b._connections, {"c": object()}), mock.patch.dict(b._opened, {"c": time.time() - 5}):
            self.assertEqual(b._release_asked(), [])
            bc.ask_release(cfg, path, "c")
            self.assertEqual(b._release_asked(), ["c"])

    def test_restore_from_chat_waits_for_human(self):
        reset({"c": {"copy": True}}, [{"id": "c", **FILE}])
        a = snap.create(bc.load()[0], self.v)
        r = run(b.base_snapshot("c", "restore", wait=0))
        self.assertTrue(r.get("needs_approval"), r)
        self.assertEqual(run(b.base_snapshot("c", "restore", wait=0))["request"], r["request"])
        bc.resolve_request(r["request"], False)
        self.assertIn("відхилила", run(b.base_snapshot("c", "restore", snapshot=a["id"], wait=0))["error"])


class Package(unittest.TestCase):
    def test_changes_become_objects(self):
        src = TMP / "src"
        (src / "Documents").mkdir(parents=True, exist_ok=True)
        (src / "Documents" / "Счет.xml").write_text(
            "<Synonym><v8:item><v8:lang>uk</v8:lang><v8:content>Рахунок</v8:content></v8:item></Synonym>", encoding="utf-8")
        got = pk.describe(src, [("M", "Documents/Счет/Ext/ObjectModule.bsl"), ("M", "Documents/Счет/Forms/Ф/Ext/Form/Module.bsl"),
                                ("A", "Reports/Новый.xml"), ("M", "Configuration.xml"), ("M", "Ext/ManagedApplicationModule.bsl")], b.MD_FOLDERS)
        by = {o["object"]: o for o in got}
        self.assertEqual(by["Document.Счет"]["title"], "Рахунок")
        self.assertEqual(by["Document.Счет"]["parts"], ["модуль обʼєкта", "форма Ф"])
        self.assertEqual(by["Report.Новый"]["status"], "новий")
        self.assertIn("Configuration", by)

    def test_page_escapes_and_archive_is_complete(self):
        reset({"c": {"copy": True, "dev": {"project_dir": str(TMP / "p")}}}, [{"id": "c", **FILE}])
        (TMP / "p" / "epf").mkdir(parents=True, exist_ok=True)
        (TMP / "p" / "epf" / "Друк.epf").write_bytes(b"epf")
        r = run(b.client_package("c", "Друк <рахунку>", epf=["Друк.epf"], notes=["Новий <b>рядок</b>"]))
        page = Path(r["guide"]).read_text(encoding="utf-8")
        self.assertNotIn("<b>рядок", page)
        self.assertIn("Зробіть резервну копію", page)
        self.assertEqual({Path(n).name for n in zipfile.ZipFile(r["zip"]).namelist()}, {"Друк.epf", "Інструкція.html", "package.json"})

    def test_nothing_to_pack(self):
        reset({"c": {"copy": True}}, [{"id": "c", **FILE}])
        self.assertIn("нема що пакувати", run(b.client_package("c", "x"))["error"])
        self.assertIn("error", run(b.client_package("c", "x", from_commit="--output=x")))


class Renamed(unittest.TestCase):
    def test_old_names_still_work(self):
        names = {t.name for t in run(b.mcp.list_tools())}
        for old, (new, extra) in b.RENAMED.items():
            self.assertNotIn(old, names)
            self.assertIn(new, names)
            props = next(t for t in run(b.mcp.list_tools()) if t.name == new).inputSchema["properties"]
            self.assertLessEqual(set(extra), set(props), old)

    def test_old_call_reaches_new_tool(self):
        reset()
        run(b.mcp.call_tool("settings_add_base", {"base": "demo", "fields": FILE}))
        self.assertEqual(T.reqs("pending")[0]["base"], "demo")
        run(b.mcp.call_tool("open_panel", {"page": "log"}))
        self.assertEqual(T.OPENED[-1], "log")

    def test_bypass_skills_are_not_copied(self):
        root, cc = TMP / "sk", TMP / "cc" / ".claude" / "skills"
        for n in ("db-run", "web-publish", "form-edit", "db-own"):
            (root / n).mkdir(parents=True, exist_ok=True)
            (root / n / "SKILL.md").write_text("x", encoding="utf-8")
            if n != "db-own":
                (cc / n).mkdir(parents=True, exist_ok=True)
                (cc / n / "SKILL.md").write_text("x", encoding="utf-8")
        pr._drop_bypass(root, TMP / "cc")
        self.assertEqual({x.name for x in root.iterdir()}, {"form-edit", "db-own"})
        self.assertTrue((cc / "db-run").exists())

    def test_testrunner_off_and_back(self):
        p = TMP / "proj"
        p.mkdir(exist_ok=True)
        reset({"c": {"copy": True, "config_access": "load", "dev": {"project_dir": str(p)}}}, [{"id": "c", **FILE}])
        f = p / ".mcp.json"
        f.write_text(json.dumps({"mcpServers": {"yaxunit-runner": {"command": "java", "args": ["-jar", "x.jar"]}, "other": {"command": "y"}}}), encoding="utf-8")
        run(b.settings_project_files("c", testrunner=False))
        self.assertEqual(list(json.loads(f.read_text(encoding="utf-8"))["mcpServers"]), ["other"])
        r = run(b.settings_project_files("c", testrunner=True))
        self.assertNotIn("error", r)
        e = json.loads(f.read_text(encoding="utf-8"))["mcpServers"]["yaxunit-runner"]
        self.assertTrue(tr.is_wrapped(e) and "x.jar" in e["args"])


def tearDownModule():
    b._executor.shutdown(wait=True)
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
