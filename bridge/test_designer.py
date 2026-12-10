"""Операції Конфігуратора без 1С: стислі відповіді, етапи, таймаут перевірки, повтор після 0xC0000005."""
import asyncio
import json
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

    def fake_cmd(self, db, ops, log):
        queue = self.plan[ops[0]]  # за аргументом, не за порядком: середовище тестів інколи саме падає на старті
        code, text, sleep = queue.pop(0) if len(queue) > 1 else queue[0]
        script = (f"import time,sys,pathlib; pathlib.Path({str(log)!r}).write_text({text!r}, encoding='utf-8'); "
                  f"time.sleep({sleep}); sys.exit({code})")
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
