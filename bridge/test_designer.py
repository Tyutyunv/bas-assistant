"""Операції Конфігуратора без 1С: стислі відповіді, етапи, таймаут перевірки, повтор після 0xC0000005."""
import asyncio
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import bas_bridge as b

TMP = Path(tempfile.mkdtemp(prefix="bas-designer-"))


def run(coro):
    return asyncio.run(coro)


class Helpers(unittest.TestCase):
    def test_file_to_object_name(self):
        self.assertEqual(b._file_object("Reports/Х/Forms/Ф/Ext/Form.xml"), "Report.Х.Form.Ф")
        self.assertEqual(b._file_object("CommonModules/М/Ext/Module.bsl"), "CommonModule.М")
        self.assertEqual(b._file_object("Documents/Д/Templates/Т.xml"), "Document.Д.Template.Т")
        self.assertEqual(b._file_object("Configuration.xml"), "Configuration")
        self.assertEqual(b._file_object("Невідоме/Х.xml"), "")
        self.assertEqual(b._verify_files(["Reports/Х/Forms/Ф/Ext/Form.xml"]),
                         ["Reports/Х/Forms/Ф/Ext/Form.xml", "Reports/Х/Forms/Ф/Ext/Form/Module.bsl"])

    def test_dump_children_from_config_dump_info(self):
        info = TMP / "ConfigDumpInfo.xml"
        info.write_text('<Metadata name="Report.Х" id="1"/><Metadata name="Report.Х.Form.Ф" id="2"/>'
                        '<Metadata name="Report.Х.Template.Т" id="3"/><Metadata name="Report.Х.Attribute.А" id="4"/>'
                        '<Metadata name="Report.Y.Form.Ф" id="5"/>', encoding="utf-8")
        self.assertEqual(b._dump_children_info(info, ["Report.Х"]), ["Report.Х.Form.Ф", "Report.Х.Template.Т"])

    def test_epf_prepare_fixes_copy_only(self):
        src = TMP / f"epf-{time.time_ns()}"
        (src / "Звіт" / "Forms").mkdir(parents=True)
        root = src / "Звіт.xml"
        root.write_text("<ExternalReport><Properties><Name>Звіт</Name>\n<VariantsStorage>SettingsStorage.Х"
                        "</VariantsStorage></Properties></ExternalReport>", encoding="utf-8-sig")
        (src / "Звіт" / "Forms" / "Ф.xml").write_text("<v8:Type>cfg:ReportObject.Звіт</v8:Type>", encoding="utf-8")
        built, fixes = b._epf_prepare(root, src / "work")
        self.assertEqual(len(fixes), 2, fixes)
        self.assertIn("VariantsStorage/>", built.read_text(encoding="utf-8-sig"))
        self.assertIn("ExternalReportObject.Звіт", (src / "work" / "Звіт" / "Forms" / "Ф.xml").read_text(encoding="utf-8"))
        self.assertIn("SettingsStorage.Х", root.read_text(encoding="utf-8-sig"))  # вихідний файл не чіпали
        clean = src / "Чистий.xml"
        clean.write_text("<ExternalDataProcessor><Name>Чистий</Name></ExternalDataProcessor>", encoding="utf-8")
        self.assertEqual(b._epf_prepare(clean, src / "work2"), (clean, []))

    def test_cc_patch_common_pictures_and_config_src(self):
        import bas_cc_patch as cp
        stub = ("import os, re\n\ndef write_common_module_stubs(cfg_dir, ns_decl, common_modules):\n    pass\n\n"
                "def main():\n    common_modules = scan_common_modules(args.SourceDir, args.ConfigSrc)\n"
                "    need_cfg = has_ref_types or embed_requested or len(common_modules) > 0\n"
                "    if need_cfg:\n        child_xml = ''\n"
                "        for cm_name in common_modules:\n            child_xml += 'x'\n"
                "        write_common_module_stubs(cfg_dir, ns_decl, common_modules)\n")
        new, st = cp.patch_text(stub.replace("\n", "\r\n"))
        self.assertEqual(st, "applied")
        self.assertIn("\r\n", new)  # кінці рядків файлу зберігаються
        compile(new, "stub", "exec")
        self.assertIn("write_common_picture_stubs(cfg_dir, ns_decl, common_pictures, args.ConfigSrc)", new)
        self.assertEqual(cp.patch_text(new)[1], "already")  # повторно не накладається
        self.assertTrue(cp.patch_text("def main():\n    pass\n")[1].startswith("error"))  # upstream переписали
        build = ("    check_config_src = resolve_config_src(args) if check_list else None\n"
                 "        if embed and check_config_src:\n")
        nb, st = cp.patch_build_text(build)
        self.assertEqual(st, "applied")
        self.assertIn("if (check_list or args.ConfigSrc)", nb)
        self.assertEqual(cp.patch_build_text(nb)[1], "already")
        root = TMP / f"cc-{time.time_ns()}"
        d = root / ".claude" / "skills" / "epf-build" / "scripts"
        d.mkdir(parents=True)
        (d / "stub-db-create.py").write_text(stub, encoding="utf-8")
        (d / "epf-build.py").write_text(build, encoding="utf-8")
        self.assertEqual(cp.status(root), "НЕ накладено")
        self.assertEqual(set(cp.patch_tree(root).values()), {"applied"})
        self.assertEqual(cp.status(root), "накладено")

    def test_epf_explain_names_missing_objects(self):
        src = TMP / f"epfx-{time.time_ns()}"
        (src / "Обр" / "Forms" / "Ф" / "Ext").mkdir(parents=True)
        root = src / "Обр.xml"
        root.write_text("<ExternalDataProcessor/>", encoding="utf-8")
        (src / "Обр" / "Forms" / "Ф" / "Ext" / "Form.xml").write_text(
            "<xr:Ref>StyleItem.ВажныйЦвет</xr:Ref><xr:Ref>CommonPicture.Успешно32</xr:Ref>", encoding="utf-8")
        log = "Исключение XDTO при чтении CommonPicture.Успешно32\nError: платформа не приняла исходники"
        why = b._epf_explain(root, log)
        self.assertTrue(any(w.startswith("StyleItem.ВажныйЦвет") for w in why), why)
        self.assertTrue(any(w.startswith("CommonPicture.Успешно32") for w in why), why)
        self.assertEqual(b._epf_explain(root, "Error: module syntax"), [])

    def test_epf_build_passes_config_src_without_check(self):
        proj = TMP / f"proj-{time.time_ns()}"
        (proj / "src" / "cf").mkdir(parents=True)
        (proj / "src" / "cf" / "Configuration.xml").write_text("<x/>", encoding="utf-8")
        with mock.patch.object(b, "_cc_script", lambda n: Path("epf-build.py")):
            cmd = b._epf_build_cmd({"project_dir": str(proj)}, "1cv8", proj / "a.xml", proj / "a.epf", False)
        self.assertIn("-ConfigSrc", cmd)
        self.assertEqual(cmd[cmd.index("-Checks") + 1], "off")

    def test_write_ops_detection(self):
        self.assertTrue(b.WRITE_OPS.search("Об = Д.ПолучитьОбъект(); Об.Записать();"))
        self.assertTrue(b.WRITE_OPS.search("Об.Write(DocumentWriteMode.Posting)"))
        self.assertIsNone(b.WRITE_OPS.search("Результат = Справочники.Х.НайтиПоКоду(\"1\").Наименование;"))

    def preview(self, code, test=False, **res):
        full = {"success": True, "dry_run": True, "result": "", "error": "", "messages": "", "safe_mode": True, **res}
        db = {"access": "data", "confirm": "none"}
        with mock.patch.object(b, "allowed_base", lambda *a: ({}, db)), mock.patch.object(b, "audit", lambda r: None), \
                mock.patch.object(b, "_fingerprint", lambda d: "fp"), \
                mock.patch.object(b, "_exec", lambda *a, **k: dict(full)):
            return asyncio.run(b.preview_code("x", code, test=test))

    def test_read_only_follows_the_event_log(self):
        call = "Обр = Обработки.Імпорт.Создать(); Обр.Завантажити();"  # запис усередині конфігурації
        r = self.preview(call, data_written=["Документ.Х: створено 2"])
        self.assertNotIn("read_only", r)
        self.assertNotIn("лише читає", r["next"])
        self.assertTrue(self.preview(call, data_written=[])["read_only"])
        r = self.preview(call)  # журнал недоступний
        self.assertNotIn("read_only", r)
        self.assertIn("невідомо", r["next"])
        self.assertNotIn("read_only", self.preview('ХранилищеОбщихНастроек.Сохранить("а", "б", 1);', data_written=[]))

    def test_test_run_cannot_be_applied(self):
        before = set(b._pending)
        r = self.preview("Об.Записать();", test=True, data_written=["Документ.Х: створено 1"])
        self.assertTrue(r["success"] and r["test"], r)
        self.assertNotIn("change_id", r)
        self.assertEqual(set(b._pending), before)
        self.assertIn("change_id", self.preview("Об.Записать();"))

    def exec_answer(self, **ans):
        full = {"Успех": False, "Пробно": True, "Результат": "", "Ошибка": "", "Сообщения": "", "БезопасныйРежим": True,
                "ТранзакцияНарушена": False, "ЖурналОшибок": "", "ЖурналПрочитан": True, "Записано": "", **ans}
        epf = mock.Mock()
        epf.ВыполнитьКод.return_value = mock.Mock(**full)
        with mock.patch.object(b, "_exec_epf", lambda *a: epf):
            return b._exec("x", {}, "код", True)

    def test_hidden_posting_reason_is_explained(self):
        err = "Не вдалося провести \"Документ 1\"!"
        self.assertIn("post_test", self.exec_answer(Ошибка=err).get("warning", ""))
        self.assertIn("post_test", self.exec_answer(Успех=True, Результат=err).get("warning", ""))
        self.assertNotIn("warning", self.exec_answer(Ошибка=err, Сообщения="Не заповнено договір"))
        self.assertIn("приберіть Попытка", self.exec_answer(Ошибка="вже відбувалися помилки").get("warning", ""))

    def test_xml_is_compared_by_content(self):
        import bas_xmldiff as x
        ns = 'xmlns:s="urn:s" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"'
        d = lambda p, q: x.differences(x.parse(p.encode()), x.parse(q.encode()))  # noqa: E731
        self.assertEqual(d(f'<S {ns}><s:a>1</s:a><s:b xsi:type="s:T">2</s:b><Comment/></S>',
                           '<S xmlns:q="urn:s" xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n'
                           '  <q:b xsi:type="q:T">2</q:b>\n  <q:a>1</q:a>\n</S>'), [])
        items = '<Form><ChildItems><Button name="А"/><Label name="Б"/></ChildItems></Form>'
        swapped = '<Form><ChildItems><Label name="Б"/><Button name="А"/></ChildItems></Form>'
        self.assertTrue(d(items, swapped))  # порядок елементів форми має значення
        self.assertTrue(d("<A><i>1</i><i>2</i></A>", "<A><i>2</i><i>1</i></A>"))
        r = d("<A><p><v>1</v></p><n>x</n></A>", "<A><p><v>2</v></p><n>x</n></A>")
        self.assertEqual(len(r), 1)
        self.assertIn("A/p[1]/v[1]", r[0])
        plan = "<ExchangePlanContent><Item><M>{}</M></Item><Item><M>{}</M></Item></ExchangePlanContent>"
        self.assertEqual(d(plan.format("А", "Б"), plan.format("Б", "А")), [])
        bar = '<Form><AutoCommandBar name="П" id="-1">{}</AutoCommandBar></Form>'
        self.assertEqual(d(bar.format("<Autofill>true</Autofill>"), bar.format("")), [])
        self.assertTrue(d(bar.format("<Autofill>false</Autofill>"), bar.format("")))
        self.assertTrue(d("<Table><Autofill>true</Autofill></Table>", "<Table/>"))

    def test_load_accepts_git_diff_list(self):
        import subprocess
        proj = TMP / f"gd-{time.time_ns()}"
        src = proj / "src" / "cf"
        for rel in ("Reports/Х/Templates/М/Ext/Template.xml", "Reports/Х/Templates/М/Ext/Template/ru.html",
                    "Catalogs/Старий.xml", "Configuration.xml", "Ext/SessionModule.bsl", "NOTES.md",
                    "Catalogs/нотатки.txt"):
            (src / rel).parent.mkdir(parents=True, exist_ok=True)
            (src / rel).write_text("x", encoding="utf-8")
        (proj / "README.md").write_text("x", encoding="utf-8")
        for a in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "1"]):
            subprocess.run(["git", "-C", str(proj), *a], check=True, stdin=subprocess.DEVNULL)
        (src / "Catalogs/Старий.xml").unlink()
        lst, skipped = b._load_files(src, proj, ["src/cf/Reports/Х/Templates/М/Ext/Template/ru.html", "README.md",
                                                 "src/cf/ConfigDumpInfo.xml", "src/cf/Catalogs/Старий.xml",
                                                 "src/cf/Catalogs/Одрук.xml", "src/cf/NOTES.md",
                                                 "src/cf/Catalogs/нотатки.txt"])
        self.assertEqual(lst, ["Reports/Х/Templates/М/Ext/Template/ru.html", "Catalogs/Одрук.xml"])
        self.assertEqual(len(skipped), 5)
        self.assertEqual(b._form_parts(src, lst[:1])[0], ["Reports/Х/Templates/М/Ext/Template.xml"])
        self.assertEqual(b._form_parts(src, ["Ext/SessionModule.bsl", "Configuration.xml"])[0], ["Configuration.xml"])
        self.assertEqual(b._form_parts(src, ["Ext/SessionModule.bsl"])[0], ["Ext/SessionModule.bsl"])  # далі — помилка

    def test_relative_dir_is_inside_project(self):
        v = {"project_dir": str(TMP / "pr")}
        self.assertEqual(b._dev_dir(v, "src/tmp", ""), TMP / "pr" / "src" / "tmp")
        self.assertEqual(b._dev_dir(v, "", "Р"), TMP / "pr" / "src" / "cfe" / "Р")
        with self.assertRaises(b.BridgeError):
            b._dev_dir({}, "", "")

    def test_ref_params(self):
        c = mock.Mock()
        c.ПредопределенноеЗначение.side_effect = lambda n: "→" + n
        self.assertEqual(b._query_param(c, {"$ref": "ПланСчетов.Хозрасчетный.Товары"}), "→ПланСчетов.Хозрасчетный.Товары")
        b.check_params({"С": [{"$ref": "Справочник.Х", "uuid": "0a1b2c3d-0000-0000-0000-000000000001"}]})
        for bad in ({"$ref": "Х"}, {"$ref": "Справочник.Х"}, {"$ref": "А.Б.В", "uuid": "1"}, {"$ref": "А.Б.В", "з": 1}):
            with self.assertRaises(b.BridgeError):
                b.check_params({"С": bad})

    def test_near_names(self):
        names = ["СчетаУчетаРасчетовСКонтрагентами", "КурсыВалют", "ЦеныНоменклатуры"]
        self.assertEqual(b._near("СчетаРасчетовСКонтрагентами", names)[0], "СчетаУчетаРасчетовСКонтрагентами")
        self.assertEqual(b._near("ЩосьЗовсімІнше", names), [])

    def test_params_file_only_from_project(self):
        proj = TMP / f"pf-{time.time_ns()}"
        proj.mkdir()
        (proj / "д.json").write_text('{"А": 1, "Б": 2}', encoding="utf-8")
        (proj / "x.xml").write_text("<x/>", encoding="utf-8")
        with mock.patch.object(b, "_view_of", lambda base: {"project_dir": str(proj), "exchange_dir": ""}):
            self.assertEqual(b._with_params_file("t", {"Б": 3}, "д.json"), {"А": 1, "Б": 3})
            self.assertEqual(b._with_params_file("t", None, "x.xml"), {"Текст": "<x/>"})
            for bad in ("../" + proj.name + "x", str(Path(b.__file__))):
                with self.assertRaises(b.BridgeError):
                    b._with_params_file("t", None, bad)

    def test_epf_sources_from_other_projects(self):
        own, other = TMP / "own", TMP / "other"
        with mock.patch.object(b, "load_config", lambda: {"bases": {"o": {"copy": True, "dev": {"project_dir": str(other)}}}}), \
                mock.patch("tempfile.gettempdir", lambda: str(TMP / "tmpdir")):
            v = {"project_dir": str(own)}
            self.assertTrue(b._in_project(v, str(other / "src"), "x", others=True))
            self.assertTrue(b._in_project(v, str(TMP / "tmpdir" / "a"), "x", others=True))
            for path, others in ((str(other / "src"), False), (str(TMP / "third"), True), ("../third", True)):
                with self.assertRaises(b.BridgeError):
                    b._in_project(v, path, "x", others=others)

    def test_window_opened_from_the_launcher_list(self):
        app = TMP / "appdata"
        (app / "1C" / "1CEStart").mkdir(parents=True, exist_ok=True)
        (app / "1C" / "1CEStart" / "ibases.v8i").write_text(
            '[Моя копія]\nConnect=File="D:\\Бази\\Х";\n[Сервер]\nConnect=Srvr="s1";Ref="db";\n', encoding="utf-8-sig")
        with mock.patch.dict(b.os.environ, {"APPDATA": str(app)}):
            self.assertEqual(b._launcher_names({"path": "D:\\Бази\\Х\\"}), ["Моя копія"])
            self.assertEqual(b._launcher_names({"server": "S1", "ref": "DB"}), ["Сервер"])

    def test_written_summary(self):
        self.assertEqual(b._written("New|Справочник.Х|2\nPost|Документ.У|1\n"),
                         ["Документ.У: проведено 1", "Справочник.Х: створено 2"])

    def test_resolve_base_by_name_and_path(self):
        cfg = {"bases": {"business-automation-software-f": {"name": "Бухгалтерія (копія)", "copy": True}}}
        reg = {"business-automation-software-f": {"path": "D:\\Бази\\Бух"}}
        with mock.patch.object(b, "load_config", lambda: cfg), mock.patch.object(b, "registry_bases", lambda c: reg):
            for name in ("Бухгалтерія", "бухгалтерія (копія)", "D:/Бази/Бух/", "business-automation-software-f"):
                self.assertEqual(b.resolve_base(name), "business-automation-software-f", name)
            self.assertEqual(b.resolve_base("Невідома"), "Невідома")
            with self.assertRaises(b.BridgeError) as e:
                b.allowed_base("Невідома")
            self.assertIn("business-automation-software-f (Бухгалтерія (копія))", str(e.exception))

    def test_form_module_is_replaced_by_form_xml(self):
        src = TMP / "cf"
        (src / "DataProcessors/X/Forms/Ф/Ext/Form").mkdir(parents=True, exist_ok=True)
        (src / "DataProcessors/X/Forms/Ф/Ext/Form.xml").write_text("x", encoding="utf-8")
        lst, rep = b._form_parts(src, ["DataProcessors/X/Forms/Ф/Ext/Form/Module.bsl",
                                       "DataProcessors/X/Forms/Ф/Ext/Form.xml", "Catalogs/Y.xml"])
        self.assertEqual(lst, ["DataProcessors/X/Forms/Ф/Ext/Form.xml", "Catalogs/Y.xml"])
        self.assertEqual(len(rep), 1)
        with self.assertRaises(b.BridgeError):
            b._form_parts(src, ["Catalogs/Z/Forms/F/Ext/Form/Module.bsl"])

    def test_load_summary(self):
        text = "Новий об’єкт: Обработка.А\nОб’єкт змінено: Б\nОб’єкт змінено: В\nРеєстрацію змінено: Г\nІнше"
        summary, new, rest = b._load_summary(text)
        self.assertEqual(summary, {"нових": 1, "змінених": 2, "реєстрацію змінено": 1})
        self.assertEqual(new, ["Обработка.А"])
        self.assertEqual(rest, "Інше")

    def test_check_without_baseline_returns_only_count(self):
        job = {}
        b._summarize_check(job, "Ошибка 1\nОшибка 2\n", False, "compare", TMP / "none.json")
        self.assertEqual((job["errors_total"], job["errors"], job["log_lines"]), (2, [], 2))
        self.assertIn("baseline=\"save\"", job["baseline"])
        job = {}
        b._summarize_check(job, "Ошибка 1\nОшибка 2\n", False, "ignore", TMP / "none.json", limit=1)
        self.assertEqual((job["errors"], job["errors_more"]), (["Ошибка 1"], 1))

    def test_killed_check_is_explained(self):
        job = {}
        b._summarize_check(job, "", False, "compare", TMP / "none.json", code=1)
        self.assertIn("кодом 1", job["result"])

    def test_check_timeout_from_history(self):
        logs = TMP / "logs1"
        logs.mkdir(exist_ok=True)
        self.assertEqual(b._check_timeout(logs, "k", 0)[0], b.CHECK_TIMEOUT_DEFAULT)
        b._remember_run(logs, "k", 300, 92)
        self.assertEqual(b._check_timeout(logs, "k", 0)[0], 900)
        self.assertEqual(b._check_timeout(logs, "k", 120)[0], 120)
        self.assertEqual(b._typical(logs, "k")["lines"], 92)

    def test_post_test_list_and_log(self):
        uid = "0A1B2C3D-0000-0000-0000-000000000001"
        self.assertEqual(b._post_list([f"Документ.Реализация:{uid}", f"Реализация|{uid}"]),
                         [("Реализация", uid.lower())])  # дублікати прибрано, регістр UUID однаковий
        with self.assertRaises(b.BridgeError):
            b._post_list(["Реализация 123"])
        rows = b._post_parse("СТАРТ\n1\tOK\tР|1\tДок 1\t\n2\tERROR\tР|2\tДок 2\tНема залишку\nИТОГ\t1\t1")
        s = b._post_summary(rows)
        self.assertEqual((s["total"], s["ok"], s["errors_count"]), (2, 1, 1))
        self.assertEqual(s["errors"][0]["error"], "Нема залишку")

    def test_post_code_answer(self):
        def view(row, platform=""):
            log = TMP / f"pc-{time.time_ns()}.log"
            log.write_text("СТАРТ\n" + row, encoding="utf-8")
            Path(str(log)[:-4] + ".platform.log").write_text(platform, encoding="utf-8")
            data = TMP / "code.txt"
            data.write_text("x", encoding="utf-8")
            r = b._post_view({"state": "done", "post_code": True, "post_files": [str(data)], "log_file": str(log)}, {})
            self.assertFalse(data.exists())  # код і дані в каталозі обміну не лишаються
            return r
        r = view("1\tERROR\tкод\t\tНе вдалося провести", "BAS-DOC 1\nНе заповнено Організація\nBAS-DOC-END")
        self.assertFalse(r["success"])
        self.assertIn("Не заповнено Організація", r["error"])
        self.assertIn("rolled_back", r)
        r = view("1\tERROR\tкод\t\tBAS-TX код завершив транзакцію")
        self.assertTrue(r["data_may_have_changed"])
        self.assertNotIn("rolled_back", r)
        self.assertFalse(view("")["success"])

    def test_query_hints(self):
        h = " ".join(b._query_hints("ВЫБРАТЬ 1 КАК Вид, 2 КАК ПО", "{(1, 26)}: Очікується ім`я\nВЫБРАТЬ 1 КАК Вид, 2 КАК <<?>>ПО"))
        self.assertIn("псевдонім ПО", h)
        # «КАК С» дозволено, а помилка — у склеюванні переліку з рядком: про псевдонім ні слова
        h = " ".join(b._query_hints("ВЫБРАТЬ Д.ВидОперации + \" т\" КАК С ИЗ Документ.Х КАК Д",
                                    "{(1, 9)}: Неправильні параметри \"+\"\nВЫБРАТЬ <<?>>Д.ВидОперации + \" т\""))
        self.assertNotIn("псевдонім", h)
        self.assertIn("операнди «+»", h)
        self.assertEqual(b._query_hints("ВЫБРАТЬ 1 КАК ИЗ", "Синтаксична помилка без позиції"), [])
        self.assertIn("ПОДОБНО", " ".join(b._query_hints("ГДЕ Т.ИмяПредопределенныхДанных ПОДОБНО \"%А%\"", "")))
        self.assertIn("ПРЕДСТАВЛЕНИЕ", " ".join(b._query_hints("ВЫБРАТЬ ПРЕДСТАВЛЕНИЕ(Т.Ссылка) + \"x\"", "")))
        self.assertIn("ВЫРАЗИТЬ", " ".join(b._query_hints("ГДЕ Т.Коммент = &К", "Неограниченной длины строки")))
        self.assertEqual(b._query_hints("ВЫБРАТЬ Т.Код КАК Код ИЗ Справочник.Х КАК Т", "щось"), [])

    def test_git_identity_is_set_only_locally_and_only_if_missing(self):
        import os
        import subprocess
        import bas_project
        repo = TMP / "repo"
        repo.mkdir(exist_ok=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        env = {**os.environ, "GIT_CONFIG_GLOBAL": str(TMP / "noglobal"), "GIT_CONFIG_NOSYSTEM": "1"}
        with mock.patch.dict(os.environ, env):
            self.assertIn("user.email", bas_project._git_identity(repo))
            self.assertEqual(bas_project._git_identity(repo), "")  # уже задано — не чіпаємо
            got = subprocess.run(["git", "-C", str(repo), "config", "--local", "user.email"], capture_output=True,
                                 text=True).stdout.strip()
        self.assertEqual(got, bas_project.GIT_EMAIL)

    def test_unknown_parameter_is_an_error(self):
        from mcp.server.fastmcp.exceptions import ToolError
        with self.assertRaises(ToolError) as e:
            run(b.mcp._tool_manager.call_tool("list_metadata", {"base": "x", "kind": "Обработки", "filter": "А"}))
        self.assertIn("mask", str(e.exception))


class Jobs(unittest.TestCase):
    """_designer_start з підміненим запуском 1С: скрипт Python пише журнал і завершується з потрібним кодом."""

    def setUp(self):
        self.logs = TMP / f"logs-{time.time_ns()}"
        self.logs.mkdir()
        self.plan = {}  # перший аргумент 1С → [(код, журнал, секунд)]; останній запис повторюється
        self.base_files = {}

    def fake_cmd(self, db, ops, log):
        queue = self.plan[ops[0]]  # за аргументом, не за порядком: середовище тестів інколи саме падає на старті
        code, text, sleep = queue.pop(0) if len(queue) > 1 else queue[0]
        dump = ""
        if ops[0] == "/DumpConfigToFiles":  # ніби вивантаження з бази: файли з self.base_files
            dump = "".join(f"p=pathlib.Path({ops[1]!r})/{k!r}; p.parent.mkdir(parents=True, exist_ok=True); "
                           f"p.write_text({v!r}, encoding='utf-8-sig'); " for k, v in self.base_files.items())
        script = (f"import time,sys,pathlib; pathlib.Path({str(log)!r}).write_text({text!r}, encoding='utf-8'); "
                  f"{dump}time.sleep({sleep}); sys.exit({code})")
        return [b.sys.executable, "-c", script]

    def start(self, kind, ops, **kw):
        with mock.patch.object(b, "_designer_cmd", self.fake_cmd), mock.patch.object(b.time, "sleep", lambda s: None):
            job = b._designer_start("t", kind, {"password": "pw"}, ops, self.logs, {}, **kw)
            return run(b._designer_wait(job, 60))

    def test_load_stages_and_summary(self):
        self.plan = {"/Load": [(0, "Новий об’єкт: А\nОб’єкт змінено: Б\n", 0)], "/UpdateDBCfg": [(0, "", 0)],
                     "/CheckModules": [(0, "", 0)]}
        r = self.start("load", ["/Load"], steps=[("load", ["/Load"]), ("update_db", ["/UpdateDBCfg"])],
                       check={"ops": ["/CheckModules", "-Server"], "baseline": "compare"})
        self.assertEqual((r["state"], r["stage"]), ("done", "done"), r)
        self.assertEqual(r["load_summary"]["нових"], 1)
        self.assertNotIn("log", r)
        self.assertEqual(r["check"]["result"], "помилок не виявлено")

    def test_partial_load_is_verified_against_base(self):
        src = TMP / f"src-{time.time_ns()}"
        form = "Reports/Х/Forms/Ф/Ext/Form.xml"
        for rel, text in ((form, "<Form>\n  <A/>\n</Form>"), ("Reports/Х/Forms/Ф/Ext/Form/Module.bsl", "Новий код\n"),
                          ("CommonModules/М/Ext/Module.bsl", "А = 1;\n")):
            (src / rel).parent.mkdir(parents=True, exist_ok=True)
            (src / rel).write_text(text, encoding="utf-8")
        # у базі: форма та сама (інакше відформатована), модуль форми старий, загального модуля немає
        self.base_files = {form: "<Form><A/></Form>", "Reports/Х/Forms/Ф/Ext/Form/Module.bsl": "Старий код"}
        self.plan = {"/Load": [(0, "", 0)], "/DumpConfigToFiles": [(0, "", 0)]}
        files = [form, "CommonModules/М/Ext/Module.bsl"]
        r = self.start("load", ["/Load"], steps=[("load", ["/Load"])])  # без звірки — пояснення, що її не було
        self.assertIn("звірки", r["load_note"])
        with mock.patch.object(b, "_designer_cmd", self.fake_cmd), mock.patch.object(b.time, "sleep", lambda s: None):
            job = b._designer_start("t", "load", {"password": "pw"}, ["/Load"], self.logs,
                                    {"files": files, "_verify": {"files": files, "src": str(src), "ext": ""}},
                                    steps=[("load", ["/Load"])])
            r = run(b._designer_wait(job, 60))
        v = r["verify"]
        self.assertEqual((v["checked"], v["same"]), (3, 1), v)
        self.assertIn("Старий код", v["differs"][0])
        self.assertEqual(v["missing_in_base"], ["CommonModules/М/Ext/Module.bsl"])
        self.assertIn("hint", r)
        self.assertNotIn("_verify", r)

    def test_known_errors_only_is_success(self):
        ops = ["/CheckModules", "-Server"]
        self.plan = {"/CheckModules": [(101, "Ошибка А\nОшибка Б\n", 0)]}
        self.assertEqual(self.start("check", ops, check={"ops": ops, "baseline": "save"})["state"], "done")
        r = self.start("check", ops, check={"ops": ops, "baseline": "compare"})
        self.assertEqual(r["state"], "done", r)
        self.assertIn("нових помилок немає", r["result"])
        self.assertNotIn("_compared", r)
        self.plan = {"/CheckModules": [(101, "Ошибка А\nОшибка Б\nОшибка В\n", 0)]}
        r = self.start("check", ops, check={"ops": ops, "baseline": "compare"})
        self.assertEqual((r["state"], r["errors"]), ("error", ["Ошибка В"]))
        self.plan = {"/CheckModules": [(-1, "Ошибка А\n", 0)]}  # платформа впала посередині — це не успіх
        self.assertEqual(self.start("check", ops, check={"ops": ops, "baseline": "compare"})["state"], "error")

    def test_wait_unlock_retries(self):
        self.plan = {"/Load": [(1, "Помилка блокування інформаційної бази: already locked", 0), (0, "", 0)]}
        self.assertEqual(self.start("load", ["/Load"], steps=[("load", ["/Load"])])["state"], "error")
        self.plan = {"/Load": [(1, "already locked", 0), (0, "", 0)]}
        with mock.patch.object(b, "_designer_cmd", self.fake_cmd), mock.patch.object(b.time, "sleep", lambda s: None):
            job = b._designer_start("t", "load", {}, ["/Load"], self.logs, {"_wait_unlock": 1}, steps=[("load", ["/Load"])])
            r = run(b._designer_wait(job, 60))
        self.assertEqual(r["state"], "done", r)
        self.assertNotIn("waiting_unlock", r)

    def test_descriptor_erased_by_platform_is_restored(self):
        out = TMP / f"dd-{time.time_ns()}"
        t = out / "Reports" / "Х" / "Templates"
        t.mkdir(parents=True)
        (out / "Reports" / "Х.xml").write_text("<Template>Є</Template>", encoding="utf-8")
        for n in ("Є", "Видалений"):
            (t / f"{n}.xml").write_text(n, encoding="utf-8")
        before = b._descriptors(out)
        for p in t.glob("*.xml"):
            p.unlink()
        self.assertEqual(b._lost_descriptors(out, before), ["Reports/Х/Templates/Є.xml"])
        self.base_files = {"Reports/Х/Templates/Є.xml": "свіжий"}
        self.plan = {"/Dump": [(0, "", 0)], "/DumpConfigToFiles": [(0, "", 0)]}
        with mock.patch.object(b, "_designer_cmd", self.fake_cmd):
            job = b._designer_start("t", "dump", {}, ["/Dump"], self.logs, {"dir": str(out), "_descriptors": before})
            r = run(b._designer_wait(job, 60))
        self.assertEqual(r["restored"], ["Reports/Х/Templates/Є.xml"], r)
        self.assertEqual((t / "Є.xml").read_text(encoding="utf-8-sig"), "свіжий")
        self.assertFalse((t / "Видалений.xml").exists())

    def test_access_violation_is_retried_once(self):
        self.plan = {"/Dump": [(-1073741819, "", 0), (0, "ok", 0)]}  # 0xC0000005
        r = self.start("dump", ["/Dump"])
        self.assertEqual(r["state"], "done", r)
        self.assertEqual(len(r["retried"]), 1)

    def test_crash_with_log_text_is_retried_on_load(self):
        self.plan = {"/Load": [(-1073741819, "Завантаження конфігурації...", 0), (0, "", 0)]}
        r = self.start("load", ["/Load"], steps=[("load", ["/Load"])])
        self.assertEqual(r["state"], "done", r)
        self.assertIn("load", r["retried"][0])
        self.assertIn("load_note", r)  # платформа не вивела рядків про зміни — це пояснено

    def test_hung_check_is_stopped(self):
        self.plan = {"/CheckModules": [(0, "рядок 1\n", 30)]}
        with mock.patch.object(b, "_check_timeout", lambda *a: (3, "тест")):
            r = self.start("check", ["/CheckModules", "-Server"],
                           check={"ops": ["/CheckModules", "-Server"], "baseline": "ignore"})
        self.assertEqual(r["state"], "check_timeout", r)
        self.assertIn("не завершилася", r["result"])

    def test_running_view_is_compact(self):
        self.plan = {"/Load": [(0, "a\nb\nОб’єкт змінено: x\nc\nd\n", 5)]}
        with mock.patch.object(b, "_designer_cmd", self.fake_cmd):
            job = b._designer_start("t", "load", {}, ["/Load"], self.logs, {"files": ["a"] * 17})
            end = time.time() + 20
            while not Path(job["log_file"]).exists() and time.time() < end:
                time.sleep(0.2)
            time.sleep(0.5)
            r = run(b._designer_wait(job, 0))
            self.assertEqual(r["state"], "running")
            self.assertEqual(r["stage"], "load")
            self.assertEqual(r["files_count"], 17)
            self.assertEqual(r["log_tail"], ["b", "c", "d"])
            self.assertNotIn("_live_log", r)
            run(b._designer_wait(job, 30))


def _writable(func, path, _exc):  # обʼєкти git мають позначку «лише для читання»
    try:
        os.chmod(path, 0o700)
        func(path)
    except OSError:
        pass


def tearDownModule():
    shutil.rmtree(TMP, onerror=_writable)


if __name__ == "__main__":
    unittest.main(verbosity=2)
