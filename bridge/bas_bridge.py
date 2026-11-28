"""BAS Асистент — «Міст»: MCP-сервер, що дає AI доступ до КОПІЙ баз 1С / BAS через COM-зʼєднання.

Принципи:
  * без відкритих портів і веб-публікації: зʼєднання V83.COMConnector у процесі цього сервера;
  * працює з конфігураціями на звичайних і керованих формах, у т.ч. режим сумісності 8.2
    (код виконується в контексті сервера 1С, тип форм значення не має);
  * лише бази, явно позначені в конфігу як копії (`"copy": true`); лише читання;
  * кожен виклик пишеться в журнал (JSON Lines).

Запуск (stdio): python -E bas_bridge.py
Конфіг: змінна BAS_ASSISTANT_CONFIG або %APPDATA%\\BAS-Assistant\\config.json
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import datetime as dt
import json
import os
import re
import time
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bas_config as bc  # noqa: E402

APP_DIR = bc.APP_DIR
CONFIG_PATH = bc.config_path()
CONNECTOR_CLSID = "{181E893D-73A4-4722-B61D-D604B3D67D47}"  # V83.COMConnector

mcp = FastMCP("bas-assistant")


# ───────────────────────────── конфіг і реєстр баз ─────────────────────────────

class BridgeError(Exception):
    pass


def load_config() -> dict:
    path = bc.follow_moved(CONFIG_PATH)
    if not path.exists():
        raise BridgeError(f"немає конфігу {path} — відкрийте Пульт (open_panel) і додайте базу")
    cfg, _ = bc.load(path)
    cfg.setdefault("limits", {})
    cfg["limits"].setdefault("rows", 200)
    cfg["limits"].setdefault("cell_chars", 500)
    return cfg


def registry_bases(cfg: dict) -> dict[str, dict]:
    """Підключення беремо з реєстру баз (формат .v8-project.json: databases[id, path, user, password, v8path])."""
    reg = json.loads(Path(cfg["registry"]).read_text(encoding="utf-8-sig"))
    return {d["id"]: d for d in reg.get("databases", [])}


ACCESS_LEVELS = ("read", "data")  # read — лише читання; data — ще й зміна даних (через пробний запуск + підтвердження)


def allowed_base(base: str, need: str = "read") -> tuple[dict, dict]:
    cfg = load_config()
    prof = cfg.get("bases", {}).get(base)
    if not prof or prof.get("copy") is not True:
        raise BridgeError(f"база '{base}' не позначена в конфігу як копія — доступ заборонено")
    access = prof.get("access", "read")
    if ACCESS_LEVELS.index(access) < ACCESS_LEVELS.index(need):
        raise BridgeError(f"для бази '{base}' дозволено лише '{access}'; щоб змінювати дані, "
                          f"власник має вказати \"access\": \"{need}\" у конфігу BAS Асистента")
    reg = registry_bases(cfg).get(base)
    if not reg:
        raise BridgeError(f"бази '{base}' немає в реєстрі {cfg['registry']}")
    kind = reg.get("type", "file")
    if kind == "server":
        # Серверні бази: копію легко сплутати з робочою на тому ж кластері, тому — лише сервери з білого списку.
        allowed = [s.lower() for s in cfg.get("servers", [])]
        if str(reg.get("server", "")).lower() not in allowed:
            raise BridgeError(f"сервер '{reg.get('server')}' не в списку дозволених (\"servers\" у конфігу BAS Асистента)")
        if not reg.get("ref"):
            raise BridgeError("для серверної бази в реєстрі потрібне поле 'ref' (імʼя бази на сервері)")
    elif kind != "file":
        raise BridgeError(f"невідомий тип бази '{kind}'")
    return cfg, {**reg, **prof}


def audit(event: dict) -> None:
    bc.append_journal(event)


# ───────────────────────────── COM (один потік) ─────────────────────────────

def _com_init() -> None:
    import pythoncom
    pythoncom.CoInitialize()


_executor = concurrent.futures.ThreadPoolExecutor(max_workers=1, initializer=_com_init)
_connections: dict[str, Any] = {}
_keepalive: dict[str, tuple] = {}


def _q(s: str) -> str:
    return '"' + str(s).replace('"', '""') + '"'


def _connect(db: dict):
    """Зʼєднання через vtable-виклик Connect.

    Бібліотеку типів беремо з comcntr.dll потрібної версії платформи, а не з реєстру:
    після оновлення платформи реєстрація TypeLib часто вказує на видалену версію,
    і тоді звичайний IDispatch-виклик падає з «Error loading type library».
    """
    import comtypes
    import comtypes.client
    import pythoncom
    import win32com.client
    from comtypes.automation import IDispatch

    dll = str(Path(db["v8path"]) / "comcntr.dll")
    mod = comtypes.client.GetModule(dll)
    connector = comtypes.CoCreateInstance(comtypes.GUID(CONNECTOR_CLSID), interface=mod.IV8COMConnector,
                                          clsctx=comtypes.CLSCTX_INPROC_SERVER)
    if db.get("type", "file") == "server":
        conn_str = f'Srvr={_q(db["server"])};Ref={_q(db["ref"])};Usr={_q(db.get("user", ""))};'
    else:
        conn_str = f'File={_q(db["path"])};Usr={_q(db.get("user", ""))};'
    if db.get("password"):
        conn_str += f'Pwd={_q(db["password"])};'
    try:
        ctx = connector.Connect(conn_str)
    except Exception as e:  # noqa: BLE001
        hint = ""
        if db.get("type") == "server":
            hint = (" Перевірте: запущено службу СУБД (MS SQL / PostgreSQL) і агент сервера 1С; "
                    "ім'я бази в кластері; що версія платформи клієнта збігається з версією сервера.")
        raise BridgeError(f"не вдалося підключитися до '{db.get('id')}': {e}.{hint}") from None
    disp = ctx.QueryInterface(IDispatch)
    ptr = comtypes.cast(disp, comtypes.c_void_p).value
    c = win32com.client.dynamic.Dispatch(pythoncom.ObjectFromAddress(ptr, pythoncom.IID_IDispatch))
    _keepalive[db["id"]] = (connector, ctx, disp)  # тримаємо посилання, щоб зʼєднання не закрилось
    return c


def _ctx(base: str, db: dict):
    if base not in _connections:
        _connections[base] = _connect(db)
    return _connections[base]


async def _run(fn, *args):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_executor, fn, *args)


# ───────────────────────────── перетворення значень ─────────────────────────────

def _val(c, v, limit: int):
    if v is None or isinstance(v, (bool, int, float)):
        return v
    if isinstance(v, str):
        return v if len(v) <= limit else v[:limit] + "…"
    if isinstance(v, (dt.datetime, dt.date)) or hasattr(v, "isoformat"):  # у т.ч. pywintypes.datetime
        if getattr(v, "tzinfo", None) is not None:
            v = v.replace(tzinfo=None)  # дати 1С не мають часового поясу; COM позначає їх як UTC
        if isinstance(v, dt.datetime) and v.year == 1 and v.month == 1 and v.day == 1 and not (v.hour or v.minute or v.second):
            return None  # порожня дата 1С
        return v.isoformat()
    try:
        s = c.String(v)  # посилання, перелічення, описи типів → представлення
    except Exception:  # noqa: BLE001
        s = str(v)
    return s if len(s) <= limit else s[:limit] + "…"


def _items(col):
    for i in range(int(col.Количество())):
        yield col.Получить(i)


# ───────────────────────────── операції (виконуються в COM-потоці) ─────────────────────────────

KINDS = {
    "Справочники": "Справочник", "Документы": "Документ", "Перечисления": "Перечисление",
    "РегистрыСведений": "РегистрСведений", "РегистрыНакопления": "РегистрНакопления",
    "РегистрыБухгалтерии": "РегистрБухгалтерии", "РегистрыРасчета": "РегистрРасчета",
    "ПланыВидовХарактеристик": "ПланВидовХарактеристик", "ПланыСчетов": "ПланСчетов",
    "ПланыВидовРасчета": "ПланВидовРасчета", "Обработки": "Обработка", "Отчеты": "Отчет",
    "ОбщиеМодули": "ОбщийМодуль", "Константы": "Константа", "БизнесПроцессы": "БизнесПроцесс",
    "Задачи": "Задача", "ПланыОбмена": "ПланОбмена", "ЖурналыДокументов": "ЖурналДокументов",
    "HTTPСервисы": "HTTPСервис", "WebСервисы": "WebСервис", "РегламентныеЗадания": "РегламентноеЗадание",
    "ПодпискиНаСобытия": "ПодпискаНаСобытие", "Роли": "Роль", "Подсистемы": "Подсистема",
}


def _base_info(base: str, db: dict) -> dict:
    c = _ctx(base, db)
    md = c.Метаданные
    info = {"base": base, "config": md.Имя, "synonym": md.Синоним, "version": md.Версия,
            "vendor": md.Поставщик, "compatibility": c.String(md.РежимСовместимости),
            "platform": c.NewObject("СистемнаяИнформация").ВерсияПриложения, "counts": {}}
    for coll in ("Справочники", "Документы", "РегистрыСведений", "РегистрыНакопления", "Отчеты", "Обработки"):
        info["counts"][coll] = int(getattr(md, coll).Количество())
    for prop, key in (("ОсновнойРежимЗапуска", "default_run_mode"),
                      ("ИспользоватьУправляемыеФормыВОбычномПриложении", "managed_forms_in_ordinary_app")):
        try:
            info[key] = c.String(getattr(md, prop))
        except Exception:  # noqa: BLE001
            pass
    return info


def _list_metadata(base: str, db: dict, kind: str, mask: str) -> dict:
    if kind not in KINDS:
        raise BridgeError(f"невідомий вид '{kind}'. Доступні: {', '.join(KINDS)}")
    c = _ctx(base, db)
    rx = re.compile(mask, re.IGNORECASE) if mask else None
    out = []
    for o in _items(getattr(c.Метаданные, kind)):
        name, syn = o.Имя, o.Синоним
        if rx and not (rx.search(name) or rx.search(syn or "")):
            continue
        out.append({"name": name, "synonym": syn})
    return {"kind": kind, "count": len(out), "items": out}


def _attrs(c, col) -> list[dict]:
    return [{"name": a.Имя, "synonym": a.Синоним, "type": c.String(a.Тип)} for a in _items(col)]


def _describe(base: str, db: dict, full_name: str) -> dict:
    c = _ctx(base, db)
    o = c.Метаданные.НайтиПоПолномуИмени(full_name)
    if o is None:
        raise BridgeError(f"обʼєкт '{full_name}' не знайдено (формат: Документ.Имя, Справочник.Имя, …)")
    res: dict[str, Any] = {"full_name": o.ПолноеИмя(), "synonym": o.Синоним}
    for prop, key in (("Измерения", "dimensions"), ("Ресурсы", "resources"), ("Реквизиты", "attributes")):
        try:
            res[key] = _attrs(c, getattr(o, prop))
        except Exception:  # noqa: BLE001
            pass
    try:
        res["tabular_sections"] = [{"name": t.Имя, "synonym": t.Синоним, "attributes": _attrs(c, t.Реквизиты)}
                                   for t in _items(o.ТабличныеЧасти)]
    except Exception:  # noqa: BLE001
        pass
    try:
        forms = []
        for f in _items(o.Формы):
            item = {"name": f.Имя, "synonym": f.Синоним}
            try:
                item["form_type"] = c.String(f.ТипФормы)  # Обычная / Управляемая
            except Exception:  # noqa: BLE001
                pass
            forms.append(item)
        res["forms"] = forms
    except Exception:  # noqa: BLE001
        pass
    try:
        res["register_records"] = [r.ПолноеИмя() for r in _items(o.Движения)]
    except Exception:  # noqa: BLE001
        pass
    return res




ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?)?$")


def _param(v):
    if isinstance(v, str) and ISO_DATE.match(v):
        return dt.datetime.fromisoformat(v)  # → тип Дата в 1С
    return v


def _query(base: str, db: dict, text: str, params: dict, limit: int, cell: int) -> dict:
    c = _ctx(base, db)
    z = c.NewObject("Запрос")
    z.Текст = text
    for k, v in (params or {}).items():
        z.УстановитьПараметр(k, _param(v))
    t = time.time()
    res = z.Выполнить()
    cols = [col.Имя for col in _items(res.Колонки)]
    sel = res.Выбрать()
    rows, total = [], 0
    while sel.Следующий():
        total += 1
        if len(rows) < limit:
            rows.append([_val(c, sel.Получить(i), cell) for i in range(len(cols))])
    return {"columns": cols, "rows": rows, "total": total, "truncated": total > limit,
            "seconds": round(time.time() - t, 2)}


# ───────────────────────────── зміна даних: пробний запуск → підтвердження ─────────────────────────────

EXEC_EPF = Path(__file__).parent / "epf" / "build" / "BASAssistantExec.epf"
PENDING_TTL = 15 * 60
_pending: dict[str, dict] = {}
_executors: dict[str, Any] = {}

# Дії поза транзакцією (не відкочуються пробним запуском) і способи обійти перевірку.
FORBIDDEN = [
    "ЗапуститьПриложение", "RunApp", "НачатьЗапускПриложения", "КомандаСистемы", "System",
    "COMОбъект", "COMObject", "ПодключитьВнешнююКомпоненту", "AttachAddIn", "УстановитьВнешнююКомпоненту",
    "HTTPСоединение", "HTTPConnection", "FTPСоединение", "FTPConnection", "ИнтернетПочта", "InternetMail",
    "WSПрокси", "WSProxy", "WSОпределения", "WSDefinitions",
    "УдалитьФайлы", "DeleteFiles", "КопироватьФайл", "FileCopy", "ПереместитьФайл", "MoveFile",
    "СоздатьКаталог", "CreateDirectory", "ЗаписьТекста", "TextWriter", "ЗаписьXML", "XMLWriter",
    "ЗаписьJSON", "JSONWriter", "ЗаписьДанных", "DataWriter", "ЗаписьZipФайла", "ZipFileWriter",
    "УстановитьМонопольныйРежим", "SetExclusiveMode", "ЗавершитьРаботуСистемы", "Exit",
    "УстановитьПривилегированныйРежим", "SetPrivilegedMode", "ПользователиИнформационнойБазы", "InfoBaseUsers",
    "Выполнить", "Execute", "Вычислить", "Eval", "ВнешниеОбработки", "ExternalDataProcessors",
    "ВнешниеОтчеты", "ExternalReports", "ПолучитьCOMОбъект", "GetCOMObject",
]
# (?<!\.) — методи обʼєктів з тими самими іменами дозволені: Запрос.Выполнить(), Объект.Записать() тощо.
_FORBIDDEN_RE = re.compile(r"(?<![\wА-Яа-яЁёІіЇїЄєҐґ.])(" + "|".join(map(re.escape, FORBIDDEN)) + r")(?![\wА-Яа-яЁёІіЇїЄєҐґ])",
                           re.IGNORECASE)


def _strip_code(code: str) -> str:
    code = re.sub(r'"(?:[^"\n]|"")*"', '""', code)           # рядкові літерали (1С: подвоєні лапки)
    code = re.sub(r"//[^\n]*", "", code)                      # коментарі
    return re.sub(r"^\s*\|[^\n]*", "", code, flags=re.MULTILINE)  # продовження багаторядкових рядків


def check_code(code: str) -> list[str]:
    return sorted({m.group(1) for m in _FORBIDDEN_RE.finditer(_strip_code(code))})


def _exec_epf(base: str, db: dict):
    if base not in _executors:
        c = _ctx(base, db)
        if not EXEC_EPF.exists():
            raise BridgeError(f"немає {EXEC_EPF} — зберіть обробку epf/src/BASAssistantExec.xml")
        errors = []
        # 1) 8.3.9+: підключення з тимчасового сховища з явним описом захисту від небезпечних дій —
        #    штатний спосіб відкрити СВОЮ довірену обробку без діалогу «Попередження безпеки».
        try:
            bin_data = c.NewObject("ДвоичныеДанные", str(EXEC_EPF))
            addr = c.ПоместитьВоВременноеХранилище(bin_data)
            protection = c.NewObject("ОписаниеЗащитыОтОпасныхДействий")
            protection.ПредупреждатьОбОпасныхДействиях = False
            name = c.ВнешниеОбработки.Подключить(addr, "", False, protection)
            _executors[base] = c.ВнешниеОбработки.Создать(name, False)
            return _executors[base]
        except Exception as e:  # noqa: BLE001
            errors.append(f"Подключить: {e}")
        # 2) старіші платформи / режими: створення з файлу
        for args in ((str(EXEC_EPF), False), (str(EXEC_EPF),)):
            try:
                _executors[base] = c.ВнешниеОбработки.Создать(*args)
                return _executors[base]
            except Exception as e:  # noqa: BLE001
                errors.append(f"Создать{len(args)}: {e}")
        raise BridgeError("не вдалося підключити обробку-виконавця: " + " | ".join(errors))
    return _executors[base]


def _exec(base: str, db: dict, code: str, dry: bool) -> dict:
    ans = _exec_epf(base, db).ВыполнитьКод(code, dry)
    return {"success": bool(ans.Успех), "dry_run": bool(ans.Пробно), "result": str(ans.Результат or ""),
            "error": str(ans.Ошибка or ""), "messages": str(ans.Сообщения or "")}


def _change_id(base: str, code: str) -> str:
    import hashlib
    return hashlib.sha256(f"{base}\n{code}".encode("utf-8")).hexdigest()[:12]


# ───────────────────────────── інструменти MCP ─────────────────────────────

def _err(e: Exception) -> dict:
    return {"error": str(e)}


@mcp.tool()
async def list_bases() -> dict:
    """Бази, до яких дозволено доступ (лише копії з конфігу BAS Асистента), без підключення до них."""
    try:
        cfg = load_config()
        reg = registry_bases(cfg)
        out = []
        for bid, prof in cfg.get("bases", {}).items():
            if prof.get("copy") is True and bid in reg:
                out.append({"base": bid, "name": reg[bid].get("name", bid), "path": reg[bid].get("path") or f'{reg[bid].get("server")}/{reg[bid].get("ref")}',
                            "type": reg[bid].get("type", "file"),
                            "access": prof.get("access", "read"), "confirm": prof.get("confirm", "each"),
                            "config_access": prof.get("config_access", "read"),
                            "project_dir": (prof.get("dev") or {}).get("project_dir", ""),
                            "note": prof.get("note", "")})
        return {"bases": out, "hint": "Перед роботою з кодом чи конфігурацією бази викличте project_info(base). "
                                      "Налаштування змінюються інструментами settings_* або в Пульті (open_panel)."}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool()
async def base_info(base: str) -> dict:
    """Конфігурація бази: назва, версія, режим сумісності, версія платформи, основний режим запуску
    (звичайний/керований застосунок), кількість обʼєктів. Перше підключення до бази триває 10–20 с."""
    try:
        _, db = allowed_base(base)
        res = await _run(_base_info, base, db)
        audit({"tool": "base_info", "base": base})
        return res
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool()
async def list_metadata(base: str, kind: str, mask: str = "") -> dict:
    """Список обʼєктів метаданих одного виду (Справочники, Документы, РегистрыНакопления, Отчеты,
    Обработки, ОбщиеМодули, HTTPСервисы, …). mask — регулярний вираз по імені або синоніму."""
    try:
        _, db = allowed_base(base)
        res = await _run(_list_metadata, base, db, kind, mask)
        audit({"tool": "list_metadata", "base": base, "kind": kind, "mask": mask})
        return res
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool()
async def describe_object(base: str, full_name: str) -> dict:
    """Структура обʼєкта: реквізити з типами, табличні частини, виміри/ресурси регістрів, рухи документа,
    форми з типом (Обычная / Управляемая). full_name: «Документ.РеализацияТоваровУслуг»."""
    try:
        _, db = allowed_base(base)
        res = await _run(_describe, base, db, full_name)
        audit({"tool": "describe_object", "base": base, "object": full_name})
        return res
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool()
async def run_query(base: str, text: str, params: dict | None = None, limit: int = 0) -> dict:
    """Виконати запит мовою запитів 1С (лише читання) і повернути таблицю.
    params — параметри запиту {Имя: значение} (рядки, числа, дати ISO). limit — максимум рядків
    (за замовчуванням із конфігу). Можна пакетний запит з тимчасовими таблицями (ПОМЕСТИТЬ / УНИЧТОЖИТЬ):
    вони живуть лише в межах цього запиту; повертається результат останнього запиту пакета."""
    try:
        cfg, db = allowed_base(base)
        lim = min(limit or cfg["limits"]["rows"], cfg["limits"]["rows"])
        res = await _run(_query, base, db, text, params or {}, lim, cfg["limits"]["cell_chars"])
        audit({"tool": "run_query", "base": base, "query": text, "rows": res["total"]})
        return res
    except Exception as e:  # noqa: BLE001
        audit({"tool": "run_query", "base": base, "query": text, "error": str(e)})
        return _err(e)


@mcp.tool()
async def preview_code(base: str, code: str) -> dict:
    """ПРОБНИЙ запуск коду 1С, що змінює дані (лише для баз з access = "data").
    Код виконується на сервері в транзакції, яка завжди відкочується: дані НЕ змінюються,
    але видно результат (змінна `Результат`), помилки й повідомлення (`Сообщить`).
    Повертає change_id і confirm бази. confirm = "each" (за замовчуванням): показати користувачу код
    і результат, отримати згоду, потім apply_code. confirm = "none" (власник дозволив заздалегідь):
    якщо пробний запуск робить саме те, що треба, — одразу apply_code і коротко повідомити про зміну.
    Заборонено: файли, COM, мережа, запуск програм, привілейований режим, Выполнить/Вычислить."""
    try:
        _, db = allowed_base(base, "data")
        bad = check_code(code)
        if bad:
            raise BridgeError("код містить заборонені дії (поза транзакцією або обхід перевірки): " + ", ".join(bad))
        res = await _run(_exec, base, db, code, True)
        cid = _change_id(base, code)
        if res["success"]:
            _pending[cid] = {"base": base, "code": code, "ts": time.time()}
            res["change_id"] = cid
            res["confirm"] = db.get("confirm", "each")
            res["next"] = ("apply_code(base, change_id) — підтвердження користувача не потрібне (confirm=none)"
                           if res["confirm"] == "none" else
                           "Покажіть користувачу код і результат; після його згоди — apply_code(base, change_id).")
        audit({"tool": "preview_code", "base": base, "change_id": cid, "code": code,
               "success": res["success"], "error": res["error"]})
        return res
    except Exception as e:  # noqa: BLE001
        audit({"tool": "preview_code", "base": base, "code": code, "error": str(e)})
        return _err(e)


@mcp.tool()
async def apply_code(base: str, change_id: str) -> dict:
    """ЗАСТОСУВАТИ зміну даних, яку перед тим перевірено preview_code (той самий код, не старіше 15 хв).
    Для баз з confirm = "each" — лише після явної згоди користувача на цю зміну; з confirm = "none" — одразу.
    Код береться зі збереженого пробного запуску — підмінити його неможливо."""
    try:
        _, db = allowed_base(base, "data")
        p = _pending.get(change_id)
        if not p or p["base"] != base:
            raise BridgeError("немає успішного пробного запуску з таким change_id для цієї бази — спершу preview_code")
        if time.time() - p["ts"] > PENDING_TTL:
            _pending.pop(change_id, None)
            raise BridgeError("пробний запуск застарів (понад 15 хв) — повторіть preview_code")
        res = await _run(_exec, base, db, p["code"], False)
        _pending.pop(change_id, None)
        audit({"tool": "apply_code", "base": base, "change_id": change_id, "code": p["code"],
               "success": res["success"], "error": res["error"], "result": res["result"][:2000]})
        return res
    except Exception as e:  # noqa: BLE001
        audit({"tool": "apply_code", "base": base, "change_id": change_id, "error": str(e)})
        return _err(e)


CONFIG_ACCESS_TEXT = {
    "none": "конфігурацію не чіпати (лише дані)",
    "read": "лише вивантажувати й аналізувати конфігурацію; файли не змінювати",
    "edit": "можна змінювати XML-файли в робочій папці проєкту; у базу НЕ завантажувати",
    "load": "можна змінювати файли й завантажувати їх у цю копію (LoadConfigFromFiles + UpdateDBCfg) після перевірок",
}
APPROACH_TEXT = {
    "config": "доробки безпосередньо в конфігурації (з префіксом і маркерами доробок)",
    "extension": "доробки розширенням (CFE), типову конфігурацію не змінювати",
    "external": "доробки зовнішніми обробками / звітами, конфігурацію не змінювати",
}
PANEL = Path(__file__).resolve().parent.parent / "panel" / "panel.py"


@mcp.tool()
async def project_info(base: str) -> dict:
    """Налаштування бази для розробки (Майстерня). ВИКЛИКАЙТЕ перед будь-якою роботою з кодом,
    конфігурацією, розширеннями чи обробками цієї бази й дотримуйтесь їх: що дозволено з конфігурацією
    й розширеннями, робоча папка (XML-вивантаження), платформа, спосіб доробок, префікс і маркери,
    обовʼязкові перевірки, правила власника бази."""
    try:
        _, db = allowed_base(base, "read")
        cfg, path = bc.load(bc.follow_moved(CONFIG_PATH))
        v = bc.base_view(cfg, bc.load_registry(cfg, path), base)
        res = {k: v[k] for k in ("id", "name", "note", "type", "access", "confirm", "config_access", "extensions",
                                 "project_dir", "approach", "prefix", "marker_begin", "marker_end", "checks", "commit_before", "rules", "info")}
        res["config_access_meaning"] = CONFIG_ACCESS_TEXT.get(v["config_access"], "")
        res["approach_meaning"] = APPROACH_TEXT.get(v["approach"], "")
        res["platform_bin"] = db.get("v8path", "")
        res["xml_dump"] = str(Path(v["project_dir"]) / "src" / "cf") if v["project_dir"] else ""
        if not v["project_dir"]:
            res["hint"] = "Робочу папку не задано: settings_update_base(base, {\"project_dir\": \"...\"})."
        audit({"tool": "project_info", "base": base})
        return res
    except Exception as e:  # noqa: BLE001
        return _err(e)


def _settings_ctx():
    cfg, path = bc.load(bc.follow_moved(CONFIG_PATH))
    return cfg, path, bc.load_registry(cfg, path)


def _change(base: str, changes: dict, is_new: bool) -> dict:
    cfg, path, reg = _settings_ctx()
    exists = base in cfg["bases"]
    if is_new and exists:
        raise BridgeError(f"база «{base}» уже є — змінюйте її через settings_update_base")
    if not is_new and not exists:
        raise BridgeError(f"бази «{base}» немає — додайте через settings_add_base")
    bc.validate(changes, base if is_new else None)
    if is_new:
        changes = {**changes, "copy": True}  # нова база стає доступною лише після підтвердження людиною
    safe, risky, why = bc.classify(cfg, reg, base, changes)
    if safe:
        bc.apply(cfg, reg, base, safe)
        bc.save_registry(cfg, path, reg)
        bc.save(cfg, path)
    res = {"base": base, "applied": safe}
    if risky:
        req = bc.add_request(cfg, path, base, risky, why)
        res.update({"needs_approval": risky, "request": req["id"],
                    "message": "Ці зміни розширюють права, тому їх підтверджує людина в Пульті"
                               + (" (там же вводиться пароль до бази)" if is_new else "")
                               + ". Пульт відкрито — попросіть користувача натиснути «Дозволити»."})
        _open_panel("requests")
    audit({"tool": "settings_add_base" if is_new else "settings_update_base", "base": base,
           "applied": safe, "requested": risky})
    return res


def _open_panel(page: str = "") -> bool:
    import subprocess
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    args = [str(pyw if pyw.exists() else exe), str(PANEL)] + ([f"--page={page}"] if page else [])
    env = {**os.environ, "BAS_ASSISTANT_CONFIG": str(bc.follow_moved(CONFIG_PATH))}
    subprocess.Popen(args, env=env, close_fds=True, creationflags=0x00000008 | 0x00000200)  # DETACHED | NEW_GROUP
    return True


@mcp.tool()
async def settings_get() -> dict:
    """Налаштування BAS Асистента: каталог даних, бази (без паролів), дозволені сервери, агенти,
    запити на дозвіл, що чекають людину. Поля бази: name, type (file|server), path, server, ref, user,
    v8path, note, rules, access (read|data), confirm (each|none), config_access (none|read|edit|load),
    extensions, project_dir, approach (config|extension|external), prefix, marker_begin, marker_end,
    checks {bsl_ls, syntax, tests}, commit_before."""
    try:
        cfg, path, reg = _settings_ctx()
        return {"config": str(path), "data_dir": str(bc.data_dir(cfg, path)), "registry": str(bc.registry_path(cfg, path)),
                "bases": [bc.base_view(cfg, reg, b) for b in cfg["bases"]],
                "registry_only": [d["id"] for d in reg["databases"] if d["id"] not in cfg["bases"]],
                "servers": cfg["servers"], "limits": cfg["limits"],
                "pending_requests": [r for r in bc.load_requests(cfg, path) if r["status"] == "pending"]}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool()
async def settings_add_base(base: str, fields: dict) -> dict:
    """Додати базу (копію) до асистента з чату. base — коротке імʼя латиницею (demo-upp).
    fields: name, type ("file" → path | "server" → server + ref), user, note, rules, access, config_access,
    project_dir, approach, prefix, marker_begin, marker_end, checks, commit_before.
    Пароль НЕ передавайте — його введе людина в Пульті. Підтвердження «це копія» та розширення прав
    людина робить у Пульті: інструмент відкриє його сам. Якщо база вже є в реєстрі підключень
    (settings_get → registry_only), достатньо base і полів доступу."""
    try:
        return _change(base, fields or {}, True)
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool()
async def settings_update_base(base: str, fields: dict) -> dict:
    """Змінити налаштування бази з чату (ті самі поля, що в settings_add_base). Безпечні зміни
    (назва, примітка, правила, робоча папка, префікс/маркери, перевірки, зменшення прав)
    застосовуються одразу; розширення прав і зміна шляху/сервера копії — запитом на підтвердження в Пульті."""
    try:
        return _change(base, fields or {}, False)
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool()
async def settings_remove_base(base: str) -> dict:
    """Прибрати базу з асистента (доступ припиняється одразу; запис у реєстрі підключень лишається)."""
    try:
        cfg, path, _ = _settings_ctx()
        ok = bc.remove(cfg, base)
        if ok:
            bc.save(cfg, path)
        await _run(_disconnect, base)
        audit({"tool": "settings_remove_base", "base": base, "removed": ok})
        return {"base": base, "removed": ok}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool()
async def settings_project_files(base: str) -> dict:
    """Створити / оновити файли проєкту бази в її робочій папці (project_dir): AGENTS.md і CLAUDE.md
    з правилами бази, скіли Майстерні для встановлених агентів (Claude, Cursor, OpenCode, Codex…),
    .mcp.json і .v8-project.json. Власний текст користувача в AGENTS.md / CLAUDE.md не змінюється."""
    try:
        import bas_project
        cfg, path, reg = _settings_ctx()
        exe = Path(sys.executable)
        res = bas_project.generate(cfg, path, reg, base, str(exe.with_name("python.exe") if exe.name.lower() == "pythonw.exe" else exe),
                                   Path(__file__).resolve())
        return res
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool()
async def open_panel(page: str = "bases") -> dict:
    """Відкрити вікно Пульта BAS Асистента. page: bases | requests | log | agents | settings | health."""
    try:
        _open_panel(page)
        return {"opened": True, "page": page}
    except Exception as e:  # noqa: BLE001
        return _err(e)


def _disconnect(base: str) -> bool:
    was = base in _connections
    _executors.pop(base, None)
    _connections.pop(base, None)
    _keepalive.pop(base, None)
    import gc
    gc.collect()
    return was


@mcp.tool()
async def disconnect(base: str) -> dict:
    """Закрити COM-зʼєднання з базою (звільнити сеанс). Потрібно перед завантаженням конфігурації
    (/LoadConfigFromFiles, /UpdateDBCfg) і після оновлення конфігурації, щоб наступний виклик
    підключився до нової версії."""
    try:
        was = await _run(_disconnect, base)
        audit({"tool": "disconnect", "base": base, "was_connected": was})
        return {"base": base, "disconnected": was}
    except Exception as e:  # noqa: BLE001
        return _err(e)


if __name__ == "__main__":
    mcp.run()
