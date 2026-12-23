"""Тести звітів, форм звітів, перенесення доробок, нових зауважень BSL LS і списку баз у Пульті. 1С не потрібна.

Запуск: python -X utf8 -m unittest test_reports
"""
import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

TMP = Path(tempfile.mkdtemp(prefix="bas-rep-"))
os.environ["BAS_ASSISTANT_HOME"] = str(TMP / "home")
os.environ["BAS_ASSISTANT_CONFIG"] = str(TMP / "data" / "config.json")
HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "panel")]

import bas_bridge as b  # noqa: E402
import bas_bsl  # noqa: E402
import bas_port as port  # noqa: E402

FULL = {"access": "data", "confirm": "none", "run_epf": "free"}


def _writable(func, path, _exc):  # обʼєкти git мають позначку «лише для читання»
    try:
        os.chmod(path, 0o700)
        func(path)
    except OSError:
        pass


def tearDownModule():
    shutil.rmtree(TMP, onerror=_writable)


def run(coro):
    return asyncio.run(coro)


def conf(*children, name="К"):
    body = "".join(f"\t\t\t<{k}>{n}</{k}>\n" for k, n in children)
    return (f'<?xml version="1.0"?>\n<Meta>\n\t<Configuration>\n\t\t<Name>{name}</Name>\n\t\t<ChildObjects>\n{body}'
            f"\t\t</ChildObjects>\n\t</Configuration>\n</Meta>\n").encode()


class Filters(unittest.TestCase):
    def test_defaults(self):
        self.assertEqual(b._report_filters([{"field": "А", "value": 1}, {"field": "Б", "value": [1, 2]}]),
                         [{"Поле": "А", "Вид": b.REPORT_OPS["="], "Значение": 1, "Куда": "auto"},
                          {"Поле": "Б", "Вид": b.REPORT_OPS["in"], "Значение": [1, 2], "Куда": "auto"}])

    def test_bad(self):
        for f in ({}, {"field": "А", "op": "~"}, {"field": "А", "as": "x"}, {"field": "А", "valeu": 1}, "А"):
            with self.assertRaises(b.BridgeError):
                b._report_filters([f])

    def test_long_rows_are_clipped(self):
        self.assertEqual(b._clip("аб", 2), "аб")
        self.assertEqual(b._clip("абвг", 2), "аб… (ще 2 символів)")


class External(unittest.TestCase):
    def test_needs_full_access(self):
        for k, v in (("access", "read"), ("confirm", "each"), ("run_epf", "each")):
            with self.assertRaises(b.BridgeError):
                b._external_file("t", {**FULL, k: v}, "x.epf")

    def test_only_from_epf_folder(self):
        prj = TMP / "prj"
        (prj / "epf").mkdir(parents=True, exist_ok=True)
        (prj / "epf" / "x.epf").write_bytes(b"1")
        (prj / "y.epf").write_bytes(b"1")
        with mock.patch.object(b, "_view_of", lambda _: {"project_dir": str(prj)}):
            self.assertEqual(b._external_file("t", FULL, "x.epf")["epf"], "x.epf")
            with self.assertRaises(b.BridgeError):
                b._external_file("t", FULL, "../y.epf")


class FormCheck(unittest.TestCase):
    def call(self, db, **kw):
        ctx = ({"project_dir": str(TMP)}, {"exchange_dir": str(TMP / "x"), **db}, TMP)
        with mock.patch.object(b, "_designer_ctx", lambda *a: ctx), mock.patch.object(b, "allowed_base", lambda *a: (None, db)):
            return run(b.form_check("t", **kw))

    def test_needs_full_access(self):
        self.assertIn("повного доступу", self.call({**FULL, "confirm": "each"}, form="Отчет.А.Форма")["error"])

    def test_form_name(self):
        for form in ("А", "Документ.А.Форма", "Отчет.А.Форма; Б"):
            self.assertIn("form:", self.call(FULL, form=form)["error"])

    def view(self, text):
        log = TMP / "form.log"
        log.write_text(text, encoding="utf-8")
        return b._form_view({"state": "done", "log_file": str(log)}, {"log_tail": ["x"], "platform_log": ""})

    def test_view(self):
        r = self.view("СТАРТ\nформа\tОтчет.А.Форма\tЗвіт\tвідкрита\nвідбір\tОрг Дорівнює\tТОВ\tдіє\n"
                      "відбір\tСклад Дорівнює\t\tвимкнено\nИТОГ\tOK\n")
        self.assertTrue(r["success"])
        self.assertEqual(r["form"]["title"], "Звіт")
        self.assertEqual(r["settings"]["відбір"], ["Орг Дорівнює = ТОВ", "Склад Дорівнює =  (вимкнено)"])
        self.assertNotIn("log_tail", r)

    def test_errors_and_empty(self):
        self.assertEqual(self.view("СТАРТ\nИТОГ\tERROR\tНемає форми\n")["error"], "Немає форми")
        self.assertIn("не дійшовши", self.view("СТАРТ\n")["error"])
        self.assertIn("власним", self.view("СТАРТ\nформа\tА\tБ\tвідкрита\nИТОГ\tOK\n")["note"])


