"""BAS Асистент — перевірки перед небезпечними діями: код зміни даних і локальні правки у вивантаженні.

Перевірка коду — додатковий рубіж, а не пісочниця: код самої конфігурації, який викликає агент, вона не бачить.
Основний захист — робота з копією; другий — безпечний режим платформи в обробці-виконавці.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

NO_WINDOW = 0x08000000

# Дії поза транзакцією (не відкочуються пробним запуском) і способи обійти перевірку.
# Методи обʼєктів з такими самими іменами дозволені: Запрос.Выполнить() тощо.
FORBIDDEN = [
    "ЗапуститьПриложение", "RunApp", "НачатьЗапускПриложения", "BeginRunningApplication", "КомандаСистемы", "System",
    "COMОбъект", "COMObject", "ПолучитьCOMОбъект", "GetCOMObject",
    "ПодключитьВнешнююКомпоненту", "AttachAddIn", "УстановитьВнешнююКомпоненту", "InstallAddIn",
    "HTTPСоединение", "HTTPConnection", "FTPСоединение", "FTPConnection", "ИнтернетПочта", "InternetMail",
    "WSПрокси", "WSProxy", "WSОпределения", "WSDefinitions",
    "УдалитьФайлы", "DeleteFiles", "КопироватьФайл", "FileCopy", "ПереместитьФайл", "MoveFile",
    "СоздатьКаталог", "CreateDirectory", "РазделитьФайл", "SplitFile", "ОбъединитьФайлы", "MergeFiles",
    "ЗначениеВФайл", "ValueToFile", "ЗаписьТекста", "TextWriter", "ТекстовыйДокумент", "TextDocument",
    "ТабличныйДокумент", "SpreadsheetDocument", "ДвоичныеДанные", "BinaryData",
    "ФайловыеПотоки", "FileStreams", "ФайловыйПоток", "FileStream",
    "ЗаписьXML", "XMLWriter", "ЗаписьJSON", "JSONWriter", "ЗаписьHTML", "HTMLWriter",
    "ЗаписьFastInfoset", "FastInfosetWriter", "ЗаписьДанных", "DataWriter", "ЗаписьZipФайла", "ZipFileWriter",
    "УстановитьМонопольныйРежим", "SetExclusiveMode", "ЗавершитьРаботуСистемы", "Exit",
    "УстановитьПривилегированныйРежим", "SetPrivilegedMode", "ПользователиИнформационнойБазы", "InfoBaseUsers",
    "Выполнить", "Execute", "Вычислить", "Eval", "ВнешниеОбработки", "ExternalDataProcessors",
    "ВнешниеОтчеты", "ExternalReports", "РасширенияКонфигурации", "ConfigurationExtensions",
    "ФоновыеЗадания", "BackgroundJobs", "РегламентныеЗадания", "ScheduledJobs",
]
# Заборонено скрізь, навіть після крапки: керування транзакцією й захистом, внутрішні методи виконавця.
FORBIDDEN_ANYWHERE = {
    "НачатьТранзакцию": "tx", "BeginTransaction": "tx", "ЗафиксироватьТранзакцию": "tx", "CommitTransaction": "tx",
    "ОтменитьТранзакцию": "tx", "RollbackTransaction": "tx",
    "УстановитьБезопасныйРежим": "", "SetSafeMode": "",
    "УстановитьОтключениеБезопасногоРежима": "", "SetSafeModeDisabled": "",
    "ВыполнитьКод": "", "ВыполнитьЗащищенно": "", "ВыполнитьИзолированно": "",
}
_FORBIDDEN = {w.casefold(): w for w in FORBIDDEN}
_ANYWHERE = {w.casefold(): w for w in FORBIDDEN_ANYWHERE}
_WORD = re.compile(r"\w+")
_DYNAMIC_NEW = re.compile(r"(?<!\w)(?:Новый|New)\s*\(", re.I)
# Символи, які платформа й ми могли б по-різному вважати кінцем рядка чи пробілом.
_ODD_CHARS = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f  ﻿]")


def normalize_code(code: str) -> str:
    """Єдиний вигляд переводів рядка: перевіряємо й виконуємо той самий текст."""
    code = str(code).replace("\r\n", "\n").replace("\r", "\n").replace(" ", " ")
    m = _ODD_CHARS.search(code)
    if m:
        raise ValueError(f"у коді є недопустимий керівний символ U+{ord(m.group()):04X} — приберіть його")
    return code


def strip_code(code: str) -> str:
    """Прибрати рядки, дати й коментарі 1С. Усе, що йде після них (і після багаторядкового рядка), лишається."""
    out: list[str] = []
    i, n = 0, len(code)
    while i < n:
        c = code[i]
        if code.startswith("//", i):
            j = code.find("\n", i)
            i = n if j < 0 else j
        elif c == "'":  # дата '20260101'
            i += 1
            while i < n and code[i] not in "'\n":
                i += 1
            i += 1 if i < n and code[i] == "'" else 0
            out.append(" '' ")
        elif c == '"':
            i += 1
            while i < n:
                if code[i] == '"':
                    i += 1
                    if i < n and code[i] == '"':  # подвоєні лапки всередині рядка
                        i += 1
                        continue
                    break
                if code[i] == "\n":  # продовження рядка починається з «|»; між ними можливі коментарі
                    j = i
                    while True:
                        while j < n and code[j] in " \t\n":
                            j += 1
                        if code.startswith("//", j):
                            k = code.find("\n", j)
                            j = n if k < 0 else k
                            continue
                        break
                    if j < n and code[j] == "|":
                        i = j + 1
                        continue
                    break  # рядок не закрито (синтаксична помилка) — решту перевіряємо як код
                i += 1
            out.append(' "" ')
        else:
            out.append(c)
            i += 1
    return "".join(out)


def check_code(code: str) -> list[str]:
    """Заборонені дії в коді (порожній список — не знайдено)."""
    text = strip_code(normalize_code(code))
    bad: set[str] = set()
    for m in _WORD.finditer(text):
        w = m.group().casefold()
        if w in _ANYWHERE:
            bad.add(_ANYWHERE[w])
        elif w in _FORBIDDEN and text[m.start() - 1:m.start()] != ".":
            bad.add(_FORBIDDEN[w])
    if _DYNAMIC_NEW.search(text):
        bad.add("Новый(<імʼя типу>)")
    return sorted(bad)


def explain(bad: list[str]) -> str:
    text = "код містить заборонені дії: " + ", ".join(bad)
    if any(FORBIDDEN_ANYWHERE.get(b) == "tx" for b in bad):
        text += ". Транзакцію відкриває й завершує Міст — приберіть керування транзакціями з коду"
    if "Новый(<імʼя типу>)" in bad:
        text += ". Замість Новый(\"Тип\") пишіть Новый Тип"
    return text


# ───────────────────────────── локальні правки у вивантаженні ─────────────────────────────

def _git(out: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-c", "core.fsmonitor=false", "-c", "core.quotepath=off", "-C", str(out), *args],
                          capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=180, creationflags=NO_WINDOW)


def _git_changes(out: Path) -> list[str] | None:
    """Незакомічені файли в каталозі; None — git тут нічого не захищає (немає git, не репозиторій, каталог ігнорується)."""
    if not shutil.which("git"):
        return None
    try:
        if _git(out, "rev-parse", "--is-inside-work-tree").stdout.strip() != "true":
            return None
        if _git(out, "check-ignore", "-q", ".").returncode == 0:
            return None
        r = _git(out, "status", "--porcelain", "-z", "--untracked-files=all", "--no-renames", "--", ".")
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode:
        return None
    return [x[3:] for x in r.stdout.split("\0") if x]


def local_changes(out: Path) -> tuple[list[str], str]:
    """Файли вивантаження, чиї локальні правки зітре нове вивантаження, і спосіб перевірки («git» / «час»).

    Без git порівнюємо час змін: ConfigDumpInfo.xml платформа записує наприкінці вивантаження,
    тож новіші за нього файли, імовірно, правили вручну.
    """
    out = Path(out)
    if not out.exists() or not any(out.iterdir()):
        return [], "порожньо"
    skip = "ConfigDumpInfo.xml"  # службовий файл, його змінює і сама платформа
    changed = _git_changes(out)
    if changed is not None:
        return sorted(f for f in changed if Path(f).name != skip), "git"
    info = out / skip
    limit = info.stat().st_mtime + 2 if info.exists() else 0
    found = []
    for root, _dirs, files in os.walk(out):
        for name in files:
            p = Path(root) / name
            if name != skip and p.stat().st_mtime > limit:
                found.append(str(p.relative_to(out)))
    return sorted(found), "час"


def local_changes_error(out: Path) -> str:
    files, how = local_changes(out)
    if not files:
        return ""
    more = f" та ще {len(files) - 10}" if len(files) > 10 else ""
    tip = "Закомітьте їх у git (або відкотіть) і повторіть" if how == "git" else \
        "Каталог не під захистом git: створіть репозиторій і закомітьте файли, або вивантажте в інший каталог"
    return (f"вивантаження може стерти локальні правки в {out} ({len(files)}): "
            f"{', '.join(files[:10])}{more}. {tip}.")
