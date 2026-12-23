"""BAS Асистент — пакет змін для клієнта: файли для встановлення, перелік зміненого й інструкція людською мовою.

Міст лише готує пакет. Встановлює його людина в робочій базі: після резервної копії й за інструкцією з пакета.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import re
import zipfile
from pathlib import Path

KIND_NAMES = {
    "Catalog": "Довідник", "Document": "Документ", "Report": "Звіт", "DataProcessor": "Обробка", "CommonModule": "Загальний модуль",
    "CommonForm": "Загальна форма", "CommonTemplate": "Загальний макет", "CommonCommand": "Загальна команда",
    "CommonPicture": "Загальна картинка", "Enum": "Перелік", "Constant": "Константа", "InformationRegister": "Регістр відомостей",
    "AccumulationRegister": "Регістр накопичення", "AccountingRegister": "Регістр бухгалтерії",
    "CalculationRegister": "Регістр розрахунку", "ChartOfAccounts": "План рахунків",
    "ChartOfCharacteristicTypes": "План видів характеристик", "ChartOfCalculationTypes": "План видів розрахунку",
    "ExchangePlan": "План обміну", "BusinessProcess": "Бізнес-процес", "Task": "Задача", "DocumentJournal": "Журнал документів",
    "Role": "Роль", "Subsystem": "Підсистема", "EventSubscription": "Підписка на подію", "ScheduledJob": "Регламентне завдання",
    "HTTPService": "HTTP-сервіс", "WebService": "Веб-сервіс", "XDTOPackage": "XDTO-пакет", "SettingsStorage": "Сховище налаштувань",
    "FilterCriterion": "Критерій відбору", "DefinedType": "Визначуваний тип", "FunctionalOption": "Функціональна опція",
    "SessionParameter": "Параметр сеансу", "CommonAttribute": "Загальний реквізит", "StyleItem": "Елемент стилю", "Language": "Мова"}
PARTS = [(re.compile(p, re.I), t) for p, t in (
    (r"^Forms/([^/.]+)", "форма {0}"), (r"^Templates/([^/.]+)", "макет {0}"), (r"^Commands/([^/.]+)", "команда {0}"),
    (r"^Ext/ObjectModule\.bsl$", "модуль обʼєкта"), (r"^Ext/ManagerModule\.bsl$", "модуль менеджера"),
    (r"^Ext/(RecordSet|ValueManager)Module\.bsl$", "модуль запису"), (r"^Ext/(Command)?Module\.bsl$", "код"),
    (r"^Ext/Rights\.xml$", "права"), (r"^Ext/Predefined\.xml$", "предвизначені елементи"),
    (r"^Ext/(Form|Template)\b", "вміст"), (r"^Ext/Help", "довідка"), (r"^Ext/", "інше"))]
STATUS = {"A": "новий", "D": "вилучено", "M": "змінено"}
SYNONYM = re.compile(r"<Synonym>(.*?)</Synonym>", re.S)
CONTENT = re.compile(r"<v8:lang>(\w+)</v8:lang>\s*<v8:content>([^<]*)</v8:content>")


class PackageError(Exception):
    pass


def slug(name: str) -> str:
    return re.sub(r"[^\w-]+", "-", name.strip())[:60].strip("-") or "зміни"


def _synonym(xml: Path) -> str:
    """Назва обʼєкта, яку бачить користувач 1С: українська, інакше перша наявна."""
    try:
        m = SYNONYM.search(xml.read_text(encoding="utf-8-sig", errors="replace")[:20000])
    except OSError:
        return ""
    names = dict(CONTENT.findall(m.group(1))) if m else {}
    return html.unescape(names.get("uk") or next(iter(names.values()), "")).strip()


def describe(src: Path, changes: list[tuple[str, str]], folders: dict[str, str]) -> list[dict]:
    """Зміни файлів вивантаження → зміни обʼєктів: [{object, kind, name, title, status, parts}]."""
    objs: dict[str, dict] = {}
    root = False
    for st, f in changes:
        p = f.replace("\\", "/").split("/")
        if len(p) < 2 or p[0] not in folders:
            root = root or p[0] != "Configuration.xml"
            continue
        name = re.sub(r"\.xml$", "", p[1], flags=re.I)
        kind = folders[p[0]]
        o = objs.setdefault(f"{kind}.{name}", {"object": f"{kind}.{name}", "kind": KIND_NAMES.get(kind, kind), "name": name,
                                               "title": _synonym(src / p[0] / f"{name}.xml"), "status": "змінено", "parts": []})
        if len(p) == 2:
            o["status"] = STATUS.get(st, "змінено")
            part = "реквізити й властивості"
        else:
            rest = "/".join(p[2:])
            part = next((t.format(*[g for g in m.groups() if g]) for rx, t in PARTS if (m := rx.match(rest))), "інше")
        if part not in o["parts"]:
            o["parts"].append(part)
    out = sorted(objs.values(), key=lambda o: (o["kind"], o["name"].lower()))
    for o in out:
        if o["status"] != "змінено":
            o["parts"] = []
    if root:
        out.append({"object": "Configuration", "kind": "Конфігурація", "name": "", "title": "", "status": "змінено",
                    "parts": ["корінь конфігурації (модулі застосунку, властивості)"]})
    return out


def _size(n: int) -> str:
    return f"{n / (1 << 20):.1f} МБ" if n >= 1 << 20 else f"{max(1, round(n / 1024))} КБ"


def _sha(f: Path) -> str:
    h = hashlib.sha256()
    with open(f, "rb") as fh:
        for b in iter(lambda: fh.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


CSS = """body{font:16px/1.55 "Segoe UI",Arial,sans-serif;color:#1c2321;max-width:52rem;margin:2.5rem auto;padding:0 1.5rem}
h1{font-size:1.7rem;line-height:1.25;margin:0 0 .4rem}h2{font-size:1.15rem;margin:2rem 0 .5rem;border-top:2px solid #1f5c4a;padding-top:.8rem}
.meta{color:#54605c;margin:0 0 1rem}table{border-collapse:collapse;width:100%;font-size:.94rem}
td,th{text-align:left;vertical-align:top;padding:.4rem .6rem .4rem 0;border-bottom:1px solid #d9dfdc}
code{font:.88em Consolas,monospace;word-break:break-all}li{margin:.35rem 0}.warn{border-left:4px solid #b8862b;padding:.2rem 0 .2rem .9rem}
@media print{body{margin:0;max-width:none}h2{break-after:avoid}tr{break-inside:avoid}}"""


def _list(items: list[str], tag: str = "ul") -> str:
    return f"<{tag}>" + "".join(f"<li>{x}</li>" for x in items) + f"</{tag}>"


def _install(info: dict, files: list[dict]) -> str:
    """Кроки встановлення для кожного виду файлів. Назви меню — українською й у дужках російською."""
    e = html.escape
    steps = []
    n = 0
    for f in files:
        n += 1
        name = f"<code>{e(f['file'])}</code>"
        if f["kind"] == "cf":
            steps.append(f"<h3>{n}. Конфігурація, файл {name}</h3>" + _list([
                "Попросіть усіх вийти з бази. У серверній базі заблокуйте початок сеансів і регламентні завдання.",
                "Відкрийте базу в Конфігураторі: «Конфігурація → Відкрити конфігурацію».",
                f"«Конфігурація → Порівняти, обʼєднати з конфігурацією з файлу» («Сравнить, объединить с конфигурацией из файла»), виберіть {name}.",
                "Зніміть усі позначки (кнопка «Дії → Зняти позначки») і позначте лише обʼєкти з таблиці «Що змінено». Решта "
                "відмінностей до цього пакета не належить: у вашій базі могли бути інші доробки.",
                "Натисніть «Виконати», збережіть конфігурацію й виконайте «Конфігурація → Оновити конфігурацію бази даних» (F7).",
                "Перегляньте список змін структури, який покаже 1С. Там мають бути лише обʼєкти з таблиці."], "ol"))
        elif f["kind"] == "cfe":
            steps.append(f"<h3>{n}. Розширення «{e(f['name'])}», файл {name}</h3>" + _list([
                "Відкрийте базу в Конфігураторі: «Конфігурація → Розширення конфігурації».",
                f"Якщо розширення «{e(f['name'])}» ще немає, додайте його з таким самим імʼям. Якщо є, спершу збережіть його в файл: це ваш відкат.",
                f"Виділіть розширення: «Конфігурація → Завантажити конфігурацію з файлу», виберіть {name}.",
                "Виконайте «Оновити конфігурацію бази даних» і перезапустіть 1С."], "ol"))
        else:
            what = "звіт" if f["kind"] == "erf" else "обробка"
            steps.append(f"<h3>{n}. {'Зовнішня обробка' if what == 'обробка' else 'Зовнішній звіт'}, файл {name}</h3>" + _list([
                "Якщо у вашій конфігурації є довідник «Додаткові звіти й обробки», збережіть звідти попередній файл, а тоді "
                f"завантажте {name} у той самий елемент.",
                f"Інакше відкривайте файл з 1С: «Файл → Відкрити». Попередній файл не видаляйте."], "ol"))
    return "\n".join(steps)


def page(info: dict, objects: list[dict], files: list[dict]) -> str:
    e = html.escape
    rows = "".join(
        f"<tr><td>{e(o['kind'])}</td><td>{e(o['title'] or o['name'])}"
        + (f"<br><code>{e(o['name'])}</code>" if o["title"] and o["title"] != o["name"] else "")
        + f"</td><td>{e(o['status'])}" + (f": {e(', '.join(o['parts']))}" if o["parts"] else "") + "</td></tr>" for o in objects)
    file_rows = "".join(f"<tr><td><code>{e(f['file'])}</code></td><td>{e(_size(f['size']))}</td><td><code>{f['sha256']}</code></td></tr>"
                        for f in files)
    conf = " ".join(x for x in (info.get("synonym") or info.get("config") or "", info.get("version") or "") if x)
    has_cf = any(f["kind"] in ("cf", "cfe") for f in files)
    parts = [
        f"<h1>{e(info['title'])}</h1>",
        f"<p class='meta'>Підготовлено {info['date']}" + (f" для конфігурації «{e(conf)}»" if conf else "")
        + (f", платформа {e(info['platform'])}" if info.get("platform") else "") + ".</p>"]
    if info["notes"]:
        parts.append("<h2>Що зміниться для користувачів</h2>" + _list([e(x) for x in info["notes"]]))
    parts.append("<h2>Перед встановленням</h2>" + _list(
        ["<b>Зробіть резервну копію бази</b> й перевірте, що файл копії не порожній. Без неї відкату немає."]
        + ([f"Перевірте версію конфігурації («Довідка → Про програму»). Пакет готували для версії {e(info['version'])}; якщо у вас "
            "інша, спершу звʼяжіться з розробником."] if has_cf and info.get("version") else [])
        + ["Спочатку встановіть на копії бази, якщо вона є."]))
    parts.append("<h2>Встановлення</h2>" + _install(info, files))
    parts.append("<h2>Перевірте після встановлення</h2>" + _list(
        [e(x) for x in info["checks"]] or ["Відкрийте змінені обʼєкти з таблиці нижче й виконайте звичну дію: створити, провести, надрукувати."]))
    back = []
    if any(f["kind"] == "cf" for f in files):
        back.append("Конфігурація: відновіть базу з резервної копії, зробленої перед встановленням. Дані, внесені після неї, зникнуть, тож "
                    "перевірте все до того, як пускати користувачів.")
    if any(f["kind"] == "cfe" for f in files):
        back.append("Розширення: завантажте збережений попередній файл або вимкніть розширення.")
    if any(f["kind"] in ("epf", "erf") for f in files):
        back.append("Обробка чи звіт: поверніть попередній файл.")
    parts.append("<h2>Якщо щось пішло не так</h2>" + _list(back))
    if objects:
        parts.append(f"<h2>Що змінено</h2><table><tr><th>Вид</th><th>Обʼєкт</th><th>Зміна</th></tr>{rows}</table>")
    parts.append("<h2>Файли</h2><p>Контрольна сума потрібна, якщо треба переконатися, що файл дійшов без змін: "
                 "<code>Get-FileHash &lt;файл&gt;</code> у PowerShell.</p>"
                 f"<table><tr><th>Файл</th><th>Розмір</th><th>SHA-256</th></tr>{file_rows}</table>")
    if info.get("commit"):
        parts.append(f"<p class='meta'>Для розробника: зміни {e(info['from'])} … {e(info['commit'])}.</p>")
    return ("<!DOCTYPE html>\n<html lang='uk'><head><meta charset='utf-8'><meta name='viewport' content='width=device-width'>"
            f"<title>{e(info['title'])}</title><style>{CSS}</style></head><body>\n" + "\n".join(parts) + "\n</body></html>\n")


def finish(out: Path, info: dict, objects: list[dict], files: list[dict]) -> dict:
    """Файли вже лежать у out: дописати інструкцію, опис і зібрати архів для надсилання."""
    for f in files:
        p = out / f["file"]
        if not p.is_file() or not p.stat().st_size:
            raise PackageError(f"файл {f['file']} не створено")
        f.update(size=p.stat().st_size, sha256=_sha(p))
    guide = out / "Інструкція.html"
    guide.write_text(page(info, objects, files), encoding="utf-8")
    (out / "package.json").write_text(json.dumps({**info, "files": files, "objects": objects}, ensure_ascii=False, indent=1), encoding="utf-8")
    arch = out.with_name(out.name + ".zip")
    with zipfile.ZipFile(arch, "w") as z:
        for p in sorted(out.iterdir()):
            if p.is_file():
                z.write(p, f"{out.name}/{p.name}", zipfile.ZIP_DEFLATED if p.suffix in (".html", ".json", ".epf", ".erf") else zipfile.ZIP_STORED)
    return {"dir": str(out), "zip": str(arch), "zip_size": _size(arch.stat().st_size), "guide": str(guide),
            "files": [{"file": f["file"], "size": _size(f["size"])} for f in files]}


def new_dir(project: Path, title: str) -> Path:
    """<проєкт>/delivery/<дата>-<назва>; у git пакети не потрапляють: файли великі й відтворюються."""
    root = project / "delivery"
    root.mkdir(parents=True, exist_ok=True)
    (root / ".gitignore").write_text("*\n", encoding="utf-8")
    base = f"{dt.date.today():%Y-%m-%d}-{slug(title)}"
    for i in range(1, 100):
        d = root / (base if i == 1 else f"{base}-{i}")
        if not d.exists() and not d.with_name(d.name + ".zip").exists():
            d.mkdir()
            return d
    raise PackageError("забагато пакетів з такою назвою за сьогодні")