class Merge(unittest.TestCase):
    BASE = b"1\n2\n3\n4\n5\n6\n7\n"

    def test_kinds(self):
        theirs, ours = self.BASE.replace(b"2", b"22"), self.BASE.replace(b"6", b"66")
        m = lambda *a: port.merge_file("М.bsl", *a)  # noqa: E731
        self.assertEqual(m(self.BASE, theirs, self.BASE)[:2], ("taken", theirs))
        self.assertEqual(m(self.BASE, theirs, theirs)[0], "already")
        self.assertEqual(m(self.BASE, theirs, ours)[:2], ("merged", theirs.replace(b"6", b"66")))
        self.assertEqual(m(self.BASE, theirs, self.BASE.replace(b"2", b"99"))[0], "conflict")
        self.assertEqual(m(None, theirs, None)[0], "taken")
        self.assertEqual(m(None, theirs, ours)[0], "conflict")
        self.assertEqual(m(self.BASE, theirs, None)[0], "missing")

    def test_bom_and_crlf_of_fresh_file_stay(self):
        crlf = lambda x: b"\xef\xbb\xbf" + x.replace(b"\n", b"\r\n")  # noqa: E731
        kind, data, _ = port.merge_file("М.bsl", self.BASE, self.BASE.replace(b"2", b"22"), crlf(self.BASE.replace(b"6", b"66")))
        self.assertEqual((kind, data), ("merged", crlf(self.BASE.replace(b"2", b"22").replace(b"6", b"66"))))

    def test_binary_changed_on_both_sides(self):
        self.assertEqual(port.merge_file("Ф.bin", b"\0a", b"\0b", b"\0c")[0], "conflict")

    def test_configuration_children_are_a_list(self):
        a, x, y = ("Catalog", "А"), ("Catalog", "Моя"), ("Catalog", "Свіжа")
        kind, data, _ = port.merge_file("Configuration.xml", conf(a), conf(a, x, ("Report", "Р")), conf(a, y))
        self.assertEqual(kind, "merged")
        self.assertEqual(data, conf(a, y, x, ("Report", "Р")))

    def test_configuration_removed_child(self):
        a, z = ("Catalog", "А"), ("Catalog", "Зайва")
        kind, data, _ = port.merge_file("Configuration.xml", conf(a, z), conf(a), conf(a, z, name="Нова"))
        self.assertEqual((kind, data), ("merged", conf(a, name="Нова")))


class Remarks(unittest.TestCase):
    def test_shifted_line_is_not_new(self):
        old, new = "А = 1;\n".encode(), "// вставка\nА = 1;\nБ = 2;\n".encode()
        diag = lambda n: {"range": {"start": {"line": n}}, "code": "X", "severity": "Warning", "message": "м"}  # noqa: E731
        with mock.patch.object(bas_bsl, "analyze", side_effect=[{"М": [diag(0)]}, {"М": [diag(1), diag(2)]}]):
            r = bas_bsl.new_remarks("java", "jar", {"М": old}, {"М": new})
        self.assertEqual([(d["line"], d["text"]) for d in r["new"]], [(3, "Б = 2;")], r)

    def test_changed_modules(self):
        repo = TMP / "repo"
        src = repo / "src"
        src.mkdir(parents=True)
        git = lambda *a: subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *a],  # noqa: E731
                                        check=True, capture_output=True, stdin=subprocess.DEVNULL)
        git("init", "-q")
        (src / "Старий.bsl").write_text("1", encoding="utf-8")
        (src / "Файл.xml").write_text("1", encoding="utf-8")
        git("add", "."), git("commit", "-qm", "1")
        for n in ("Старий.bsl", "Файл.xml", "Новий.bsl"):
            (src / n).write_text("2", encoding="utf-8")
        self.assertEqual(bas_bsl.changed_modules(src, "HEAD"), ["Новий.bsl", "Старий.bsl"])
        with self.assertRaises(ValueError):
            bas_bsl.changed_modules(src, "немає")


class Launcher(unittest.TestCase):
    def test_ibases(self):
        try:
            import panel
        except ImportError as e:
            self.skipTest(str(e))
        f = TMP / "ibases.v8i"
        f.write_text('[Файлова]\nConnect=File="D:\\Бази\\А";\n[Група]\nID=1\n[Серверна]\nConnect=Srvr="s1";Ref="b1";\n'
                     '[Веб]\nConnect=ws="http://x/y";\n', encoding="utf-8-sig")
        self.assertEqual(panel.read_launcher(f), [{"name": "Файлова", "type": "file", "path": "D:\\Бази\\А"},
                                                  {"name": "Серверна", "type": "server", "server": "s1", "ref": "b1"}])
        self.assertEqual(panel.read_launcher(TMP / "немає"), [])


if __name__ == "__main__":
    unittest.main()
