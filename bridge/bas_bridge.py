"""BAS Асистент — «Міст»: MCP-сервер, що дає AI доступ до КОПІЙ баз 1С / BAS через COM-зʼєднання.

Принципи:
  * без відкритих портів і веб-публікації: зʼєднання V83.COMConnector у процесі цього сервера;
  * працює з конфігураціями на звичайних і керованих формах, у т.ч. режим сумісності 8.2
    (код виконується в контексті сервера 1С, тип форм значення не має);
  * бази, позначені людиною як копії (`"copy": true`), — усе, що вона дозволила; робочі (`"prod": true`) — лише
    читання, а внесення даних готовими полями (enter_data) — з підтвердженням кожного пакета;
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
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from mcp.server.fastmcp import FastMCP

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bas_config as bc  # noqa: E402
import bas_entry as entry  # noqa: E402
import bas_guard as guard  # noqa: E402
import bas_snapshot as snap  # noqa: E402

APP_DIR = bc.APP_DIR
CONFIG_PATH = bc.config_path()
CONNECTOR_CLSID = "{181E893D-73A4-4722-B61D-D604B3D67D47}"  # V83.COMConnector

mcp = FastMCP("bas-assistant")
_call_tool = mcp._tool_manager.call_tool


# Інструменти, обʼєднані в 0.7.0: стара назва → нова й те, що до неї додати. Старі інструкції в проєктах працюють далі.
RENAMED: dict[str, tuple[str, dict]] = {
    "enterprise_status": ("designer_status", {}), "epf_check": ("epf_build", {"check": "only"}),
    "designer_extensions": ("base_info", {}), "settings_add_base": ("settings_base", {"action": "add"}),
    "settings_update_base": ("settings_base", {"action": "update"}), "settings_remove_base": ("settings_base", {"action": "remove"}),
    "testrunner_setup": ("settings_project_files", {"testrunner": True}), "open_panel": ("settings_get", {"open_panel": "bases"}),
}
DROPPED = {"designer_extensions": {"wait"}, "testrunner_setup": {"activate", "config_dir"}, "open_panel": {"page"}}


async def _strict_call_tool(name: str, arguments: dict[str, Any], *a, **kw) -> Any:
    """Невідомий параметр — помилка, а не тихе ігнорування (агент думав, що filter діє, і отримав увесь список)."""
    if name in RENAMED:
        new, extra = RENAMED[name]
        args = dict(arguments or {})
        if name == "open_panel" and args.get("page"):
            extra = {"open_panel": args["page"]}
        arguments = {**{k: v for k, v in args.items() if k not in DROPPED.get(name, ())}, **extra}
        name = new
    tool = mcp._tool_manager.get_tool(name)
    if tool is not None:
        known = list((tool.parameters or {}).get("properties", {}))
        extra = [k for k in (arguments or {}) if k not in known]
        if extra:
            from mcp.server.fastmcp.exceptions import ToolError
            raise ToolError(f"{name}: невідомі параметри {', '.join(extra)}. Параметри інструмента: {', '.join(known)}")
        new_base = name == "settings_base" and arguments.get("action") == "add"  # тут base — новий ідентифікатор
        if isinstance((arguments or {}).get("base"), str) and arguments["base"] and not new_base:
            arguments = {**arguments, "base": resolve_base(arguments["base"])}
    return await _call_tool(name, arguments, *a, **kw)


mcp._tool_manager.call_tool = _strict_call_tool


def _norm_path(p: str) -> str:
    return str(p).strip().strip('"').replace("/", "\\").rstrip("\\").lower()


def resolve_base(base: str) -> str:
    """Агент і люди називають базу по-різному: ідентифікатор, назва («Бухгалтерія (копія)»), шлях до файлової бази
    чи «сервер/база». Повертаємо ідентифікатор із конфігу; якщо збігу немає — як є (далі буде зрозуміла відмова
    зі списком баз). Неоднозначна назва не вгадується."""
    try:
        cfg = load_config()
    except Exception:  # noqa: BLE001
        return base
    bases = cfg.get("bases", {})
    if base in bases:
        return base
    try:
        reg = registry_bases(cfg)
    except Exception:  # noqa: BLE001
        reg = {}
    want, wpath = base.strip().lower(), _norm_path(base)
    hits = []
    for key, prof in bases.items():
        r = reg.get(key, {})
        names = {key.lower()}
        for n in (prof.get("name"), r.get("name")):
            if n:
                n = str(n).strip().lower()
                names |= {n, re.sub(r"\s*\(.*\)\s*$", "", n)}
        paths = {_norm_path(x) for x in (r.get("path", ""), prof.get("path", "")) if x}
        if r.get("server") and r.get("ref"):
            paths.add(_norm_path(f"{r['server']}\\{r['ref']}"))
        if want in names or wpath in paths:
            hits.append(key)
    return hits[0] if len(set(hits)) == 1 else base


# ───────────────────────────── конфіг і реєстр баз ─────────────────────────────

class BridgeError(Exception):
    pass


def load_config() -> dict:
    path = bc.follow_moved(CONFIG_PATH)
    if not path.exists():
        raise BridgeError(f"немає конфігу {path}. Відкрийте Пульт і додайте базу")
    cfg, _ = bc.load(path)
    cfg.setdefault("limits", {})
    cfg["limits"].setdefault("rows", 200)
    cfg["limits"].setdefault("cell_chars", 500)
    return cfg


def registry_bases(cfg: dict) -> dict[str, dict]:
    """Підключення беремо з реєстру баз (формат .v8-project.json: databases[id, path, user, v8path]);
    пароль — зі сховища облікових даних Windows."""
    reg = bc.load_registry(cfg, bc.follow_moved(CONFIG_PATH))
    return {d["id"]: d for d in reg.get("databases", [])}


ACCESS_LEVELS = bc.ACCESS


def _prod_text(base: str, prof: dict) -> str:
    return (f"«{prof.get('name') or base}» — РОБОЧА база. Для неї є лише читання: base_info, list_metadata, describe_object, "
            "run_query" + (", а дані вносить enter_data (кожен пакет підтверджує людина)" if prof.get("access") == "entry" else "")
            + ". Код, звіти, конфігурацію й обробки перевіряйте на копії")


def allowed_base(base: str, need: str = "read", prod: bool = False) -> tuple[dict, dict]:
    """Права на базу. prod=True кажуть лише інструменти, безпечні для робочої бази; решта її не отримає."""
    cfg = load_config()
    prof = cfg.get("bases", {}).get(base)
    if not prof:
        try:
            reg_all = registry_bases(cfg)
        except Exception:  # noqa: BLE001
            reg_all = {}
        known = ", ".join(f"{k} ({p.get('name') or reg_all.get(k, {}).get('name', '')})"
                          for k, p in cfg.get("bases", {}).items() if p.get("copy") is True or p.get("prod") is True)
        raise BridgeError(f"бази '{base}' немає в налаштуваннях BAS Асистента. Доступні: {known or 'жодної'}. "
                          "Можна вказати ідентифікатор, назву або шлях до бази")
    prof = bc.effective(prof)
    if prof.get("prod") is True:
        if not prod:
            raise BridgeError(_prod_text(base, prof))
    elif prof.get("copy") is not True:
        raise BridgeError(f"база '{base}' не позначена в конфігу як копія, доступ заборонено")
    access = prof.get("access", "read")
    if access not in ACCESS_LEVELS:
        raise BridgeError(f"для бази '{base}' у налаштуваннях невідомий рівень доступу '{access}', тому доступ заборонено")
    if ACCESS_LEVELS.index(access) < ACCESS_LEVELS.index(need):
        if prof.get("prod"):
            raise BridgeError(_prod_text(base, prof) + ". Дозволити внесення даних може лише людина в Пульті")
        raise BridgeError(f"для бази '{base}' дозволено лише '{access}'; щоб змінювати дані, "
                          f"власник має вказати \"access\": \"{need}\" у конфігу BAS Асистента")
    regs = registry_bases(cfg)
    reg = regs.get(base)
    if not reg:
        raise BridgeError(f"бази '{base}' немає в реєстрі {cfg['registry']}")
    kind = reg.get("type", "file")
    if kind == "server":
        # Серверні бази: копію легко сплутати з робочою на тому ж кластері, тому — лише сервери з білого списку.
        allowed = [s.lower() for s in cfg.get("servers", [])]
        if str(reg.get("server", "")).lower() not in allowed and not prof.get("prod"):
            raise BridgeError(f"сервер '{reg.get('server')}' не в списку дозволених (\"servers\" у конфігу BAS Асистента)")
        if not reg.get("ref"):
            raise BridgeError("для серверної бази в реєстрі потрібне поле 'ref' (імʼя бази на сервері)")
    elif kind != "file":
        raise BridgeError(f"невідомий тип бази '{kind}'")
    clash = bc.role_conflict(cfg, {"databases": list(regs.values())}, base)
    if clash:
        raise BridgeError(f"доступ зупинено: {clash}. Приберіть одну з них у Пульті")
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
_conn_fp: dict[str, str] = {}       # відбиток реквізитів, з якими відкрито зʼєднання
_last_used: dict[str, float] = {}
_opened: dict[str, float] = {}      # коли відкрито зʼєднання (час годинника)
_exclusive: dict[str, str] = {}     # базу зараз копіює або замінює Міст: підключатися не можна
IDLE_SECONDS = 20 * 60              # без звернень — відключаємось (звільняємо сеанс і ліцензію)
PROD_IDLE_SECONDS = 5 * 60          # у робочій базі сеанс не тримаємо: він заважає оновленню й займає ліцензію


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
            hint = " " + (_server_diagnosis(db) or
                          "Перевірте: запущено службу СУБД (MS SQL / PostgreSQL) і агент сервера 1С; "
                          "ім'я бази в кластері; що версія платформи клієнта збігається з версією сервера.")
        raise BridgeError(f"не вдалося підключитися до '{db.get('id')}': {e}.{hint}") from None
    disp = ctx.QueryInterface(IDispatch)
    ptr = comtypes.cast(disp, comtypes.c_void_p).value
    c = win32com.client.dynamic.Dispatch(pythoncom.ObjectFromAddress(ptr, pythoncom.IID_IDispatch))
    _keepalive[db["id"]] = (connector, ctx, disp)  # тримаємо посилання, щоб зʼєднання не закрилось
    return c


# Так платформа повідомляє про втрату звʼязку з СУБД чи сервером 1С. «Завершено адміністратором» вводить в оману:
# найчастіше це зупинений SQL Server, а не дія адміністратора кластера.
LOST_LINK = re.compile(r"заверш\w* администратор|заверш\w* адміністратор|terminated by (the )?administrator|"
                       r"сеанс отсутствует|сеанс відсутн|session (is )?(absent|not found)|"
                       r"SQL Server|Microsoft SQL|PostgreSQL|соединени\w* с сервером|зʼєднання з сервером|"
                       r"server connection|рабочим процессом|робочим процесом", re.I)
DB_SERVICES = re.compile(r"^(MSSQL\$|MSSQLSERVER$|postgresql)", re.I)
AGENT_SERVICES = re.compile(r"(1C:Enterprise|BAF).*(Server Agent|Агент)", re.I)


def _is_local_host(server: str) -> bool:
    import socket
    host = re.split(r"[:,]", str(server or "").strip())[0].lower()
    return host in ("localhost", "127.0.0.1", ".", "::1", "") or host == socket.gethostname().lower()


def _server_diagnosis(db: dict) -> str:
    """Для сервера 1С на цьому компʼютері — які служби СУБД і агента зупинено. Порожньо, якщо нічого не знайдено."""
    if db.get("type") != "server" or not _is_local_host(db.get("server", "")):
        return ""
    try:
        import win32service
        scm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_ENUMERATE_SERVICE)
        try:
            services = win32service.EnumServicesStatus(scm, win32service.SERVICE_WIN32, win32service.SERVICE_STATE_ALL)
        finally:
            win32service.CloseServiceHandle(scm)
    except Exception:  # noqa: BLE001
        return ""
    dbs = [(n, d, st[1]) for n, d, st in services if DB_SERVICES.match(n)]
    agents = [(n, d, st[1]) for n, d, st in services if AGENT_SERVICES.search(d) or AGENT_SERVICES.search(n)]
    running = win32service.SERVICE_RUNNING
    out = []
    if dbs and not any(st == running for _, _, st in dbs):
        out.append("SQL Server недоступний: служби СУБД на цьому компʼютері зупинено ("
                   + ", ".join(d for _, d, _ in dbs) + "). Запустіть службу СУБД і повторіть.")
    if agents and not any(st == running for _, _, st in agents):
        out.append("Агент сервера 1С зупинено (" + ", ".join(d for _, d, _ in agents) + ").")
    return " ".join(out)


def _fingerprint(db: dict) -> str:
    """Відбиток підключення. Лише в памʼяті: пароль входить у хеш, але нікуди не записується."""
    import hashlib
    keys = ("type", "path", "server", "ref", "user", "password", "v8path")
    return hashlib.sha256(json.dumps([str(db.get(k) or "") for k in keys]).encode("utf-8")).hexdigest()


def _ctx(base: str, db: dict):
    """Зʼєднання саме з тією базою, що зараз у налаштуваннях: якщо реквізити змінилися — підключаємось заново."""
    fp = _fingerprint(db)
    if base in _exclusive:
        raise BridgeError(f"базу «{base}» зараз копіює або замінює Міст ({_exclusive[base]}). Дочекайтеся: "
                          f"designer_status(\"{_exclusive[base]}\")")
    if base in _connections and _conn_fp.get(base) != fp:
        _disconnect(base)
        audit({"tool": "auto_disconnect", "base": base, "reason": "змінилися реквізити підключення"})
    if base not in _connections:
        _connections[base] = _connect(db)
        _conn_fp[base] = fp
        _opened[base] = time.time()
        if db.get("jobs_off") and not db.get("prod"):
            _jobs_off(base)
    _last_used[base] = time.monotonic()
    return _connections[base]


def _sweep() -> list[str]:
    """Закрити зайві зʼєднання (в COM-потоці): довго без звернень, базу прибрано або змінено реквізити."""
    closed = []
    for base in list(_connections):
        reason, idle = "", time.monotonic() - _last_used.get(base, 0)
        if idle > IDLE_SECONDS:
            reason = "немає звернень"
        else:
            try:
                _, db = allowed_base(base, prod=True)
                if db.get("prod") and idle > PROD_IDLE_SECONDS:
                    reason = "немає звернень"
                if _fingerprint(db) != _conn_fp.get(base):
                    reason = "змінилися реквізити підключення"
            except BridgeError:
                reason = "доступ до бази закрито"
            except (OSError, ValueError):
                continue  # налаштування саме записуються — перевіримо наступного разу
        if reason:
            _disconnect(base)
            closed.append(base)
            audit({"tool": "auto_disconnect", "base": base, "reason": reason})
    return closed


def _release_asked() -> list[str]:
    """Бази, які Пульт або інша сесія агента просить звільнити (знімок, оновлення конфігурації)."""
    if not _connections:
        return []
    cfg, path = bc.load(bc.follow_moved(CONFIG_PATH))
    return [b for b in list(_connections) if bc.release_asked(cfg, path, b) > _opened.get(b, 0)]


def _release(bases: list[str]) -> None:
    for b in bases:
        if _disconnect(b):
            audit({"tool": "auto_disconnect", "base": b, "reason": "базу попросили звільнити"})


def _start_sweeper() -> None:
    def loop():
        n = 0
        while True:
            time.sleep(3)
            n += 1
            try:
                asked = _release_asked()
                if asked:
                    _executor.submit(_release, asked).result()
                if n % 20 == 0:
                    _executor.submit(_sweep).result()
            except RuntimeError:  # Міст завершується
                return
            except Exception:  # noqa: BLE001
                pass
    threading.Thread(target=loop, daemon=True, name="bas-sweeper").start()


async def _run(fn, *args):
    def call():
        try:
            return fn(*args)
        except BridgeError:
            raise
        except Exception as e:  # noqa: BLE001
            # Звʼязок із серверною базою втрачено: закриваємо зʼєднання (наступний виклик підключиться заново)
            # і пояснюємо справжню причину, якщо її видно.
            db = args[1] if len(args) > 1 and isinstance(args[1], dict) else None
            if db and db.get("type") == "server" and LOST_LINK.search(str(e)):
                _disconnect(args[0])
                why = _server_diagnosis(db) or ("Звʼязок із сервером 1С або СУБД втрачено. Перевірте, що працюють "
                                                "служба СУБД (MS SQL / PostgreSQL) і агент сервера 1С.")
                raise BridgeError(f"{e}. {why} Зʼєднання закрито, наступний виклик підключиться заново.") from None
            raise
        finally:
            if args and isinstance(args[0], str) and args[0] in _connections:
                _last_used[args[0]] = time.monotonic()  # довгий запит — теж звернення
    return await asyncio.get_running_loop().run_in_executor(_executor, call)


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
    try:
        info["extensions"] = [{"name": str(x.Имя), "version": str(x.Версия or ""), "active": bool(getattr(x, "Активно", True))}
                              for x in _items(c.РасширенияКонфигурации.Получить())]
    except Exception:  # noqa: BLE001 — старі режими сумісності розширень не мають
        pass
    full = full_rights(c)
    if full is not None:
        info["full_rights"] = full
    for prop, key in (("ОсновнойРежимЗапуска", "default_run_mode"),
                      ("ИспользоватьУправляемыеФормыВОбычномПриложении", "managed_forms_in_ordinary_app")):
        try:
            info[key] = c.String(getattr(md, prop))
        except Exception:  # noqa: BLE001
            pass
    return info


def full_rights(c) -> bool | None:
    """Чи має користувач 1С право адміністрування. None — не вдалося дізнатися."""
    try:
        return bool(c.ПравоДоступа("Администрирование", c.Метаданные))
    except Exception:  # noqa: BLE001
        return None


def _remember_info(base: str, res: dict, forms: str = "") -> None:
    """Назва, версія конфігурації й платформа — у налаштування бази (з них пишеться AGENTS.md проєкту)."""
    new = {k: res[k] for k in ("config", "synonym", "version", "platform", "compatibility", "safe_mode")
           if res.get(k)}
    if forms:
        new["forms"] = forms
    try:
        with bc.locked():
            cfg, path = bc.load(bc.follow_moved(CONFIG_PATH))
            prof = cfg.get("bases", {}).get(base)
            if prof is None:
                return
            info = prof.setdefault("info", {})
            if all(info.get(k) == v for k, v in new.items()):
                return
            info.update(new)
            info["checked"] = dt.datetime.now().isoformat(timespec="seconds")
            bc.save(cfg, path)
    except Exception:  # noqa: BLE001
        pass  # опис лише допомагає, через нього операція не повинна падати


def _list_metadata(base: str, db: dict, kind: str, mask: str) -> dict:
    if kind not in KINDS:
        raise BridgeError(f"невідомий вид '{kind}'. Доступні: {', '.join(KINDS)}")
    c = _ctx(base, db)
    try:
        rx = re.compile(mask, re.IGNORECASE) if mask else None
    except re.error:
        rx = re.compile(re.escape(mask), re.IGNORECASE)  # не регулярний вираз — шукаємо як текст
    out = []
    for o in _items(getattr(c.Метаданные, kind)):
        name, syn = o.Имя, o.Синоним
        if rx and not (rx.search(name) or rx.search(syn or "")):
            continue
        out.append({"name": name, "synonym": syn})
    return {"kind": kind, "count": len(out), "items": out}


TYPE_LIST_MAX = 5  # довший складений тип показуємо коротко, повний — на запит (full_types)


def _attrs(c, col, full: bool = False, seen: dict | None = None) -> list[dict]:
    """seen: повний текст типу → де він уже був (щоб не повторювати той самий довгий список)."""
    out = []
    for a in _items(col):
        t = c.String(a.Тип)
        item = {"name": a.Имя, "synonym": a.Синоним, "type": t}
        parts = [x for x in t.split(", ") if x]
        if not full and len(parts) > TYPE_LIST_MAX:
            if seen is not None and t in seen:
                item["type"] = f"як у {seen[t]}"
            else:
                item["type"] = f"складений тип, {len(parts)} варіантів: {', '.join(parts[:3])}, …"
                if seen is not None:
                    seen[t] = a.Имя
        out.append(item)
    return out


def _describe(base: str, db: dict, full_name: str, full_types: bool = False, only: str = "") -> dict:
    c = _ctx(base, db)
    seen: dict = {}
    o = c.Метаданные.НайтиПоПолномуИмени(full_name)
    if o is None:
        raise BridgeError(f"обʼєкт '{full_name}' не знайдено (формат: Документ.Имя, Справочник.Имя, …)")
    res: dict[str, Any] = {"full_name": o.ПолноеИмя(), "synonym": o.Синоним}
    for prop, key in (("Измерения", "dimensions"), ("Ресурсы", "resources"), ("Реквизиты", "attributes")):
        try:
            res[key] = _attrs(c, getattr(o, prop), full_types, seen)
        except Exception:  # noqa: BLE001
            pass
    try:
        res["tabular_sections"] = [{"name": t.Имя, "synonym": t.Синоним, "attributes": _attrs(c, t.Реквизиты, full_types, seen)}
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
    if only:  # лише один реквізит (з усіма типами)
        found = [{**a, "section": k} for k in ("dimensions", "resources", "attributes") for a in res.get(k) or []
                 if a["name"].lower() == only.lower()]
        found += [{**a, "section": t["name"]} for t in res.get("tabular_sections") or [] for a in t["attributes"]
                  if a["name"].lower() == only.lower()]
        if not found:
            raise BridgeError(f"у '{full_name}' немає реквізиту '{only}'")
        return {"full_name": res["full_name"], "attribute": found}
    if seen:
        res["types_note"] = ("Довгі складені типи скорочено. Повний список: describe_object(base, full_name, "
                             "attribute=\"Імʼя\") або full_types=true.")
    return res




QUERY_KEYWORDS = {"В", "ИЗ", "ИЛИ", "И", "НЕ", "КАК", "ПО", "ГДЕ", "ДЛЯ", "ВСЕ", "ЕСТЬ", "КОГДА", "ТОГДА", "ИНАЧЕ",
                  "КОНЕЦ", "ВЫБОР", "МЕЖДУ", "ПОДОБНО", "ИЕРАРХИИ", "ССЫЛКА", "NULL", "ИСТИНА", "ЛОЖЬ", "IN", "AS",
                  "BY", "OR", "AND", "NOT", "ON", "FROM", "WHERE", "IS", "ИТОГИ", "ОБЩИЕ"}  # «С», «К» — дозволені
QUERY_ALIAS = re.compile(r"\bКАК\s+([A-Za-zА-Яа-яЁёІіЇїЄєҐґ_]+)", re.I)


def _query_hints(text: str, err: str) -> list[str]:
    """Підказки до малозрозумілих помилок мови запитів (за текстом запиту, а не лише за повідомленням)."""
    hints = []
    bad = {a.upper() for a in QUERY_ALIAS.findall(text) if a.upper() in QUERY_KEYWORDS}
    # лише коли 1С показує помилку саме на псевдонімі («КАК <<?>>ПО»); інакше підказка вводить в оману
    at = re.search(r"<<\?>>\s*([A-Za-zА-Яа-яЁёІіЇїЄєҐґ_]+)", err)
    if bad and at and at.group(1).upper() in bad:
        hints.append(f"псевдонім {at.group(1)} збігається з ключовим словом мови запитів: перейменуйте "
                     "(напр. «КАК Вид», «КАК Кнт»)")
    if re.search(r"(параметры|параметри|parameters)\s*\W{0,2}\+", err, re.I):
        hints.append("операнди «+» несумісні: склеювати можна лише рядки. Значення переліку, посилання чи число "
                     "поверніть окремим полем (або ПРЕДСТАВЛЕНИЕ(Поле)) і склейте вже в результаті, "
                     "або ВЫРАЗИТЬ(Поле КАК СТРОКА(150)) для рядкових полів")
    if re.search(r"ИмяПредопределенныхДанных\s+ПОДОБНО", text, re.I):
        hints.append("ИмяПредопределенныхДанных не працює з ПОДОБНО: відберіть Предопределенный = ИСТИНА і перевірте "
                     "імʼя після запиту або порівнюйте через = / В (...)")
    if re.search(r"ПРЕДСТАВЛЕНИЕ\s*\([^)]*\)\s*\+|\+\s*ПРЕДСТАВЛЕНИЕ\s*\(", text, re.I):
        hints.append("ПРЕДСТАВЛЕНИЕ() не склеюється з рядком через +: поверніть його окремим полем і склейте вже "
                     "в результаті, або склеюйте ВЫРАЗИТЬ(Поле КАК СТРОКА(150))")
    if re.search(r"неограниченн|unlimited length|необмежен", err, re.I) or (
            re.search(r"сравнени|порівнян|compar", err, re.I) and "=" in text):
        hints.append("рядок необмеженої довжини не можна порівнювати через = чи групувати: "
                     "ВЫРАЗИТЬ(Поле КАК СТРОКА(1000)) = &Значение або ПОДОБНО")
    return hints


QUERY_TABLES = {
    "справочник": "Справочники", "документ": "Документы", "регистрсведений": "РегистрыСведений",
    "регистрнакопления": "РегистрыНакопления", "регистрбухгалтерии": "РегистрыБухгалтерии",
    "регистррасчета": "РегистрыРасчета", "плансчетов": "ПланыСчетов", "перечисление": "Перечисления",
    "планвидовхарактеристик": "ПланыВидовХарактеристик", "планвидоврасчета": "ПланыВидовРасчета",
    "планобмена": "ПланыОбмена", "журналдокументов": "ЖурналыДокументов", "бизнеспроцесс": "БизнесПроцессы",
    "задача": "Задачи", "константа": "Константы"}
QUERY_AT = re.compile(r'(?:не найден\w*|не знайден\w*|не виявлен\w*|not found)\s*"([\w.]+)"', re.I)


def _near(name: str, names: list[str], n: int = 5) -> list[str]:
    """Найближчі імена: за схожістю, а також ті, що містять шукане або містяться в ньому."""
    import difflib
    low = {x.lower(): x for x in names}
    key = name.lower()
    found = difflib.get_close_matches(key, low, n=n, cutoff=0.6)
    found += [x for x in low if len(key) > 3 and (key in x or (len(x) > 3 and x in key)) and x not in found]
    return [low[x] for x in found[:n]]


def _query_names_hint(base: str, db: dict, text: str, err: str) -> str:
    """«Поле / таблицю не знайдено» → найближчі імена з бази. Імʼя 1С наводить у лапках."""
    at = QUERY_AT.search(err)
    if not at:
        return ""
    parts = at.group(1).strip(".").split(".")
    c = _ctx(base, db)
    if parts[0].lower() in QUERY_TABLES and len(parts) > 1:
        coll = getattr(c.Метаданные, QUERY_TABLES[parts[0].lower()])
        names = [str(o.Имя) for o in _items(coll)]
        if parts[1].lower() not in (x.lower() for x in names):
            near = _near(parts[1], names)
            return f"таблиці {parts[0]}.{parts[1]} немає" + (f"; схожі: {', '.join(near)}" if near else "")
        return ""
    if len(parts) < 2:
        return ""
    alias = re.escape(parts[0])
    m = re.search(rf"(?<![\w.])((?:\w+)\.(?:\w+)(?:\.\w+)?)\s*(?:\([^()]*(?:\([^()]*\)[^()]*)*\))?\s+(?:КАК|AS)\s+{alias}\b",
                  text, re.I)
    if not m or m.group(1).split(".")[0].lower() not in QUERY_TABLES:
        return ""
    table = m.group(1)
    names = []
    for tab in dict.fromkeys((table, ".".join(table.split(".")[:2]))):  # віртуальна таблиця може вимагати параметрів
        try:
            z = c.NewObject("Запрос")
            z.Текст = f"ВЫБРАТЬ ПЕРВЫЕ 1 * ИЗ {tab} КАК Т ГДЕ ЛОЖЬ"
            names = [str(col.Имя) for col in _items(z.Выполнить().Колонки)]
            break
        except Exception:  # noqa: BLE001
            continue
    if not names or parts[1].lower() in (x.lower() for x in names):
        return ""
    near = _near(parts[1], names)
    return f"у {table} немає поля {parts[1]}" + (f"; схожі: {', '.join(near)}" if near else
                                                 f"; поля: {', '.join(names[:20])}" + ("…" if len(names) > 20 else ""))


ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}(T\d{2}:\d{2}(:\d{2})?)?$")


REF_NAME = re.compile(r"^\w+\.\w+(\.\w+)?$")
REF_UUID = re.compile(r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
REF_KINDS = {"справочник": "Справочники", "документ": "Документы", "перечисление": "Перечисления",
             "планвидовхарактеристик": "ПланыВидовХарактеристик", "плансчетов": "ПланыСчетов",
             "планвидоврасчета": "ПланыВидовРасчета", "планобмена": "ПланыОбмена",
             "бизнеспроцесс": "БизнесПроцессы", "задача": "Задачи"}


def _is_ref(v) -> bool:
    return isinstance(v, dict) and "$ref" in v


def _check_ref(v: dict) -> None:
    name, uid = str(v.get("$ref") or ""), v.get("uuid")
    if set(v) - {"$ref", "uuid"} or not REF_NAME.match(name) or (uid is not None and not REF_UUID.match(str(uid))) \
            or name.count(".") != (1 if uid is not None else 2):
        raise BridgeError('посилання в params: {"$ref": "ПланСчетов.Хозрасчетный.Товары"} (предвизначене значення чи '
                          'значення переліку) або {"$ref": "Справочник.Контрагенты", "uuid": "…"}')


def _ref(c, v: dict):
    """{"$ref": "Вид.Обʼєкт.Імʼя"} → предвизначене значення; {"$ref": "Вид.Обʼєкт", "uuid": …} → посилання."""
    _check_ref(v)
    name = v["$ref"]
    if v.get("uuid") is None:
        try:
            return c.ПредопределенноеЗначение(name)
        except Exception as e:  # noqa: BLE001
            raise BridgeError(f"немає предвизначеного значення {name}: {str(e)[:300]}") from None
    kind, obj = name.split(".")
    coll = REF_KINDS.get(kind.lower())
    if not coll:
        raise BridgeError(f"посилання за uuid для виду «{kind}» не підтримується. Види: Справочник, Документ, "
                          "ПланСчетов, ПланВидовХарактеристик тощо")
    manager = getattr(getattr(c, coll), obj)
    return manager.ПолучитьСсылку(c.NewObject("УникальныйИдентификатор", str(v["uuid"])))


def _query_param(c, v):
    if _is_ref(v):
        return _ref(c, v)
    if isinstance(v, list):
        a = c.NewObject("Массив")
        for x in v:
            a.Добавить(_query_param(c, x))
        return a
    return _param(c, v)


def _param(c, v):
    """Рядок ISO-дати → Дата 1С. datetime має бути в UTC: «наївний» COM зсуває на часовий пояс,
    і «2026-01-02» ставала 01.01.2026 22:00."""
    if isinstance(v, str) and ISO_DATE.match(v):
        return dt.datetime.fromisoformat(v).replace(tzinfo=dt.timezone.utc)
    return v


def _first_n(c, text: str, n: int) -> str:
    """Робоча база: додати ПЕРВЫЕ N в останній запит пакета, якщо його немає, — щоб СУБД не вибирала всю таблицю
    заради перших рядків. Обʼєднання й ИТОГИ не чіпаємо: там це змінило б зміст."""
    try:
        q = c.NewObject("СхемаЗапроса")
        q.УстановитьТекстЗапроса(text)
        last = q.ПакетЗапросов.Получить(int(q.ПакетЗапросов.Количество()) - 1)
        if int(last.Операторы.Количество()) != 1 or last.ОбщиеИтоги or int(last.КонтрольныеТочкиИтогов.Количество()):
            return text
        op = last.Операторы.Получить(0)
        if op.КоличествоПолучаемыхЗаписей:
            return text
        op.КоличествоПолучаемыхЗаписей = n
        return str(q.ПолучитьТекстЗапроса())
    except Exception:  # noqa: BLE001 — старий режим сумісності: виконуємо як є
        return text


def _query(base: str, db: dict, text: str, params: dict, limit: int, cell: int) -> dict:
    c = _ctx(base, db)
    z = c.NewObject("Запрос")
    prod = bool(db.get("prod"))
    z.Текст = _first_n(c, text, limit + 1) if prod else text
    for k, v in (params or {}).items():
        z.УстановитьПараметр(k, _query_param(c, v))
    t = time.time()
    res = z.Выполнить()
    cols = [col.Имя for col in _items(res.Колонки)]
    sel = res.Выбрать()
    rows, total = [], 0
    while sel.Следующий():
        total += 1
        if len(rows) < limit:
            rows.append([_val(c, sel.Получить(i), cell) for i in range(len(cols))])
        elif prod:
            break  # на робочій базі решту не перебираємо
    res = {"columns": cols, "rows": rows, "total": total, "truncated": total > limit,
           "seconds": round(time.time() - t, 2)}
    if prod and total > limit:
        res["note"] = f"рядків більше за {limit}; точну кількість дасть окремий запит з КОЛИЧЕСТВО(*)"
    if prod and res["seconds"] > 20:
        res["warning"] = "Запит важкий для робочої бази: додайте відбори (період, організація) або виконуйте на копії."
    return res


# ───────────────────────────── зміна даних: пробний запуск → підтвердження ─────────────────────────────

EXEC_EPF = Path(__file__).parent / "epf" / "build" / "BASAssistantExec.epf"
PENDING_TTL = 15 * 60
PARAMS_LIMIT = 2_000_000  # символів JSON
_pending: dict[str, dict] = {}
_executors: dict[str, Any] = {}
_safe_mode_warned: set[str] = set()  # бази, для яких уже попередили, що безпечний режим не вмикається

def _exec_epf(base: str, db: dict):
    c = _ctx(base, db)  # завжди: тут перевіряється, що зʼєднання відповідає налаштуванням
    if base not in _executors:
        if not EXEC_EPF.exists():
            raise BridgeError(f"немає {EXEC_EPF}. Зберіть обробку epf/src/BASAssistantExec.xml")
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


def _external(base: str, db: dict, f: Path, sha: str):
    """Зовнішня обробка чи звіт як обʼєкт зʼєднання. Файл — саме той, що перевірено (хеш). Безпечний режим вмикає
    обробка-виконавець рівнем вище."""
    c = _ctx(base, db)
    if bc.file_sha256(f) != sha:
        raise BridgeError(f"файл {f.name} змінився після перевірки. Повторіть виклик")
    manager = c.ВнешниеОтчеты if f.suffix.lower() == ".erf" else c.ВнешниеОбработки
    try:  # через сховище: змінений файл підключається заново, а не береться з памʼяті зʼєднання
        addr = c.ПоместитьВоВременноеХранилище(c.NewObject("ДвоичныеДанные", str(f)))
        protection = c.NewObject("ОписаниеЗащитыОтОпасныхДействий")
        protection.ПредупреждатьОбОпасныхДействиях = False
        return manager.Создать(manager.Подключить(addr, "", False, protection), False)
    except Exception as e:  # noqa: BLE001
        first = str(e)
    try:
        return manager.Создать(str(f), False)
    except Exception as e:  # noqa: BLE001
        raise BridgeError(f"не вдалося підключити {f.name}: {first} | {e}") from None


def _with_params_file(base: str, params: dict | None, params_file: str) -> dict | None:
    """Параметри з JSON-файлу проєкту чи каталогу обміну: великі дані не треба переписувати в чат. Ключі з params
    мають перевагу. Файл, що не є JSON, приходить цілим рядком як Параметры.Текст."""
    if not params_file:
        return params
    v = _view_of(base)
    roots = [Path(os.path.realpath(x)) for x in (v.get("project_dir"), v.get("exchange_dir")) if x]
    p = Path(params_file)
    options = [p] if p.is_absolute() else [r / p for r in roots]
    real = next((r for r in (Path(os.path.realpath(o)) for o in options)
                 if r.is_file() and any(r.is_relative_to(x) for x in roots)), None)
    if real is None:
        raise BridgeError(f"params_file: немає файлу {params_file} у робочій папці проєкту чи в каталозі обміну "
                          f"({', '.join(map(str, roots)) or 'їх не задано'})")
    if real.stat().st_size > 4 * PARAMS_LIMIT:
        raise BridgeError("params_file завеликий")
    text = real.read_text(encoding="utf-8-sig")
    if real.suffix.lower() == ".json":
        try:
            data = json.loads(text)
        except ValueError as e:
            raise BridgeError(f"params_file: це не JSON: {e}") from None
        if not isinstance(data, dict):
            raise BridgeError("params_file: у JSON має бути обʼєкт {Имя: значение}")
    else:
        data = {"Текст": text}
    return {**data, **(params or {})}


def _view_of(base: str) -> dict:
    cfg, path = bc.load(bc.follow_moved(CONFIG_PATH))
    return bc.base_view(cfg, bc.load_registry(cfg, path), resolve_base(base))


def check_params(params: dict | None) -> dict:
    """Параметри для коду: JSON-обʼєкт з іменами-ідентифікаторами 1С. Повертає їх як є (або {})."""
    if not params:
        return {}
    if not isinstance(params, dict):
        raise BridgeError("params: потрібен обʼєкт {Имя: значение}")

    def walk(v, depth):
        if depth > 20:
            raise BridgeError("params: завелика вкладеність")
        if _is_ref(v):
            _check_ref(v)
        elif isinstance(v, dict):
            for k, x in v.items():
                if not str(k).isidentifier():
                    raise BridgeError(f"params: «{k}» не підходить як імʼя ключа Структуры 1С")
                walk(x, depth + 1)
        elif isinstance(v, list):
            for x in v:
                walk(x, depth + 1)
        elif not (v is None or isinstance(v, (str, int, float, bool))):
            raise BridgeError(f"params: значення типу {type(v).__name__} не підтримується")
    walk(params, 0)
    if len(json.dumps(params, ensure_ascii=False)) > PARAMS_LIMIT:
        raise BridgeError(f"params завеликі (понад {PARAMS_LIMIT} символів JSON)")
    return params


def _to_1c(c, v):
    """JSON → значення 1С: обʼєкт → Структура, список → Массив, рядок ISO-дати → Дата, null → Неопределено."""
    if _is_ref(v):
        return _ref(c, v)
    if isinstance(v, dict):
        s = c.NewObject("Структура")
        for k, x in v.items():
            s.Вставить(k, _to_1c(c, x))
        return s
    if isinstance(v, list):
        a = c.NewObject("Массив")
        for x in v:
            a.Добавить(_to_1c(c, x))
        return a
    return _param(c, v)


def _shown_code(code: str, params: dict) -> str:
    """Те, що бачить і схвалює людина: код і параметри, з якими він виконається."""
    if not params:
        return code
    text = json.dumps(params, ensure_ascii=False, indent=1)
    return code + "\n\n// ── Параметры (JSON), код бачить їх як змінну Параметры ──\n" + \
        "\n".join("// " + ln for ln in text.splitlines())


POST_FAILED = re.compile(r"не (вдалося|удалось) (провести|записати|записать)|failed to (post|write)", re.I)
DATA_EVENTS = {"New": "створено", "Update": "змінено", "Delete": "вилучено", "Post": "проведено",
               "Unpost": "скасовано проведення"}


def _written(text: str) -> list[str]:
    """Зміни даних із журналу реєстрації: «New|Справочник.Х|2» → «Справочник.Х: створено 2»."""
    out = []
    for ln in text.splitlines():
        event, _, rest = ln.partition("|")
        meta, _, n = rest.rpartition("|")
        out.append(f"{meta or '(без обʼєкта)'}: {DATA_EVENTS.get(event, event)} {n}")
    return sorted(out)[:50]


def _exec(base: str, db: dict, code: str, dry: bool, params: dict | None = None, safe: bool = True,
          ext: dict | None = None) -> dict:
    epf = _exec_epf(base, db)
    if ext:
        ans = epf.ВыполнитьКод(code, dry, _to_1c(_connections[base], params or {}), not safe,
                               _external(base, db, Path(ext["path"]), ext["sha256"]))
    elif not safe:
        ans = epf.ВыполнитьКод(code, dry, _to_1c(_connections[base], params or {}), True)
    elif params:
        ans = epf.ВыполнитьКод(code, dry, _to_1c(_connections[base], params))
    else:
        ans = epf.ВыполнитьКод(code, dry)
    res = {"success": bool(ans.Успех), "dry_run": bool(ans.Пробно), "result": str(ans.Результат or ""),
           "error": str(ans.Ошибка or ""), "messages": str(ans.Сообщения or ""), "safe_mode": bool(ans.БезопасныйРежим)}
    log = str(getattr(ans, "ЖурналОшибок", "") or "")
    if log:
        res["event_log"] = log[:4000]
    if dry and bool(getattr(ans, "ЖурналПрочитан", False)):  # None/немає ключа — журнал недоступний, факту не знаємо
        res["data_written"] = _written(str(getattr(ans, "Записано", "") or ""))
    warnings = []
    if ans.ТранзакцияНарушена:
        res["data_may_have_changed"] = True
        warnings.append("УВАГА: транзакцію завершено зсередини, дані могли змінитися навіть під час пробного запуску. "
                        "Негайно повідомте користувача й перевірте дані.")
    if not safe:
        res["safe_mode_off"] = "на прохання агента (повний доступ): код конфігурації міг писати файли"
    elif not res["safe_mode"] and base not in _safe_mode_warned:
        _remember_info(base, {"safe_mode": "не вмикається"})
        _safe_mode_warned.add(base)  # повторювати в кожній відповіді не треба: safe_mode = false видно й так
        warnings.append("Безпечний режим платформи не ввімкнувся (так буває із серверними базами): файли, COM і мережу "
                        "обмежує лише перевірка коду. Повідомте про це користувача один раз.")
    if re.search(r"уже происходили ошибки|вже відбувал\w* помилки|already (been )?errors", res["error"], re.I):
        warnings.append("Справжню помилку перехопив код конфігурації. Дивіться причини в error і event_log. "
                        "Якщо код конфігурації сам керує транзакціями або перевіряє ТранзакцияАктивна(), через Міст його "
                        "не виконати: попросіть користувача зробити цю дію в 1С."
                        + ("" if res.get("event_log") else " Якщо виняток ловить ваш код (Попытка), приберіть Попытка й "
                           "повторний запис: тоді error покаже першу помилку."))
    if (POST_FAILED.search(res["error"] + "\n" + res["result"]) and not res["messages"].strip()
            and not res.get("event_log")):
        warnings.append("Причини відмови немає в повідомленнях. Типові конфігурації зі звичайними формами не виводять "
                        "їх у зовнішньому зʼєднанні (#Если НЕ ВнешнееСоединение), тому Міст їх не бачить. Для документа, "
                        "який уже є в базі, причину покаже post_test (проводить у клієнті 1С). Для нового — "
                        "post_test(base, code=…, params=…) з цим самим кодом: він виконає його в клієнті 1С і теж відкотить.")
    if "безпечн" in res["error"].lower() or "безопасн" in res["error"].lower():
        warnings.append("Дію заборонив безпечний режим. Якщо її виконує код самої конфігурації, "
                        "таку зміну треба робити вручну в 1С.")
    if warnings:
        res["warning"] = " ".join(warnings)
    return res


# Платформа тримає посилання ЭтотУзел() у зʼєднанні. Траплялося, що після відкату першого звернення до нового плану
# обміну воно вказувало на вузол, якого немає: ПолучитьОбъект() = Неопределено, допомагало лише нове зʼєднання.
THIS_NODE = re.compile(r"\b(ЭтотУзел|ThisNode)\b", re.I)


def _preview_exec(base: str, db: dict, code: str, params: dict, safe: bool, ext: dict | None = None) -> dict:
    try:
        return _exec(base, db, code, True, params, safe, ext)
    finally:
        if THIS_NODE.search(code):
            _disconnect(base)


def _external_file(base: str, db: dict, name: str) -> dict:
    """Зовнішня обробка чи звіт для коду агента: лише з папки epf проєкту і лише за повного доступу."""
    if not _full_access(db):
        raise BridgeError(f"код зовнішніх обробок і звітів Міст не перевіряє, тож їх дозволено лише для копій з повним "
                          f"доступом (access=data, confirm=none, run_epf=free). Для '{base}' його вмикає людина в Пульті")
    f, rel = _epf_file(_view_of(base), name, (".epf", ".erf"))
    return {"path": str(f), "epf": rel, "sha256": bc.file_sha256(f)}


def _full_access(db: dict) -> bool:
    """Повний доступ, який людина ввімкнула в Пульті: зміни даних без підтверджень і запуск будь-яких обробок."""
    return db.get("access") == "data" and db.get("confirm") == "none" and db.get("run_epf") == "free"


def _pending_change(base: str, change_id: str, db: dict) -> dict:
    p = _pending.get(change_id)
    if not p or p["base"] != base:
        raise BridgeError("немає перегляду з таким change_id для цієї бази. Спершу викличте preview_code або enter_data")
    if time.time() > p["expires"]:
        _pending.pop(change_id, None)
        raise BridgeError("перегляд застарів. Повторіть " + ("enter_data" if p.get("kind") else "preview_code"))
    if p["fp"] != _fingerprint(db):
        _pending.pop(change_id, None)
        raise BridgeError("після пробного запуску змінилися реквізити підключення до бази, тому нічого не застосовано. "
                          "Повторіть preview_code")
    return p


def _apply_exec(base: str, p: dict) -> dict:
    """У COM-потоці, безпосередньо перед записом: база й права ті самі, що під час пробного запуску."""
    _, db = allowed_base(base, "data")
    if _fingerprint(db) != p["fp"]:
        raise BridgeError("змінилися реквізити підключення до бази, тому нічого не застосовано. Повторіть preview_code")
    if not p.get("safe", True) and not _full_access(db):
        raise BridgeError("для бази вже немає повного доступу, тому без безпечного режиму нічого не застосовано. "
                          "Повторіть preview_code")
    if p.get("epf") and not _full_access(db):
        raise BridgeError("для бази вже немає повного доступу, тому зовнішню обробку не виконано. Повторіть preview_code")
    return _exec(base, db, p["code"], False, p.get("params"), p.get("safe", True), p.get("epf"))


ENTRY_TTL = 60 * 60       # людина читає картку довше, ніж код
ENTRY_KEEP_DAYS = 180     # скільки зберігати стан «до» для скасування


def _entries_dir() -> Path:
    cfg, path = bc.load(bc.follow_moved(CONFIG_PATH))
    d = bc.data_dir(cfg, path) / "entries"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _may_post(db: dict) -> bool:
    return db.get("access") == "data" or bool(db.get("entry_post"))


def _entry_preview(base: str, db: dict, items: list[dict]) -> dict:
    """У COM-потоці. Робоча база: обʼєкти лише в памʼяті, у базу нічого не пишеться. Копія: ще й пробний запис з відкатом."""
    c = _ctx(base, db)
    w = entry.Writer(c, items, _ref)
    w.build()
    res = {"card": w.card(), "check": w.signature(), "versions": w.versions(),
           "warnings": [f"№{o['item']['n']}: {x}" for o in w.objs for x in o["warn"]]}
    if not db.get("prod"):
        res["trial"] = w.write(True)["written"]
    return res


def _entry_apply(base: str, change_id: str, p: dict) -> dict:
    """У COM-потоці, безпосередньо перед записом: база, права й дані ті самі, що бачила людина."""
    _, db = allowed_base(base, "entry", prod=True)
    if _fingerprint(db) != p["fp"]:
        raise BridgeError("змінилися реквізити підключення до бази, тому нічого не записано. Повторіть enter_data")
    c = _ctx(base, db)
    tag = f"Пакет {change_id}" + (f": {p['note']}" if p["note"] else "")
    if p["kind"] == "undo":
        return entry.undo(c, p["done"], _ref, "Скасування. " + tag)
    if not _may_post(db) and any(i["post"] for i in p["items"]):
        raise BridgeError("проводити документи через асистента вже не дозволено. Нічого не записано")
    if any(not entry.allowed_by_list(i["object"], db.get("entry_objects") or "") for i in p["items"]):
        raise BridgeError("людина змінила список обʼєктів, які можна вносити. Нічого не записано")
    w = entry.Writer(c, p["items"], _ref, p["versions"])
    w.build()
    if w.signature() != p["check"]:
        raise BridgeError("дані в базі змінилися після перегляду, тому нічого не записано. Повторіть enter_data")
    return w.write(False, tag)


def _entry_saved(base: str, change_id: str, p: dict, db: dict, res: dict) -> None:
    d = _entries_dir()
    for f in d.glob("*.json"):
        if time.time() - f.stat().st_mtime > ENTRY_KEEP_DAYS * 86400:
            f.unlink(missing_ok=True)
    if p["kind"] == "undo":
        f = d / f"{p['done']['id']}.json"
        done = {**p["done"], "undone": dt.datetime.now().isoformat(timespec="seconds"), "undone_by": change_id}
        for x in d.glob("*.json"):
            old, hit = bc.read_json(x, None) or {}, False
            for r in old.get("written") or []:
                for bk in res.get("_back") or []:
                    if x != f and r.get("uuid") == bk["uuid"] and r.get("_version") == bk["was"]:
                        r["_version"], hit = bk["now"], True
            if hit:
                bc.write_json(x, old)
                x.with_name(x.name + ".bak").unlink(missing_ok=True)
    else:
        f = d / f"{change_id}.json"
        done = {"id": change_id, "ts": dt.datetime.now().isoformat(timespec="seconds"), "base": base,
                "identity": [db.get(k) or "" for k in ("type", "path", "server", "ref")], "note": p["note"],
                "written": res["written"]}
    bc.write_json(f, done)
    f.with_name(f.name + ".bak").unlink(missing_ok=True)


def _entry_pending(base: str, db: dict, p: dict) -> dict:
    now = time.time()
    for k in [k for k, v in _pending.items() if now > v["expires"]]:
        _pending.pop(k, None)
    cid = uuid.uuid4().hex[:12]
    where = "РОБОЧА БАЗА" if db.get("prod") else "Копія"
    head = f"{where} «{db.get('name') or base}»" + (f"\nНавіщо: {p['note']}" if p["note"] else "")
    _pending[cid] = {**p, "base": base, "expires": now + ENTRY_TTL, "fp": _fingerprint(db), "shown": f"{head}\n\n{p['card']}",
                     "preview": {"result": "", "messages": "", "safe_mode": True}}
    return {"change_id": cid, "confirm": db.get("confirm", "each"),
            "next": "Коротко скажіть користувачу, що буде внесено, й викличте apply_code(base, change_id)"
                    + (": підтвердження не потрібне (confirm=none)." if db.get("confirm") == "none" else
                       ": Міст покаже картку в Пульті, запис буде лише після «Дозволити».")
                    + " Скасувати внесене: enter_data(base, undo=change_id)."}


def _ask_code_approval(base: str, change_id: str, p: dict) -> tuple[str, bool]:
    with bc.locked():
        cfg, path, reg = _settings_ctx()
        known = {r["id"] for r in bc.load_requests(cfg, path)}
        expires = dt.datetime.fromtimestamp(p["expires"]).isoformat(timespec="seconds")
        entered = p.get("kind") in ("entry", "undo")
        why = ("скасувати внесені дані" if p.get("kind") == "undo" else "внести дані" if entered else "змінити дані") + (
            " у РОБОЧІЙ базі" if (cfg["bases"].get(base) or {}).get("prod") else " в базі")
        req = bc.add_code_request(cfg, path, reg, base, change_id, p["shown"], p["preview"], expires,
                                  "data" if entered else "code", why)
        return req["id"], req["id"] not in known


# ───────────────────────────── інструменти MCP ─────────────────────────────

def _err(e: Exception) -> dict:
    return {"error": str(e)}


@mcp.tool()
async def list_bases() -> dict:
    """Бази, до яких дозволено доступ, без підключення до них. production = true — РОБОЧА база: лише читання і, якщо
    access = "entry", внесення даних через enter_data."""
    try:
        cfg = load_config()
        reg = registry_bases(cfg)
        out = []
        for bid, prof in cfg.get("bases", {}).items():
            if (prof.get("copy") is True or prof.get("prod") is True) and bid in reg:
                prof = bc.effective(prof)
                out.append({"base": bid, **({"production": True} if prof.get("prod") else {}), "name": reg[bid].get("name", bid), "path": reg[bid].get("path") or f'{reg[bid].get("server")}/{reg[bid].get("ref")}',
                            "type": reg[bid].get("type", "file"),
                            "access": prof.get("access", "read"), "confirm": prof.get("confirm", "each"),
                            "config_access": prof.get("config_access", "read"),
                            "project_dir": (prof.get("dev") or {}).get("project_dir", ""),
                            "note": prof.get("note", "")})
        return {"bases": out, "hint": "Перед роботою з кодом чи конфігурацією бази викличте project_info(base). "
                                      "Налаштування змінюються через settings_base або в Пульті (settings_get(open_panel=\"bases\"))."}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool()
async def base_info(base: str) -> dict:
    """Конфігурація бази: назва, версія, режим сумісності, версія платформи, основний режим запуску
    (звичайний/керований застосунок), кількість обʼєктів, встановлені розширення. Перше підключення до бази триває 10–20 с."""
    try:
        _, db = allowed_base(base, prod=True)
        res = await _run(_base_info, base, db)
        if db.get("prod"):
            res["production"] = True
            if res.get("full_rights") and db.get("access") != "entry":
                res["advice"] = ("Користувач 1С має повні права. Для режиму «Лише дивитись» надійніше завести в базі окремого "
                                 "користувача з правами лише на читання: тоді запис заборонить і сама 1С. Скажіть про це один раз.")
            audit({"tool": "base_info", "base": base})
            return res
        mode = str(res.get("default_run_mode") or "").lower()
        forms = ("звичайні" if ("обычн" in mode or "ordinary" in mode or "звичайн" in mode) else "керовані") if mode else ""
        await asyncio.to_thread(_remember_info, base, res, forms)
        trs = _testrunner_status()
        res["testrunner"] = {"active_base": trs.get("active", ""), "this_base_active": trs.get("active") == base,
                             "config": trs.get("configs", {}).get(base, "")}
        audit({"tool": "base_info", "base": base})
        return res
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool()
async def list_metadata(base: str, kind: str, mask: str = "") -> dict:
    """Список обʼєктів метаданих одного виду (Справочники, Документы, РегистрыНакопления, Отчеты,
    Обработки, ОбщиеМодули, HTTPСервисы, …). mask: відбір за частиною імені або синоніма, без урахування регістру
    (регулярний вираз, напр. "Конвертац" або "^Обмен"). Великі види (сотні обʼєктів) краще викликати з mask."""
    try:
        _, db = allowed_base(base, prod=True)
        res = await _run(_list_metadata, base, db, kind, mask)
        audit({"tool": "list_metadata", "base": base, "kind": kind, "mask": mask})
        return res
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool()
async def describe_object(base: str, full_name: str, attribute: str = "", full_types: bool = False) -> dict:
    """Структура обʼєкта: реквізити з типами, табличні частини, виміри/ресурси регістрів, рухи документа,
    форми з типом (Обычная / Управляемая). full_name: «Документ.РеализацияТоваровУслуг».
    Складений тип із понад 5 варіантів показується коротко («складений тип, 80 варіантів»), а повтор — «як у …».
    Усі типи одного реквізиту: attribute="Субконто1". Усі типи всіх реквізитів: full_types=true (довго)."""
    try:
        _, db = allowed_base(base, prod=True)
        res = await _run(_describe, base, db, full_name, full_types or bool(attribute), attribute)
        audit({"tool": "describe_object", "base": base, "object": full_name})
        return res
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool()
async def run_query(base: str, text: str, params: dict | None = None, limit: int = 0) -> dict:
    """Виконати запит мовою запитів 1С (лише читання) і повернути таблицю.
    params: параметри запиту {Имя: значение}: рядки, числа, дати ISO, списки для «В (&Список)», посилання
    {"$ref": "ПланСчетов.Хозрасчетный.Товары"} або {"$ref": "Справочник.Контрагенты", "uuid": "…"}. limit: максимум рядків
    (за замовчуванням із конфігу). Можна пакетний запит з тимчасовими таблицями (ПОМЕСТИТЬ / УНИЧТОЖИТЬ):
    вони живуть лише в межах цього запиту; повертається результат останнього запиту пакета."""
    try:
        cfg, db = allowed_base(base, prod=True)
        lim = min(limit or cfg["limits"]["rows"], cfg["limits"]["rows"])
        res = await _run(_query, base, db, text, params or {}, lim, cfg["limits"]["cell_chars"])
        audit({"tool": "run_query", "base": base, "query": text, "rows": res["total"]})
        return res
    except Exception as e:  # noqa: BLE001
        audit({"tool": "run_query", "base": base, "query": text, "error": str(e)})
        res = _err(e)
        hints = _query_hints(text, str(e))
        try:
            names = await _run(_query_names_hint, base, db, text, str(e))
            hints = ([names] if names else []) + hints
        except Exception:  # noqa: BLE001 — підказка не повинна ховати саму помилку
            pass
        if hints:
            res["hint"] = "Можлива причина: " + "; ".join(hints)
        return res


# виклики, після яких дані можуть змінитися. Самого тексту замало: запис буває всередині процедур конфігурації,
# тому «лише читає» кажемо, тільки коли й журнал реєстрації не показав змін (data_written = [])
WRITE_OPS = re.compile(r"\.\s*(Записать|Удалить|УстановитьПометкуУдаления|ОтменитьПроведение|Провести|Заблокировать"
                       r"|Write|Delete|SetDeletionMark|UndoPosting|Lock)\s*\(|\bУстановить\s*\(|\.Set\s*\(|"
                       r"\.\s*(Сохранить|Save)\s*\(|ОбменДанными|DataExchange|\bВыполнитьОбмен|Константы\.\w+\.Установить", re.I)


@mcp.tool()
async def preview_code(base: str, code: str, params: dict | None = None, safe_mode: bool = True,
                       test: bool = False, params_file: str = "", epf: str = "") -> dict:
    """ПРОБНИЙ запуск коду 1С, що змінює дані (лише для баз з access = "data").
    Код виконується в транзакції, яку Міст потім відкочує, і в безпечному режимі платформи. Видно результат
    (змінна `Результат`), помилки й повідомлення (`Сообщить`). Повної гарантії немає: код самої конфігурації,
    який викликає ваш код, може керувати транзакціями. Якщо у відповіді є data_may_have_changed або warning,
    одразу повідомте користувача. Нічого ризикованого «на пробу» не запускайте.
    Повертає change_id і confirm бази. confirm = "each" (за замовчуванням): викличте apply_code, і зміну
    схвалюватиме людина в Пульті. confirm = "none" (власник дозволив заздалегідь): якщо пробний запуск робить саме те,
    що треба, одразу викличте apply_code і коротко повідомте про зміну.
    test=true — лише перевірка (тестові дані, проба логіки): change_id не видається, застосувати запуск неможливо.
    data_written — що код справді записав під час проби (з журналу реєстрації, також через процедури конфігурації);
    немає цього поля — журнал недоступний, і чи були зміни, невідомо.
    params: дані для коду {Имя: значение}; код бачить їх як змінну Параметры (обʼєкт → Структура, список → Массив,
    рядок ISO-дати → Дата, {"$ref": "Справочник.Х.Предвизначене"} або {"$ref": "Справочник.Х", "uuid": "…"} →
    посилання). params_file: великі дані з файлу в проєкті чи каталозі обміну (JSON-обʼєкт, а інший файл приходить
    цілим рядком у Параметры.Текст). Передавайте дані тут, а не вписуйте їх у текст коду: так дешевше й видно людині.
    Заборонено: керування транзакціями, файли (зокрема ОткрытьФайл), COM, мережа, запуск програм, фонові завдання,
    безпечний і привілейований режими, Выполнить/Вычислить, Новый("Тип"). ЗаписьXML/ЗаписьJSON у рядок дозволено.
    Транзакцію відкриває й завершує Міст. Якщо помилка — дивіться error (з причинами) і event_log
    (помилки цього сеансу з журналу реєстрації).
    epf — зовнішня обробка з <project_dir>\\epf: код бачить її обʼєкт як змінну Обработка й може викликати експортні
    функції модуля обʼєкта (Результат = Обработка.Розібрати(Параметры.Текст)). Транзакція, відкат і безпечний режим ті
    самі. Код самої обробки Міст не перевіряє, тому лише для копій з повним доступом.
    safe_mode=false — без безпечного режиму платформи, лише для копій з повним доступом (access=data, confirm=none,
    run_epf=free). Потрібно, коли код САМОЇ конфігурації пише тимчасові файли (напр. завантаження правил обміну БСП)
    і падає з «Встановлений безпечний режим». Ваш код перевіряється так само, транзакція так само відкочується,
    але файли, які встигне записати конфігурація, лишаються. apply_code виконає зміну в тому самому режимі."""
    try:
        _, db = allowed_base(base, "data")
        if not safe_mode and not _full_access(db):
            raise BridgeError(f"safe_mode=false дозволено лише для копій з повним доступом (access=data, confirm=none, "
                              f"run_epf=free). Для '{base}' його вмикає людина в Пульті: «Без запитань»")
        try:
            code = guard.normalize_code(code)
        except ValueError as e:
            raise BridgeError(str(e)) from None
        bad = guard.check_code(code)
        if bad:
            raise BridgeError(guard.explain(bad))
        params = check_params(_with_params_file(base, params, params_file))
        ext = await asyncio.to_thread(_external_file, base, db, epf) if epf else None
        res = await _run(_preview_exec, base, db, code, params, safe_mode, ext)
        if ext:
            res["epf"] = {k: ext[k] for k in ("epf", "sha256")}
        cid = ""
        read_only = (res["success"] and not WRITE_OPS.search(code) and not res.get("data_may_have_changed")
                     and res.get("data_written") == [])
        if read_only:
            res["read_only"] = True
        if test:
            res["test"] = True
            if res["success"]:
                res["next"] = ("Це була лише перевірка: зміни відкочено, застосувати їх не можна. Для справжньої зміни "
                               "викличте preview_code без test і зі справжніми даними.")
        elif res["success"]:
            now = time.time()
            for k in [k for k, v in _pending.items() if now > v["expires"]]:
                _pending.pop(k, None)
            cid = uuid.uuid4().hex[:12]  # новий для кожного запуску: старе схвалення не підійде
            shown = _shown_code(code, params) + ("" if safe_mode else "\n// ── Без безпечного режиму платформи ──")
            if ext:
                shown += f"\n// ── Обработка = {ext['epf']} (SHA-256 {ext['sha256']}) ──"
            _pending[cid] = {"base": base, "code": code, "params": params, "shown": shown, "safe": safe_mode, "epf": ext,
                             "expires": now + PENDING_TTL, "fp": _fingerprint(db),
                             "preview": {"result": res["result"][:4000], "messages": res["messages"][:4000],
                                         "safe_mode": res["safe_mode"]}}
            res["change_id"] = cid
            res["confirm"] = db.get("confirm", "each")
            res["next"] = ("Якщо це потрібна зміна, викличте apply_code(base, change_id): підтвердження користувача не "
                           "потрібне (confirm=none). Якщо це була лише перевірка чи тестові дані, apply_code НЕ викликайте; "
                           "для таких запусків є test=true"
                           if res["confirm"] == "none" else
                           "Коротко поясніть користувачу зміну й викличте apply_code(base, change_id): "
                           "Міст покаже код у Пульті й дочекається рішення людини.")
            if read_only:
                res["next"] = "Код лише читає дані (журнал реєстрації змін не показав): apply_code не викликайте."
            elif "data_written" not in res and not WRITE_OPS.search(code):
                res["next"] += (". Чи змінює код дані, невідомо: журнал реєстрації недоступний, а запис може бути "
                                "всередині процедур конфігурації")
        audit({"tool": "preview_code", "base": base, "change_id": cid, "code": _shown_code(code, params)[:20000],
               "safe_mode": safe_mode, "test": test, "data_written": res.get("data_written"), "success": res["success"],
               "error": res["error"], "warning": res.get("warning", "")})
        return res
    except Exception as e:  # noqa: BLE001
        audit({"tool": "preview_code", "base": base, "code": code, "error": str(e)})
        return _err(e)


@mcp.tool()
async def apply_code(base: str, change_id: str, wait: int = 100) -> dict:
    """ЗАСТОСУВАТИ зміну даних, яку перед тим перевірено preview_code (той самий код, не старіше 15 хв, один раз).
    confirm = "each": Міст показує код у Пульті («Запити асистента») і чекає рішення людини до wait секунд.
    Згода в чаті його не замінює. Якщо у відповіді needs_approval, попросіть користувача схвалити зміну в Пульті
    й викличте apply_code ще раз з тим самим change_id. Якщо confirm = "none", зміна застосовується одразу.
    Так само записує пакет, підготовлений enter_data (перегляд діє годину; у робочій базі підтвердження завжди)."""
    try:
        entered = (_pending.get(change_id) or {}).get("kind") in ("entry", "undo")
        # невідомий change_id: далі буде своя відмова, зрозуміліша за відмову в правах
        need = ("entry", True) if entered else ("data", False) if change_id in _pending else ("read", True)
        _, db = allowed_base(base, *need)
        p = _pending_change(base, change_id, db)
        rid = ""
        if db.get("confirm", "each") != "none":
            rid, created = await asyncio.to_thread(_ask_code_approval, base, change_id, p)
            if created:
                _open_panel("requests")
            end = time.monotonic() + max(0, min(int(wait), 600))
            state, reason = await asyncio.to_thread(bc.code_request_state, rid)
            while state == "pending" and time.monotonic() < end:
                await asyncio.sleep(1)
                state, reason = await asyncio.to_thread(bc.code_request_state, rid)
            if state == "pending":
                audit({"tool": "apply_code", "base": base, "change_id": change_id, "request": rid, "waiting": True})
                return {"needs_approval": True, "request": rid, "change_id": change_id,
                        "message": "Зміну ще не застосовано: чекаємо рішення людини в Пульті → «Запити асистента». "
                                   "Після схвалення викличте apply_code ще раз з тим самим change_id."}
            if state != "approved":
                _pending.pop(change_id, None)
                raise BridgeError("людина відхилила зміну в Пульті" if state == "rejected" else
                                  "запит на зміну вже не чинний" + (f": {reason}" if reason else "")
                                  + f". Нічого не застосовано. За потреби повторіть {'enter_data' if entered else 'preview_code'}")
            # за час очікування налаштування могли змінитися
            _, db = allowed_base(base, *need)
            p = _pending_change(base, change_id, db)
        if _pending.pop(change_id, None) is not p:
            raise BridgeError("цю зміну вже застосовано")
        if rid:
            await asyncio.to_thread(bc.consume_code_request, rid, base, change_id, p["shown"])
        if entered:
            res = await _run(_entry_apply, base, change_id, p)
            try:  # дані вже записано: збій у допоміжному файлі не повинен виглядати як відмова
                await asyncio.to_thread(_entry_saved, base, change_id, p, db, res)
            except Exception as e:  # noqa: BLE001
                res["warning"] = f"Дані записано, але стан для скасування не збережено: {e}"
            res.pop("_back", None)
            if "written" in res:
                res["written"] = [{k: x for k, x in w.items() if not k.startswith("_")} for w in res["written"]]
                res["undo"] = f"enter_data(\"{base}\", undo=\"{change_id}\")"
            audit({"tool": "apply_code", "base": base, "change_id": change_id, "request": rid, "code": p["shown"][:20000],
                   "production": bool(db.get("prod")), "success": True, "error": "",
                   "result": json.dumps(res.get("written") or res.get("undone"), ensure_ascii=False)[:4000]})
            return {"success": True, **res}
        res = await _run(_apply_exec, base, p)
        audit({"tool": "apply_code", "base": base, "change_id": change_id, "request": rid, "code": p["shown"][:20000],
               "success": res["success"], "error": res["error"], "result": res["result"][:2000],
               "warning": res.get("warning", "")})
        return res
    except Exception as e:  # noqa: BLE001
        text = str(e) if isinstance(e, (BridgeError, entry.EntryError, bc.ConfigError)) else entry.com_text(e)
        audit({"tool": "apply_code", "base": base, "change_id": change_id, "error": text})
        return {"error": text}


@mcp.tool()
async def enter_data(base: str, items: list[dict] | None = None, note: str = "", undo: str = "") -> dict:
    """ВНЕСТИ ДАНІ готовими полями, без коду: створити чи змінити елементи довідників і документи. Єдиний спосіб запису в
    РОБОЧУ базу (production, access = "entry"); у копіях теж зручніший за preview_code для звичайного внесення.
    Сам нічого не записує: показує картку й повертає change_id, записує apply_code після рішення людини.
    items — список, до 200 обʼєктів, усе однією транзакцією:
    {"create": "Справочник.Контрагенты", "as": "к1", "fields": {"Наименование": "…", "КодПоЕДРПОУ": "…"}} — новий елемент
    ("group": true — група); {"create": "Документ.Х", "fields": {…, "Контрагент": {"$new": "к1"}}, "tables": {"Товары":
    [{…}, {…}]}, "fill_from": посилання} — документ, за потреби на підставі іншого; {"update": посилання, "fields": {…},
    "tables": {…} — замінити всі рядки, "add_rows": {…} — додати рядки}.
    Значення: рядок, число, true/false, дата ISO, null; посилання — {"$ref": "Справочник.Х", "code"|"name"|"number"|"uuid":
    "…"} або {"$ref": "Справочник.Х", "by": {"КодПоЕДРПОУ": "…"}}, має знайтися рівно один (номер документа повторюється щороку: додайте "date": "2026-01-31"); значення переліку — рядком за
    імʼям; обʼєкт із цього ж пакета — {"$new": "к1"}. Документ записується НЕпроведеним; "post": true — провести, якщо це
    дозволено в базі. Дату, номер і код, яких немає у fields, ставить база.
    1С мовчки обрізає довгі рядки й очищає значення чужого типу: Міст таке помічає й відмовляє з поясненням.
    warnings — незаповнені обовʼязкові реквізити, однакова назва: виправте пакет або скажіть людині.
    Суми рядків і підсумки, які в 1С рахує форма, передавайте самі. note — одне речення для людини: звідки дані й навіщо.
    undo — change_id записаного раніше пакета: нове буде позначено на видалення, змінене повернуто (теж через apply_code)."""
    shown = ""
    try:
        _, db = allowed_base(base, "entry", prod=True)
        note = " ".join(str(note or "").split())[:300]
        if undo:
            f = _entries_dir() / f"{undo}.json"
            done = bc.read_json(f, None) if re.fullmatch(r"[0-9a-f]{12}", undo) else None
            if not done or done["base"] != base or done["identity"] != [db.get(k) or "" for k in ("type", "path", "server", "ref")]:
                raise BridgeError(f"немає записаного пакета «{undo}» для цієї бази")
            if done.get("undone"):
                raise BridgeError(f"цей пакет уже скасовано {done['undone']}")
            shown = entry.undo_card(done)
            res = _entry_pending(base, db, {"kind": "undo", "done": done, "card": shown, "note": note})
        else:
            pack = entry.check_items(items, db.get("entry_objects") or "", _may_post(db))
            p = await _run(_entry_preview, base, db, pack)
            shown = p["card"]
            res = _entry_pending(base, db, {"kind": "entry", "items": pack, "card": shown, "check": p["check"],
                                            "versions": p["versions"], "note": note})
            if p["warnings"]:
                res["warnings"] = p["warnings"][:50]
            if "trial" in p:
                res["trial"] = "пробний запис у копії успішний, зміни відкочено"
        audit({"tool": "enter_data", "base": base, "change_id": res["change_id"], "code": shown[:20000], "undo": undo,
               "production": bool(db.get("prod"))})
        return {"card": _clip(shown, 6000), **res}
    except Exception as e:  # noqa: BLE001
        text = str(e) if isinstance(e, (BridgeError, entry.EntryError, bc.ConfigError)) else entry.com_text(e)
        audit({"tool": "enter_data", "base": base, "code": shown[:20000], "error": text})
        return {"error": text}


REPORT_OPS = {"=": "Равно", "<>": "НеРавно", ">": "Больше", ">=": "БольшеИлиРавно", "<": "Меньше", "<=": "МеньшеИлиРавно",
              "in": "ВСписке", "not in": "НеВСписке", "in hierarchy": "ВИерархии", "contains": "Содержит",
              "filled": "Заполнено", "not filled": "НеЗаполнено"}


def _report_filters(filters: list[dict] | None) -> list[dict]:
    out = []
    for f in filters or []:
        if not isinstance(f, dict) or not f.get("field"):
            raise BridgeError('filters: [{"field": "Контрагент", "op": "=", "value": …, "as": "auto"}]')
        extra = set(f) - {"field", "op", "value", "as"}
        op = f.get("op", "in" if isinstance(f.get("value"), list) else "=")
        kind = REPORT_OPS.get(str(op).lower(), op if op in REPORT_OPS.values() else "")
        to = f.get("as", "auto")
        if extra or not kind or to not in ("auto", "user", "fixed", "settings"):
            raise BridgeError(f"filters: не розумію {f}. op: {', '.join(REPORT_OPS)}; as: auto | user | fixed | settings")
        out.append({"Поле": str(f["field"]), "Вид": kind, "Значение": f.get("value"), "Куда": to})
    return out


def _clip(s: str, n: int) -> str:
    return s if len(s) <= n else f"{s[:n]}… (ще {len(s) - n} символів)"


def _report(base: str, db: dict, name: str, ext: dict | None, task: dict) -> dict:
    epf = _exec_epf(base, db)
    c = _connections[base]
    if ext:
        obj = _external(base, db, Path(ext["path"]), ext["sha256"])
    else:
        md = c.Метаданные.Отчеты.Найти(name)
        if md is None:
            names = [md.Имя for md in _items(c.Метаданные.Отчеты)]
            near = _near(name, names)
            raise BridgeError(f"немає звіту «{name}»" + (f". Схожі: {', '.join(near)}" if near else ""))
        obj = getattr(c.Отчеты, name).Создать()
    ans = epf.СформироватьОтчет(obj, _to_1c(c, task))
    lines = lambda s: [ln for ln in str(s or "").replace("\r", "").split("\n") if ln]  # noqa: E731
    res = {"success": not ans.Ошибка, "variant": str(ans.Вариант or ""),
           "variants": [ln.replace("|", ": ", 1) for ln in lines(ans.Варианты)]}
    if ans.Ошибка:
        res["error"] = str(ans.Ошибка)
    else:
        res.update(rows=int(ans.Строк), columns=int(ans.Колонок), settings=lines(ans.Настройки),
                   head=[_clip(ln, 400) for ln in lines(ans.Начало)], tail=[_clip(ln, 400) for ln in lines(ans.Конец)])
        if ans.Файл:
            res["html"] = str(ans.Файл)
        if not ans.Строк:
            res["note"] = "звіт порожній: перевірте період і відбори"
    if str(ans.Сообщения or "").strip():
        res["messages"] = str(ans.Сообщения).strip()[:4000]
    if ans.ТранзакцияНарушена:
        res["data_may_have_changed"] = True
        res["warning"] = "Код звіту завершив транзакцію зсередини: дані могли змінитися. Негайно повідомте користувача."
    return res


@mcp.tool()
async def report_run(base: str, report: str, variant: str = "", params: dict | None = None,
                     filters: list[dict] | None = None, rows: int = 30, html: bool = False) -> dict:
    """Сформувати звіт на СКД через COM і повернути його текст: перевірка звіту без екрана (access = "data").
    report: імʼя звіту конфігурації ("ОборотноСальдоваяВедомость") або файл .erf з <project_dir>\\epf (для файлу
    потрібен повний доступ). variant: імʼя чи назва варіанта (порожньо — перший). params: {імʼя параметра СКД:
    значення}; період — {"ДатаНачала": "2026-01-01", "ДатаОкончания": "2026-01-31T23:59:59"}; посилання — {"$ref": …},
    як у run_query. filters: [{"field": "Контрагент", "op": "=", "value": …, "as": "auto"}]; op: = <> > >= < <= in,
    not in, in hierarchy, contains, filled, not filled. as: user — у користувацькі налаштування варіанта, fixed — у
    фіксовані (так БСП передає «Отбор» з параметрів форми), settings — у налаштування варіанта, auto — user, якщо
    такий відбір у варіанті є, інакше settings. Поведінка user і fixed у звітах БСП різна: перевіряйте обидві.
    Відповідь: rows, columns, head — перші rows рядків "номер<Tab>комірка | комірка", tail — останні 10 (підсумки),
    settings — що куди встановлено, html=true — ще й файл у каталозі обміну. Усе в транзакції, яку відкочено.
    Код форми звіту тут не виконується: якщо він міняє налаштування, перевіряйте form_check."""
    try:
        _, db = allowed_base(base, "data")
        ext = await asyncio.to_thread(_external_file, base, db, report) if report.lower().endswith(".erf") else None
        name = re.sub(r"^(Отчет|Report)\.", "", report.strip())
        if not ext and not name.isidentifier():
            raise BridgeError("report: імʼя звіту конфігурації або файл .erf")
        out = ""
        if html:
            if not db.get("exchange_dir"):
                raise BridgeError("html: для бази не задано каталог обміну (exchange_dir), його задає людина в Пульті")
            Path(db["exchange_dir"]).mkdir(parents=True, exist_ok=True)
            out = str(Path(db["exchange_dir"]) / f"report-{Path(name).stem}-{_stamp()}.html")
        task = {"Вариант": variant, "Параметры": check_params(params), "Отборы": _report_filters(filters),
                "Строк": max(1, min(int(rows), 500)), "Конец": 10, "Файл": out}
        check_params({"Отборы": task["Отборы"]})
        started = time.monotonic()
        res = await _run(_report, base, db, name, ext, task)
        res["seconds"] = round(time.monotonic() - started, 1)
        audit({"tool": "report_run", "base": base, "report": report, "variant": res["variant"], "params": params,
               "filters": filters, "success": res["success"], "error": res.get("error", "")})
        return res
    except Exception as e:  # noqa: BLE001
        audit({"tool": "report_run", "base": base, "report": report, "error": str(e)})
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
        _, db = allowed_base(base, "read", prod=True)
        cfg, path = bc.load(bc.follow_moved(CONFIG_PATH))
        v = bc.base_view(cfg, bc.load_registry(cfg, path), base)
        if v.get("prod"):
            audit({"tool": "project_info", "base": base})
            can = v["access"] == "entry"
            return {**{k: v[k] for k in ("id", "name", "note", "type", "access", "rules", "info")}, "production": True,
                    "meaning": _prod_text(base, v),
                    **({"entry_objects": v.get("entry_objects") or "усі довідники й документи, крім службових",
                        "entry_post": bool(v.get("entry_post")),
                        "entry_hint": "Порядок: знайти посилання через run_query → enter_data (перегляд, нічого не пише) → "
                                      "коротко пояснити людині → apply_code → людина підтверджує в Пульті"} if can else {}),
                    "hint": "Доробки робіть у проєкті копії цієї бази. Великі вибірки робіть з відборами: у базі працюють люди."}
        res = {k: v[k] for k in ("id", "name", "note", "type", "access", "confirm", "config_access", "extensions",
                                 "run_epf", "exchange_dir", "project_dir", "approach", "prefix", "marker_begin", "marker_end", "checks", "commit_before", "rules", "info")}
        res["config_access_meaning"] = CONFIG_ACCESS_TEXT.get(v["config_access"], "")
        res["run_epf_meaning"] = {
            "off": "запуск зовнішніх обробок у клієнті 1С вимкнено",
            "each": "enterprise_run: обробки з <project_dir>\\epf, кожен запуск дозволяє людина в Пульті",
            "allowed": "enterprise_run: обробки з <project_dir>\\epf; людина підтверджує лише нову або змінену обробку",
            "free": "enterprise_run: будь-яка обробка з <project_dir>\\epf запускається без підтверджень",
        }.get(v.get("run_epf") or "off", "")
        if (v.get("info") or {}).get("safe_mode"):
            res["safe_mode_note"] = ("Безпечний режим платформи в цій базі через COM не вмикається (так буває із "
                                     "серверними): код preview_code обмежує лише перевірка тексту й відкат транзакції.")
        res["approach_meaning"] = APPROACH_TEXT.get(v["approach"], "")
        res["platform_bin"] = db.get("v8path", "")
        res["xml_dump"] = str(Path(v["project_dir"]) / "src" / "cf") if v["project_dir"] else ""
        res["designer_tools"] = ("Вивантаження, перевірка й завантаження конфігурації: designer_dump, designer_check, "
                                 "designer_load (пароль бази Міст підставляє сам; не просіть його й не запускайте 1cv8 напряму).")
        trs = _testrunner_status()
        res["testrunner"] = {"active_base": trs.get("active", ""), "this_base_active": trs.get("active") == base,
                             "config": trs.get("configs", {}).get(base, ""),
                             "hint": "Тести YaXUnit (yaxunit-runner) працюють з активною базою. Увімкнути для цієї бази: settings_project_files(base, testrunner=true)."}
        res["designer_tools"] += (" Розширення: список дає base_info, далі designer_dump/load/check з extension. "
                                  "Окремі обʼєкти: designer_dump(objects=[...]).")
        compat = str((v.get("info") or {}).get("compatibility") or "")
        if "8_2" in compat or "8.2" in compat or "8_1" in compat:
            res["testrunner"]["hint"] = ("Режим сумісності 8.2: розширень і YaXUnit тут немає, тому тести недоступні. "
                                         "Перевіряйте через designer_check і відкривайте форму в 1С.")
        tools = bc.dev_tools(cfg)
        res["dev_tools"] = {**tools, "hint": (
            "Перевірка коду BSL LS: bsl_ls_cmd (або MCP bsl-language-server, якщо підключено). "
            "Скіли 1С (meta-*, form-*, cfe-*, epf-*, skd-*) зʼявляться в робочій папці після settings_project_files."
            + (f" Бракує: {', '.join(tools['missing'])}. Попросіть користувача відкрити Пульт → «Налаштування» → «Стан системи» і натиснути «Встановити» або «Завантажити»."
               if tools["missing"] else ""))}
        if v.get("project_dir_auto"):
            res["hint"] = ("Робоча папка за замовчуванням лежить у каталозі даних асистента. Інше місце: "
                           "settings_base(base, fields={\"project_dir\": \"...\"}).")
        if v.get("project_dir"):
            # проєкти, створені раніше, могли лишитися без автора комітів, а коміт перед правками обовʼязковий
            try:
                import bas_project
                ident = bas_project._git_identity(Path(v["project_dir"]))
                if ident:
                    res["git_identity"] = ident
            except Exception:  # noqa: BLE001
                pass
        audit({"tool": "project_info", "base": base})
        return res
    except Exception as e:  # noqa: BLE001
        return _err(e)


def _settings_ctx():
    cfg, path = bc.load(bc.follow_moved(CONFIG_PATH))
    return cfg, path, bc.load_registry(cfg, path)


def _change(base: str, changes: dict, is_new: bool) -> dict:
    with bc.locked():
        res, safe, risky = _change_locked(base, changes, is_new)
    if risky:
        _open_panel("requests")
    audit({"tool": "settings_add_base" if is_new else "settings_update_base", "base": base,
           "applied": safe, "requested": risky, **({"cancelled": res["cancelled_requests"]} if res.get("cancelled_requests") else {})})
    return res


def _change_locked(base: str, changes: dict, is_new: bool) -> tuple[dict, dict, dict]:
    cfg, path, reg = _settings_ctx()
    exists = base in cfg["bases"]
    if is_new and exists:
        raise BridgeError(f"база «{base}» уже є. Змінюйте її через settings_base")
    if not is_new and not exists:
        raise BridgeError(f"бази «{base}» немає. Додайте її через settings_base(action=\"add\")")
    bc.validate(changes, base if is_new else None)
    if is_new:
        changes = {**changes, "copy": True}  # нова база стає доступною лише після підтвердження людиною
    waiting = {r["id"] for r in bc.refresh_requests(cfg, path, reg) if r["status"] == "pending" and r["base"] == base}
    safe, risky, why = bc.classify(cfg, reg, base, changes)
    if safe:
        bc.apply(cfg, reg, base, safe)
        bc.save_registry(cfg, path, reg)
        bc.save(cfg, path)
    elif is_new:  # наприклад, база вже була в реєстрі підключень
        bc.apply(cfg, reg, base, {})
        bc.save(cfg, path)
    res = {"base": base, "applied": safe}
    cancelled = [r["id"] for r in bc.refresh_requests(cfg, path, reg) if r["id"] in waiting and r["status"] == "stale"]
    if safe:  # YAML тест-ранера для бази — лише якщо база вже може його мати (копія, load, робоча папка)
        try:
            import bas_testrunner as tr
            tr.check(cfg, reg, base)
            res["testrunner_config"] = tr.write_config(cfg, path, reg, base)
        except Exception:  # noqa: BLE001
            pass
    if cancelled:
        res["cancelled_requests"] = cancelled
        res["warning"] = ("Попередні запити цієї бази скасовано, бо змінилося те, що людина мала схвалити. "
                          "Якщо права ще потрібні, запитайте їх знову" +
                          ("" if cfg["bases"][base].get("copy") or "copy" in risky else
                           " (підтвердження копії: settings_base(base, fields={\"copy\": true}))") + ".")
    if risky:
        req = bc.add_request(cfg, path, reg, base, risky, why)
        res.update({"needs_approval": req["changes"], "request": req["id"],
                    "message": "Ці зміни розширюють права, тому їх підтверджує людина в Пульті"
                               + (" (там же вводиться пароль до бази)" if is_new else "")
                               + ". Пульт відкрито, попросіть користувача перевірити шлях до бази й права та натиснути "
                                 "«Дозволити». До рішення не змінюйте цю базу: запит буде скасовано."})
    return res, safe, risky


def _open_panel(page: str = "") -> bool:
    import subprocess
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe")
    args = [str(pyw if pyw.exists() else exe), str(PANEL)] + ([f"--page={page}"] if page else [])
    env = {**os.environ, "BAS_ASSISTANT_CONFIG": str(bc.follow_moved(CONFIG_PATH))}
    subprocess.Popen(args, env=env, close_fds=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, creationflags=0x00000008 | 0x00000200)  # DETACHED | NEW_GROUP
    return True


@mcp.tool()
async def settings_get(open_panel: str = "") -> dict:
    """Налаштування BAS Асистента (open_panel — ще й відкрити вікно Пульта на сторінці bases | requests | log | agents |
    settings | health): каталог даних, бази (без паролів), дозволені сервери, агенти,
    запити на дозвіл, що чекають людину. Поля бази: name, type (file|server), path, server, ref, user,
    v8path, note, rules, access (read|data), confirm (each|none), config_access (none|read|edit|load),
    extensions, project_dir, approach (config|extension|external), prefix, marker_begin, marker_end,
    checks {bsl_ls, syntax, tests}, commit_before."""
    try:
        if open_panel:
            _open_panel(open_panel)
            return {"opened": True, "page": open_panel}
        cfg, path, reg = _settings_ctx()
        return {"config": str(path), "data_dir": str(bc.data_dir(cfg, path)), "registry": str(bc.registry_path(cfg, path)),
                "bases": [bc.base_view(cfg, reg, b) for b in cfg["bases"]],
                "registry_only": [d["id"] for d in reg["databases"] if d["id"] not in cfg["bases"]],
                "servers": cfg["servers"], "limits": cfg["limits"],
                "pending_requests": [r for r in bc.load_requests(cfg, path) if r["status"] == "pending"],
                "testrunner": _testrunner_status()}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool()
async def settings_base(base: str, action: str = "update", fields: dict | None = None) -> dict:
    """Додати базу-копію, змінити її налаштування або прибрати її. action: update | add | remove.
    add: base — коротке імʼя латиницею (demo-upp). fields: name, type ("file" → path | "server" → server + ref), user, note,
    rules, access, config_access, project_dir, approach, prefix, marker_begin, marker_end, checks, commit_before, run_epf ("off" |
    "each" | "allowed" | "free": запуск обробок у клієнті 1С), exchange_dir (каталог обміну для обробок). Якщо база вже є в реєстрі
    підключень (settings_get → registry_only), досить base і полів доступу.
    Безпечні зміни (назва, примітка, правила, робоча папка, префікс, перевірки, зменшення прав) діють одразу. Позначку «копія»,
    розширення прав і зміну шляху чи сервера підтверджує людина в Пульті: він відкриється сам. Пароль НЕ передавайте, його
    вводить людина. Робочу базу додає й налаштовує лише людина в Пульті.
    remove: доступ припиняється одразу, запис у реєстрі підключень лишається."""
    try:
        if action not in ("update", "add", "remove"):
            raise BridgeError("action: update | add | remove")
        if action != "remove":
            return _change(base, fields or {}, action == "add")
        with bc.locked():
            cfg, path, reg = _settings_ctx()
            ok = bc.remove(cfg, base)
            if ok:
                bc.save(cfg, path)
            bc.refresh_requests(cfg, path, reg)
        await _run(_disconnect, base)
        audit({"tool": "settings_remove_base", "base": base, "removed": ok})
        return {"base": base, "removed": ok}
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool()
async def settings_project_files(base: str = "", wait: int = 60, job: str = "", testrunner: bool | None = None) -> dict:
    """Створити / оновити файли проєкту бази в її робочій папці (project_dir): AGENTS.md і CLAUDE.md
    з правилами бази, скіли Майстерні для встановлених агентів (Claude, Cursor, OpenCode, Codex…),
    .mcp.json і .v8-project.json. Власний текст користувача в AGENTS.md / CLAUDE.md не змінюється.
    Працює у фоні: відповідь через wait секунд. Якщо state = running, у відповіді вже є written (що створено),
    skipped і step (що робиться зараз). Стан пізніше: settings_project_files(job="…").
    testrunner=true — натомість увімкнути тест-ранер YaXUnit (yaxunit-runner) для цієї бази; false — вимкнути, щоб він не
    стартував з кожною сесією. Діє після перезапуску сесії агента."""
    try:
        if job:
            j = _pf_jobs.get(job)
            if not j:
                return {"error": f"немає завдання '{job}' (Міст міг перезапуститися)"}
            return await _pf_wait(j, wait)
        if testrunner is not None:
            return await asyncio.to_thread(_testrunner_switch, base, testrunner)
        busy = next((j for j in _pf_jobs.values() if j["base"] == base and j["state"] == "running"), None)
        if busy:
            return await _pf_wait(busy, wait)
        import bas_project
        cfg, path, reg = _settings_ctx()
        exe = Path(sys.executable)
        py = str(exe.with_name("python.exe") if exe.name.lower() == "pythonw.exe" else exe)
        j = {"job": f"project-{base}-{_stamp()}", "base": base, "state": "running", "step": "початок",
             "written": [], "skipped": [], "started": dt.datetime.now().isoformat(timespec="seconds")}
        _pf_jobs[j["job"]] = j

        def work():
            try:
                res = bas_project.generate(cfg, path, reg, base, py, Path(__file__).resolve(), j)
                j.update({k: v for k, v in res.items() if k not in ("written", "skipped")})
                j["state"] = "done"
            except Exception as e:  # noqa: BLE001
                j.update(state="error", error=str(e))
            j.pop("step", None)

        threading.Thread(target=work, daemon=True).start()
        return await _pf_wait(j, wait)
    except Exception as e:  # noqa: BLE001
        return _err(e)


_pf_jobs: dict[str, dict] = {}


async def _pf_wait(j: dict, wait: int) -> dict:
    end = time.time() + max(0, min(int(wait), 600))
    while j["state"] == "running" and time.time() < end:
        await asyncio.sleep(1)
    res = {**j, "written": list(j["written"]), "skipped": list(j["skipped"])}
    if res["state"] == "running":
        res["hint"] = f"Ще створюється. Стан: settings_project_files(job=\"{j['job']}\")"
    return res


def _disconnect(base: str) -> bool:
    was = base in _connections
    _executors.pop(base, None)
    _connections.pop(base, None)
    _keepalive.pop(base, None)
    _conn_fp.pop(base, None)
    _last_used.pop(base, None)
    _opened.pop(base, None)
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


# ───────────────────────────── знімки бази, повернення, оновлення копії ─────────────────────────────

_jobs_result: dict[str, Any] = {}  # база → скільки регламентних завдань вимкнено або чому не вдалося


def _set_jobs_flag(base: str, on: bool) -> None:
    with bc.locked():
        cfg, path = bc.load(bc.follow_moved(CONFIG_PATH))
        prof = cfg["bases"].get(base)
        if prof is None:
            return
        if on:
            prof["jobs_off"] = True
        else:
            prof.pop("jobs_off", None)
        bc.save(cfg, path)


def disable_jobs(c) -> int | str:
    """Свіжа копія клієнтської бази вміє обмінюватися, слати пошту й звіти. Вимикаємо регламентні завдання в самій
    базі: тоді вони не запустяться, хоч би хто її відкрив. Повертає, скільки вимкнено, або текст помилки."""
    n = 0
    try:
        jobs = c.РегламентныеЗадания.ПолучитьРегламентныеЗадания()
        for i in range(int(jobs.Количество())):
            j = jobs.Получить(i)
            if j.Использование:
                j.Использование = False
                j.Записать()
                n += 1
    except Exception as e:  # noqa: BLE001
        return f"не вдалося вимкнути регламентні завдання: {entry.com_text(e)[:300]}"
    return n


def _jobs_off(base: str) -> None:
    """Те саме для відкритого зʼєднання. Прапорець jobs_off знімається лише після успіху."""
    n = _jobs_result[base] = disable_jobs(_connections[base])
    if isinstance(n, str):
        audit({"tool": "jobs_off", "base": base, "error": n})
        return
    _set_jobs_flag(base, False)
    audit({"tool": "jobs_off", "base": base, "disabled": n})


def _free_for_load(base: str, v: dict) -> None:
    """Інші сеанси агентів могли залишити відкрите зʼєднання: попросити їх відпустити базу. Не вийшло — далі скаже
    сам Конфігуратор, хто її тримає."""
    try:
        if v["type"] == "file":
            cfg, path = bc.load(bc.follow_moved(CONFIG_PATH))
            snap.wait_free(cfg, path, base, snap.db_file(v), 8)
    except snap.SnapshotError:
        pass


def _snapshot_view(s: dict) -> dict:
    keys = ("id", "created", "note", "keep", "auto", "size", "version", "commit", "file")
    return {**{k: s[k] for k in keys if s.get(k) not in ("", None, False)}, "size": snap._gb(s.get("size", 0))}


def _trusted(db: dict) -> bool:
    """Людина дозволила змінювати цю копію без запитань: і дані, і конфігурацію."""
    return db.get("access") == "data" and db.get("confirm") == "none" and db.get("config_access") == "load"


def _ask_action(base: str, action: dict, why: str) -> tuple[str, bool]:
    with bc.locked():
        cfg, path, reg = _settings_ctx()
        known = {r["id"] for r in bc.load_requests(cfg, path)}
        expires = (dt.datetime.now() + dt.timedelta(hours=1)).isoformat(timespec="seconds")
        req = bc.add_action_request(cfg, path, reg, base, action, why, expires)
        return req["id"], req["id"] not in known


async def _approve_action(base: str, action: dict, why: str, wait: int) -> dict | None:
    """None — людина дозволила (дозвіл використано); інакше відповідь для агента."""
    rid, created = await asyncio.to_thread(_ask_action, base, action, why)
    if created:
        _open_panel("requests")
    end = time.monotonic() + max(0, min(int(wait), 600))
    state, reason = await asyncio.to_thread(bc.code_request_state, rid)
    while state == "pending" and time.monotonic() < end:
        await asyncio.sleep(1)
        state, reason = await asyncio.to_thread(bc.code_request_state, rid)
    if state == "pending":
        return {"needs_approval": True, "request": rid,
                "message": "Ще нічого не зроблено: чекаємо рішення людини в Пульті → «Запити асистента». Після дозволу "
                           "повторіть цей самий виклик."}
    if state != "approved":
        raise BridgeError("людина відхилила це в Пульті. Нічого не змінено" if state == "rejected" else
                          f"запит уже не чинний{': ' + reason if reason else ''}. Повторіть виклик")
    await asyncio.to_thread(bc.consume_action_request, rid, base, action)
    return None


def _snapshot_job(base: str, kind: str, db: dict, work, after=None) -> dict:
    """Копіювання бази у фоні. Поки воно триває, Міст до бази не підключається (_exclusive)."""
    _ensure_idle(base)
    jid = f"{kind}-{base}-{_stamp()}"
    job = {"job": jid, "base": base, "kind": kind, "state": "running", "stage": "звільнення бази",
           "started": dt.datetime.now().isoformat(timespec="seconds"), "_stage_t": time.time()}
    _jobs[jid] = job
    _exclusive[base] = jid

    def progress(stage: str, done: int, total: int) -> None:
        if job["stage"] != stage:
            job["stage"], job["_stage_t"] = stage, time.time()
        if total > 1:
            job["percent"] = done * 100 // total
        else:
            job.pop("percent", None)

    def run():
        t0 = time.time()
        state, extra = "error", {}
        try:
            cfg, path = bc.load(bc.follow_moved(CONFIG_PATH))
            v = bc.base_view(cfg, bc.load_registry(cfg, path), base)
            _executor.submit(_disconnect, base).result()
            f = snap.db_file(v)
            snap.wait_free(cfg, path, base, f)
            held = [h for h in _holders(db) if not h.get("unsure")]
            if held:
                raise BridgeError(f"базу відкрито: {_held_text(held)}. Попросіть користувача закрити ці вікна й повторіть")
            extra = work(cfg, v, progress)
            state = "done"
        except Exception as e:  # noqa: BLE001
            extra = {"error": str(e)}
        finally:
            _exclusive.pop(base, None)
        if state == "done" and after:
            try:
                extra.update(after())
            except Exception as e:  # noqa: BLE001
                extra["warning"] = str(e)
        job.update(extra)
        job["seconds"] = round(time.time() - t0)
        job.pop("_stage_t", None)
        job.pop("percent", None)
        job["stage"], job["state"] = "done", state
        audit({"tool": f"base_{kind}", "base": base, "result": state, "seconds": job["seconds"],
               **{k: extra[k] for k in ("error", "snapshot", "source", "warning") if extra.get(k)}})

    threading.Thread(target=run, daemon=True).start()
    return job


@mcp.tool()
async def base_snapshot(base: str, action: str = "create", snapshot: str = "last", source: str = "", note: str = "",
                        keep: bool = False, wait: int = 110) -> dict:
    """Знімок файлової бази й повернення до нього: робіть перед update_db, масовою зміною даних чи ризикованою пробою.
    action = create — знімок усієї бази (дані й конфігурація). note — навіщо; keep=true — не прибирати автоматично
    (зазвичай лишаються два останні й один автоматичний). База на цей час має бути закрита в 1С; зʼєднання Мосту закриваються самі.
    list — які знімки є. restore — повернути базу до знімка snapshot (id або last): УСІ зміни після нього зникнуть з бази,
    а теперішній стан сам стане знімком, тож повернення можна скасувати.
    refresh — замінити вміст КОПІЇ свіжим архівом клієнта: source — повний шлях до 1Cv8.1CD або .dt. Попередній стан
    лишається знімком, регламентні завдання в новій копії вимикаються (обміни, пошта).
    restore і refresh дозволяє людина в Пульті, якщо базу не відкрито для змін без запитань. Для робочої бази можна лише
    create (теж з дозволу: поки триває копіювання, у базу ніхто не зайде) і list. Серверні бази не підтримуються: їх копіює СУБД. Стан тривалої операції: designer_status(job)."""
    try:
        if action not in ("create", "list", "restore", "refresh"):
            raise BridgeError("action: create | list | restore | refresh")
        _, db = allowed_base(base, prod=action in ("create", "list"))
        cfg, path = bc.load(bc.follow_moved(CONFIG_PATH))
        reg = bc.load_registry(cfg, path)
        v = bc.base_view(cfg, reg, base)
        if action == "list":
            return {"snapshots": [_snapshot_view(x) for x in snap.listing(cfg, v)], "dir": str(snap.root(cfg, v)) if v.get("path") else "",
                    **({"note": snap.SERVER_TEXT} if v["type"] == "server" else {})}
        f = snap.db_file(v)
        xml_note = ("XML у src\\cf міг розійтися з базою: звірте через designer_dump" if v.get("project_dir")
                    and (Path(v["project_dir"]) / "src" / "cf").is_dir() else "")
        if action == "create":
            if v["prod"]:  # на час копіювання в базу ніхто не зайде, тож момент вибирає людина
                size = f.stat().st_size
                act = {"action": "create", "title": f"Зробити знімок РОБОЧОЇ бази «{v['name']}»",
                       "details": [f"Розмір: {snap._gb(size)}. Поки триває копіювання, увійти в базу не можна.",
                                   "Якщо з базою зараз працюють, знімок не почнеться.",
                                   f"Куди: {snap.root(cfg, v)}"]}
                ans = await _approve_action(base, act, "зробити знімок робочої бази", wait)
                if ans:
                    return ans

            def work(cfg, v, progress):
                m = snap.create(cfg, v, note, keep, False, progress)
                return {"snapshot": m["id"], "file": m["file"], "size": snap._gb(m["size"]),
                        **({"removed_old": m["pruned"]} if m["pruned"] else {}),
                        **({"restore": f"base_snapshot(\"{base}\", action=\"restore\", snapshot=\"{m['id']}\")"} if v["copy"] else {})}
            return await _designer_wait(_snapshot_job(base, "snapshot", db, work), wait)
        if action == "restore":
            s = snap.find(cfg, v, snapshot)
            act = {"action": "restore", "title": f"Повернути копію «{v['name']}» до знімка від {s['created'].replace('T', ' ')}",
                   "details": [x for x in (s.get("note") and f"Знімок: {s['note']}", f"Розмір: {snap._gb(s['size'])}",
                               "Усі зміни в базі після цього часу зникнуть.",
                               "Теперішній стан збережеться окремим знімком, до нього можна повернутися.") if x],
                   "snapshot": s["id"]}
            if not _trusted(db):
                ans = await _approve_action(base, act, "повернути копію до знімка", wait)
                if ans:
                    return ans

            def work(cfg, v, progress):  # noqa: F811
                x = snap.restore(cfg, v, s["id"], progress)
                return {"snapshot": s["id"], "restored_to": s["created"], "previous_state": x["previous"]["id"],
                        **({"commit": s["commit"]} if s.get("commit") else {}), **({"hint": xml_note} if xml_note else {})}
            return await _designer_wait(_snapshot_job(base, "restore", db, work), wait)
        src = snap.check_source(v, source)
        st = src.stat()
        act = {"action": "refresh", "title": f"Оновити копію «{v['name']}» зі свіжого архіву",
               "details": [f"Файл: {src}", f"Розмір: {snap._gb(st.st_size)}, змінено {dt.datetime.fromtimestamp(st.st_mtime):%d.%m.%Y %H:%M}",
                           "Увесь теперішній вміст копії буде замінено. Він збережеться знімком, до нього можна повернутися.",
                           "Регламентні завдання (обміни, пошта) в оновленій копії буде вимкнено."],
               "source": str(src), "size": st.st_size, "mtime": st.st_mtime_ns}
        if not _trusted(db):
            ans = await _approve_action(base, act, "замінити вміст копії свіжим архівом", wait)
            if ans:
                return ans
        exe = str(Path(db.get("v8path") or bc.default_v8path(reg)) / "1cv8.exe")

        def work(cfg, v, progress):  # noqa: F811
            _set_jobs_flag(base, True)  # до заміни: якщо Міст зупиниться, завдання вимкне наступне підключення
            try:
                x = snap.refresh(cfg, v, str(src), exe, progress)
            except Exception:
                if not db.get("jobs_off"):
                    _set_jobs_flag(base, False)
                raise
            return {"source": x["source"], "source_time": x["source_time"], "previous_state": x["previous"]["id"],
                    **({"hint": xml_note} if xml_note else {})}

        def after():
            _jobs_result.pop(base, None)
            try:
                fresh = allowed_base(base)[1]
                _executor.submit(_ctx, base, fresh).result()
                res = _jobs_result.get(base)
            except Exception as e:  # noqa: BLE001
                res = f"після оновлення не вдалося підключитися: {entry.com_text(e)[:300]}"
            if isinstance(res, int):
                return {"scheduled_jobs_disabled": res}
            return {"warning": f"{res}. Регламентні завдання ще НЕ вимкнено: не відкривайте копію в 1С. Мабуть, у свіжому "
                               "архіві інший користувач або пароль: нехай користувач введе їх у Пульті й натисне «Перевірити», а "
                               "тоді викличте base_info — Міст вимкне завдання під час підключення."}
        return await _designer_wait(_snapshot_job(base, "refresh", db, work, after), wait)
    except Exception as e:  # noqa: BLE001
        audit({"tool": "base_snapshot", "base": base, "action": action, "error": str(e)})
        return _err(e)


# ───────────────────────────── Конфігуратор (пакетний режим) ─────────────────────────────
# Пароль до бази лишається всередині Мосту: агент отримує лише результат і журнал платформи.

_jobs: dict[str, dict] = {}
CHECK_MODES = ("-ThinClient", "-WebClient", "-Server", "-ExternalConnection", "-ThickClientOrdinaryApplication",
               "-ThickClientManagedApplication", "-ThickClientServerManagedApplication", "-ExtendedModulesCheck",
               "-IncorrectReferences", "-UnreferenceProcedures", "-HandlersExistence", "-EmptyHandlers",
               "-ConfigLogIntegrity", "-CheckUseModality", "-UnsupportedFunctional", "-DistributiveModules")
EXT_RE = re.compile(r"^[\w.-]{1,80}$")


def _ext_name(extension: str) -> str:
    if extension and not EXT_RE.match(extension):
        raise BridgeError("імʼя розширення може містити лише літери, цифри, «_», «.» і «-»")
    return extension


def _forms_kind(base: str, db: dict, v: dict) -> str:
    """«звичайні» | «керовані» — з налаштувань бази, а якщо невідомо — з самої бази (і запамʼятовуємо)."""
    kind = (v.get("info") or {}).get("forms") or ""
    if kind:
        return kind
    try:
        c = _ctx(base, db)
        md = c.Метаданные
        mode = c.String(md.ОсновнойРежимЗапуска).lower()
        kind = "звичайні" if ("обычн" in mode or "ordinary" in mode or "звичайн" in mode) else "керовані"
        _remember_info(base, {"config": md.Имя, "synonym": md.Синоним, "version": md.Версия,
                              "compatibility": c.String(md.РежимСовместимости)}, kind)
    except Exception:  # noqa: BLE001
        kind = ""
    return kind


def _default_modes(kind: str) -> list[str]:
    if kind == "звичайні":
        return ["-ThickClientOrdinaryApplication", "-Server", "-ExternalConnection"]
    if kind == "керовані":
        return ["-ThinClient", "-Server", "-ExternalConnection"]
    return ["-Server", "-ExternalConnection"]


def _designer_ctx(base: str, need: str) -> tuple[dict, dict, Path]:
    """Перевіряє, що база — копія і що рівень «Конфігурація» дозволяє дію; повертає (опис, підключення, каталог логів)."""
    _, db = allowed_base(base, "read")
    cfg, path = bc.load(bc.follow_moved(CONFIG_PATH))
    reg = bc.load_registry(cfg, path)
    v = bc.base_view(cfg, reg, base)
    lvl = v["config_access"] if v["config_access"] in bc.CONFIG_ACCESS else "none"
    if bc.CONFIG_ACCESS.index(lvl) < bc.CONFIG_ACCESS.index(need):
        raise BridgeError(f"для бази '{base}' заданий рівень роботи з конфігурацією '{lvl}' ({CONFIG_ACCESS_TEXT.get(lvl, '')}); "
                          f"потрібен '{need}'. Підвищити може людина: settings_base(base, fields="
                          f"{{\"config_access\": \"{need}\"}}) створить запит на підтвердження в Пульті.")
    v8 = Path(db.get("v8path") or bc.default_v8path(reg)) / "1cv8.exe"
    if not v8.exists():
        raise BridgeError(f"не знайдено платформу 1С: {v8}. Вкажіть каталог bin у Пульті (база → Підключення → Платформа).")
    logs = bc.data_dir(cfg, path) / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    return v, {**db, "exe": str(v8)}, logs


def _designer_cmd(db: dict, ops: list[str], log: Path) -> list[str]:
    conn = ["/S", f'{db["server"]}\\{db["ref"]}'] if db.get("type") == "server" else ["/F", db["path"]]
    auth = (["/N", db["user"]] if db.get("user") else []) + (["/P", db["password"]] if db.get("password") else [])
    return [db["exe"], "DESIGNER", *conn, *auth, *ops, "/Out", str(log), "/DisableStartupDialogs", "/DisableStartupMessages"]


def _read_log(log: Path) -> str:
    if not log.exists():
        return ""
    raw = log.read_bytes()
    for enc in ("utf-8-sig", "cp1251"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


# ── журнал синтакс-контролю: лише помилки, і лише нові відносно базового рівня ──
CHECK_OK = re.compile(r"ошибок не обнаружено|помилок не виявлено|no errors|не обнаружено ошибок", re.I)
CHECK_POS = re.compile(r"\((\d+),(\d+)\)")
BASELINE_MODES = ("compare", "save", "ignore")


def _check_entries(text: str) -> list[str]:
    """Повідомлення синтакс-контролю: рядок без відступу починає нове, рядки з відступом — його продовження."""
    out: list[str] = []
    for ln in text.splitlines():
        if not ln.strip():
            continue
        if ln[:1] in " \t" and out:
            out[-1] += " " + ln.strip()
        elif not CHECK_OK.search(ln):
            out.append(ln.strip())
    return out


def _check_key(entry: str) -> str:
    return CHECK_POS.sub("", entry)  # без номерів рядків: після правок вони зсуваються


def _baseline_file(logs: Path, base: str, ops: list[str]) -> Path:
    import hashlib
    tag = hashlib.sha1(" ".join(ops).encode("utf-8")).hexdigest()[:10]
    return logs / f"check-baseline-{base}-{tag}.json"


def _summarize_check(job: dict, text: str, ok: bool, baseline: str, bfile: Path, limit: int = 40,
                     code: int | None = None) -> None:
    """Замість хвоста журналу — список помилок; з базовим рівнем — лише нові. Без базового рівня (і під час
    його збереження) самі повідомлення не повертаємо: це стан до правок, а коштує він тисячі токенів щоразу."""
    entries = _check_entries(text)
    job["errors_total"] = len(entries)
    job["log_lines"] = sum(1 for ln in text.splitlines() if ln.strip())
    new = entries
    if baseline == "save":
        bfile.write_text(json.dumps(entries, ensure_ascii=False, indent=1), encoding="utf-8")
        job["baseline"] = f"збережено ({len(entries)} повідомлень): наступні перевірки показуватимуть лише нові"
        new = []
    elif baseline == "compare" and not bfile.exists() and entries:
        job["baseline"] = (f"базового рівня ще немає, тому {len(entries)} повідомлень не показано (усі — у log_file). "
                           "Якщо це стан до ваших правок, повторіть designer_check з baseline=\"save\"; "
                           "показати всі зараз — baseline=\"ignore\"")
        new = []
    elif baseline == "compare" and bfile.exists():
        from collections import Counter
        known = Counter(_check_key(e) for e in json.loads(bfile.read_text(encoding="utf-8")))
        new = []
        for e in entries:
            k = _check_key(e)
            if known[k] > 0:
                known[k] -= 1
            else:
                new.append(e)
        job["_compared"] = True
        job["baseline"] = f"порівняно з базовим рівнем: нових {len(new)}, відомих раніше {len(entries) - len(new)}"
    limit = max(0, int(limit))
    job["errors"] = [e[:500] for e in new[:limit]]
    if len(new) > limit:
        job["errors_more"] = len(new) - limit
    if entries or ok:
        job.pop("log", None)  # повний журнал лишається у log_file
    if not entries and ok:
        job["result"] = "помилок не виявлено"
    elif not entries and code not in (None, 0):
        job["result"] = (f"процес 1С завершився з кодом {code} без повідомлень перевірки: його зупинили ззовні "
                         "або платформа впала. Повторіть перевірку")


LOCK_RX = re.compile(r"монопольн|заблокирован|заблоковано|блокировк|блокуванн|already locked|exclusive mode|"
                     r"lock(ed)? (the )?(infobase|database)", re.I)


def _launcher_names(db: dict) -> list[str]:
    """Назви цієї бази у списку баз 1С: вікно, запущене зі списку, має в командному рядку /IBName"назва", а не шлях."""
    f = Path(os.environ.get("APPDATA", "")) / "1C" / "1CEStart" / "ibases.v8i"
    try:
        text = f.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []
    path, server, ref = (_norm_path(db.get(k) or "") for k in ("path", "server", "ref"))
    names, name = [], ""
    for ln in text.splitlines():
        if ln.startswith("[") and ln.rstrip().endswith("]"):
            name = ln.strip()[1:-1]
        elif ln.lower().startswith("connect="):
            conn = {k.lower(): _norm_path(x) for k, x in re.findall(r'(\w+)="([^"]*)"', ln)}
            if (path and conn.get("file") == path) or (ref and conn.get("ref") == ref and conn.get("srvr") == server):
                names.append(name)
    return names


def _holders(db: dict) -> list[dict]:
    """Процеси 1С на цьому компʼютері, відкриті з цією базою (за командним рядком): хто її тримає."""
    try:
        import win32com.client  # type: ignore
        wmi = win32com.client.GetObject("winmgmts:")
        procs = wmi.ExecQuery("SELECT ProcessId, Name, CommandLine, CreationDate FROM Win32_Process "
                              "WHERE Name LIKE '1cv8%'")
    except Exception:  # noqa: BLE001
        return []
    keys = [_norm_path(x) for x in (db.get("path"), db.get("ref")) if x]
    names = {n.lower() for n in _launcher_names(db)}
    out = []
    for p in procs:
        cmd = str(p.CommandLine or "")
        low = _norm_path(cmd)
        ib = re.search(r'/IBName\s*"?([^"]*)"?', cmd, re.I)
        by_name = bool(ib and ib.group(1).strip().lower() in names)
        unsure = not cmd  # чужий сеанс Windows або запуск від адміністратора: командного рядка не видно
        if keys and not by_name and not unsure and not any(k and k in low for k in keys):
            continue
        out.append({"pid": int(p.ProcessId), "program": str(p.Name),
                    "mode": "Конфігуратор" if re.search(r"\bDESIGNER\b|\bCONFIG\b", cmd, re.I) else "клієнт 1С",
                    "started": str(p.CreationDate or "")[:14], **({"unsure": True} if unsure else {}),
                    "by_bridge": any(j.get("_pid") == int(p.ProcessId) for j in _jobs.values())})
    return out[:20]


def _lock_hint(job: dict, db: dict, text: str) -> None:
    if not LOCK_RX.search(text or ""):
        return
    held = _holders(db)
    job["holders"] = held
    job["hint"] = (f"База зайнята: {_held_text(held)}. Попросіть користувача закрити ці вікна 1С (зберігши роботу) і "
                   "повторіть виклик; з wait_unlock=<хвилин> Міст сам чекатиме, доки базу звільнять. Міст чужі процеси "
                   "не закриває.")


def _held_text(held: list[dict]) -> str:
    return ", ".join(f"{h['mode']} (PID {h['pid']})" + (" — не певно, що саме ця база" if h.get("unsure") else "")
                     for h in held) or ("процесів 1С з цією базою на цьому компʼютері не знайдено: її тримає інший "
                                        "компʼютер, сеанс на сервері або фонове завдання")


def _ensure_idle(base: str) -> None:
    """Конфігуратор і запуск обробки в одній базі — по одному: інакше блокування або зіпсований результат."""
    busy = next((j for j in _jobs.values() if j["base"] == base and j["state"] == "running"
                 and not j["kind"].startswith("epf_")), None)  # збирання обробок базу не відкриває
    if busy:
        raise BridgeError(f"у базі '{base}' ще виконується {busy['kind']} ({busy['job']}). "
                          f"Дочекайтеся кінця: designer_status / designer_status(\"{busy['job']}\")")


def _stamp() -> str:
    return f"{dt.datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:12]}"  # унікально й для запусків в одну секунду


ACCESS_VIOLATION = (3221225477, -1073741819)  # 0xC0000005: платформа впала на старті
CHECK_TIMEOUT_DEFAULT = 1800  # перевірка, для якої ще немає типового часу
CHECK_TIMEOUT_MIN = 600
STAGE_TEXT = {"load": "завантаження XML", "update_db": "оновлення БД", "load_update_db": "завантаження й оновлення БД",
              "check": "синтакс-контроль", "dump": "вивантаження", "extensions": "список розширень",
              "dump_epf": "розбирання обробки", "package": "пакет для клієнта", "verify": "звірка завантаженого з файлами", "done": "завершено"}
LOAD_NEW = re.compile(r"^\s*(Нов\w*\s+об\S*|New object)", re.I)
LOAD_CHANGED = re.compile(r"^\s*(Об\S*\s+(змінено|изменен\w*)|Object (was )?(changed|modified))", re.I)
LOAD_REG = re.compile(r"^\s*(Реєстрац\w*\s+змінено|Регистрац\w*\s+изменен\w*|Registration (was )?changed)", re.I)
_durations_lock = threading.Lock()


def _durations(logs: Path) -> dict:
    try:
        return json.loads((logs / "durations.json").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _typical(logs: Path, key: str) -> dict:
    """Типова тривалість і довжина журналу успішних запусків цієї самої операції (медіана останніх п'яти)."""
    runs = _durations(logs).get(key) or []
    if not runs:
        return {}
    med = lambda xs: sorted(xs)[len(xs) // 2]  # noqa: E731
    return {"seconds": med([r["seconds"] for r in runs]), "lines": med([r.get("lines", 0) for r in runs])}


def _remember_run(logs: Path, key: str, seconds: float, lines: int) -> None:
    with _durations_lock:
        d = _durations(logs)
        d[key] = (d.get(key) or [])[-4:] + [{"seconds": round(seconds), "lines": lines}]
        try:
            (logs / "durations.json").write_text(json.dumps(d, ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass


def _check_timeout(logs: Path, key: str, override: int) -> tuple[int, str]:
    if override:
        return max(60, min(int(override), 4 * 3600)), f"check_timeout={int(override)}"
    t = _typical(logs, key).get("seconds")
    if t:
        return max(CHECK_TIMEOUT_MIN, round(3 * t)), f"3× від типового {round(t)} с, мінімум {CHECK_TIMEOUT_MIN} с"
    return CHECK_TIMEOUT_DEFAULT, "типового часу для цієї перевірки ще немає"


MD_FOLDERS = {
    "Catalogs": "Catalog", "Documents": "Document", "Reports": "Report", "DataProcessors": "DataProcessor",
    "CommonModules": "CommonModule", "CommonForms": "CommonForm", "CommonTemplates": "CommonTemplate",
    "CommonCommands": "CommonCommand", "CommonPictures": "CommonPicture", "Enums": "Enum", "Constants": "Constant",
    "InformationRegisters": "InformationRegister", "AccumulationRegisters": "AccumulationRegister",
    "AccountingRegisters": "AccountingRegister", "CalculationRegisters": "CalculationRegister",
    "ChartsOfAccounts": "ChartOfAccounts", "ChartsOfCharacteristicTypes": "ChartOfCharacteristicTypes",
    "ChartsOfCalculationTypes": "ChartOfCalculationTypes", "ExchangePlans": "ExchangePlan",
    "BusinessProcesses": "BusinessProcess", "Tasks": "Task", "DocumentJournals": "DocumentJournal",
    "Roles": "Role", "Subsystems": "Subsystem", "EventSubscriptions": "EventSubscription",
    "ScheduledJobs": "ScheduledJob", "HTTPServices": "HTTPService", "WebServices": "WebService",
    "XDTOPackages": "XDTOPackage", "SettingsStorages": "SettingsStorage", "FilterCriteria": "FilterCriterion",
    "DefinedTypes": "DefinedType", "FunctionalOptions": "FunctionalOption", "SessionParameters": "SessionParameter",
    "CommonAttributes": "CommonAttribute", "StyleItems": "StyleItem", "Languages": "Language",
}
MD_CHILD = {"Forms": "Form", "Templates": "Template", "Commands": "Command"}


def _file_object(rel: str) -> str:
    """Шлях у вивантаженні → імʼя обʼєкта для -listFile: Reports/Х/Forms/Ф/Ext/Form.xml → Report.Х.Form.Ф."""
    parts = rel.replace("\\", "/").split("/")
    if "Ext" in parts:
        parts = parts[:parts.index("Ext")]
    parts[-1] = re.sub(r"\.(xml|bin|bsl)$", "", parts[-1], flags=re.I)
    if parts == ["Configuration"]:
        return "Configuration"
    if len(parts) < 2 or parts[0] not in MD_FOLDERS or len(parts) % 2:
        return ""
    name = [MD_FOLDERS[parts[0]], parts[1]]
    for folder, item in zip(parts[2::2], parts[3::2]):
        if folder not in MD_CHILD:
            return ""
        name += [MD_CHILD[folder], item]
    return ".".join(name)


def _verify_files(lst: list[str]) -> list[str]:
    """Які файли звіряти після завантаження: самі файли списку, а для форми — ще й її модуль."""
    out = []
    for f in lst:
        out.append(f)
        if re.search(r"/Ext/Form\.(xml|bin)$", f, re.I):
            out.append(f[:-len("Form.xml")] + "Form/Module.bsl")
    return list(dict.fromkeys(out))


def _norm(text: str, xml: bool) -> str:
    text = text.lstrip("﻿").replace("\r\n", "\n")
    return re.sub(r">\s+<", "><", re.sub(r"[ \t]+\n", "\n", text)).strip() if xml else \
        "\n".join(ln.rstrip() for ln in text.split("\n")).strip()


def _compare_dump(src: Path, dumped: Path, files: list[str]) -> dict:
    """Файли, які мали завантажитись, проти того, що вивантажилось із бази після завантаження.
    XML порівнюється за змістом: інший порядок властивостей чи префікси — format_only, а не розбіжність."""
    import bas_xmldiff as xd
    same, fmt, differs, missing = 0, 0, [], []
    for f in files:
        a, b = src / f, dumped / f
        if not a.exists():
            continue
        if not b.exists():
            missing.append(f)
            continue
        ra, rb = a.read_bytes(), b.read_bytes()
        low, line = f.lower(), ""
        if low.endswith((".xml", ".bsl", ".txt", ".html")):
            xa, xb = (_norm(r.decode("utf-8-sig", errors="replace"), low.endswith(".xml")) for r in (ra, rb))
            ok = xa == xb
            if not ok and low.endswith(".xml"):
                try:
                    line = "; ".join(xd.differences(xd.parse(ra), xd.parse(rb)))
                    if not line:
                        same, fmt = same + 1, fmt + 1
                        continue
                except Exception as e:  # noqa: BLE001 — не XML: лишається текстове порівняння
                    line = f"XML не прочитано: {str(e)[:100]}"
            elif not ok:
                la, lb = xa.split("\n"), xb.split("\n")
                i = next((i for i, (p, q) in enumerate(zip(la, lb)) if p != q), min(len(la), len(lb)))
                line = f"рядок {i + 1}: у файлі «{(la[i] if i < len(la) else '')[:120]}», " \
                       f"у базі «{(lb[i] if i < len(lb) else '')[:120]}»"
        else:
            ok = ra == rb
        if ok:
            same += 1
        else:
            differs.append(f + (f" ({line})" if line else ""))
    return {"checked": same + len(differs) + len(missing), "same": same, **({"format_only": fmt} if fmt else {}),
            "differs": differs[:30], "missing_in_base": missing[:30]}


CHILD_TAGS = {**{k: v for k, v in MD_CHILD.items() if k != "Commands"},
              "CommonTemplates": "CommonTemplate", "CommonForms": "CommonForm"}


def _descriptors(out: Path) -> dict[str, bytes | None]:
    """Описи форм і макетів у вивантаженні: {відносний шлях: вміст, якщо поруч немає каталогу з наповненням}."""
    res: dict[str, bytes | None] = {}
    for folder in CHILD_TAGS:
        for p in out.glob(f"{folder}/*.xml" if folder.startswith("Common") else f"*/*/{folder}/*.xml"):
            res[p.relative_to(out).as_posix()] = None if p.with_suffix("").is_dir() else p.read_bytes()
    return res


def _lost_descriptors(out: Path, before: dict[str, bytes | None]) -> list[str]:
    """Описи, яких після вивантаження не стало, хоча батьківський обʼєкт на них посилається. Платформа стирає опис
    макета, з якого в базі прибрали вміст (сам макет у базі лишається)."""
    lost = []
    for rel in before:
        p = out / rel
        if p.exists():
            continue
        folder = p.parent
        parent = out / "Configuration.xml" if folder.parent == out else folder.parent.with_suffix(".xml")
        tag = CHILD_TAGS[folder.name]
        try:
            if f"<{tag}>{p.stem}</{tag}>" in parent.read_text(encoding="utf-8-sig", errors="replace"):
                lost.append(rel)
        except OSError:
            pass
    return sorted(lost)


def _load_summary(text: str) -> tuple[dict, list[str], str]:
    """Сотні рядків «Об'єкт змінено» / «Реєстрацію змінено» → лічильники; нові обʼєкти — списком; решта — як є."""
    new, changed, reg, rest = [], 0, 0, []
    for ln in text.splitlines():
        if LOAD_NEW.match(ln):
            new.append(ln.split(":", 1)[-1].strip() if ":" in ln else ln.strip())
        elif LOAD_CHANGED.match(ln):
            changed += 1
        elif LOAD_REG.match(ln):
            reg += 1
        elif ln.strip():
            rest.append(ln)
    return {"нових": len(new), "змінених": changed, "реєстрацію змінено": reg}, new, "\n".join(rest)


def _designer_start(base: str, kind: str, db: dict, ops: list[str], logs: Path, extra: dict,
                    check: dict | None = None, steps: list[tuple[str, list[str]]] | None = None) -> dict:
    """Операція Конфігуратора у фоні, по етапах (steps: [(етап, ops)], за замовчуванням один етап kind).
    check: для kind="check" (або після успішного завантаження) — {"ops": [...], "baseline": "compare|save|ignore",
    "limit": N, "timeout": секунд або 0}: журнал перевірки зводиться до списку помилок, а зависла перевірка
    завершується за таймаутом (Міст зупиняє лише свій процес)."""
    import subprocess
    _ensure_idle(base)
    jid = f"{kind}-{base}-{_stamp()}"
    log = logs / f"{jid}.log"
    job = {"job": jid, "base": base, "kind": kind, "state": "running",
           "started": dt.datetime.now().isoformat(timespec="seconds"), "log_file": str(log), **extra}
    _jobs[jid] = job
    secret = db.get("password") or ""
    steps = steps or [(kind, ops)]

    def stage(name: str, step_log: Path | None = None) -> None:
        job["stage"] = name
        job["stage_started"] = dt.datetime.now().isoformat(timespec="seconds")
        job["_stage_t"] = time.time()
        job["_live_log"] = str(step_log) if step_log else ""

    def launch(step_ops: list[str], step_log: Path, timeout: int) -> tuple[bool, str, int | None, bool]:
        res = launch_once(step_ops, step_log, timeout)
        until = time.time() + 60 * float(job.get("_wait_unlock") or 0)
        while not res[0] and time.time() < until and LOCK_RX.search(res[1] or ""):
            job["waiting_unlock"] = "база зайнята, Міст чекає й повторює спроби: " + _held_text(_holders(db))
            time.sleep(20)
            res = launch_once(step_ops, step_log, timeout)
        job.pop("waiting_unlock", None)
        return res

    def launch_once(step_ops: list[str], step_log: Path, timeout: int) -> tuple[bool, str, int | None, bool]:
        for attempt in (1, 2):
            t0, code, timed_out, err = time.time(), None, False, ""
            try:
                proc = subprocess.Popen(_designer_cmd(db, step_ops, step_log), stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                        creationflags=0x08000000)  # CREATE_NO_WINDOW
                job["_pid"] = proc.pid
                try:
                    code = proc.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    timed_out = True
                    _kill_tree(proc.pid)
                    try:
                        code = proc.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        code = None
            except Exception as e:  # noqa: BLE001
                err = str(e)
            finally:
                job.pop("_pid", None)
            text = err or _read_log(step_log)
            # операції Конфігуратора можна повторити (завантаження, оновлення БД, перевірка дають той самий результат),
            # тому повторюємо на будь-якому етапі, навіть якщо платформа встигла щось написати в журнал
            if attempt == 1 and code in ACCESS_VIOLATION and time.time() - t0 < 120:
                job.setdefault("retried", []).append(
                    f"{job.get('stage')}: платформа впала (код 0xC0000005) через {round(time.time() - t0)} с, "
                    "запуск повторено")
                time.sleep(5)
                continue
            break
        job["exit_code"] = code
        if code in ACCESS_VIOLATION and not text.strip():
            job["hint"] = ("Платформа 1С впала на старті (0xC0000005) двічі поспіль. Так буває одразу після іншої "
                           "операції Конфігуратора або зупинки процесу 1С: зачекайте хвилину й повторіть виклик.")
        text = text.replace(secret, "***") if secret else text
        return code == 0 and not timed_out, text, code, timed_out

    def run_check(holder: dict, clog: Path) -> str:
        key = f"{base}|{' '.join(check['ops'])}"
        timeout, why = _check_timeout(logs, key, check.get("timeout") or 0)
        holder["timeout"] = timeout
        typical = _typical(logs, key)
        if typical:
            holder["typical"] = {"seconds": typical["seconds"], "log_lines": typical["lines"]}
        stage("check", clog)
        t0 = time.time()
        ok, text, code, timed_out = launch(check["ops"], clog, timeout)
        holder["log"] = text[-1500:]
        _summarize_check(holder, text, ok, check["baseline"], _baseline_file(logs, base, check["ops"]),
                         check.get("limit", 40), code)
        if timed_out:
            modes = " ".join(check["ops"][1:])
            holder["result"] = (f"перевірка не завершилася за {timeout} с ({why}), режими {modes}. Міст зупинив свій "
                                f"процес 1С. Журнал зупинився на {holder.get('log_lines', 0)} рядках"
                                + (f" (зазвичай {typical['lines']})" if typical.get("lines") else "")
                                + ". Повторіть перевірку; якщо зависне знову, перевірте режими окремо (modes=[...]) "
                                "або задайте більший check_timeout")
            return "check_timeout"
        # 101 (1) — «знайдено помилки». Якщо базовий рівень є і нових немає, для правок це успіх
        known_only = (not ok and code in (1, 101) and holder.get("errors_total") and not holder.get("errors")
                      and (check["baseline"] == "save" or holder.get("_compared")))
        if known_only:
            holder["result"] = f"нових помилок немає (відомих раніше: {holder['errors_total']})"
        if ok or known_only:
            _remember_run(logs, key, time.time() - t0, holder.get("log_lines", 0))
            return "done"
        return "error"

    def verify(v: dict) -> None:
        """Після часткового завантаження: вивантажити ці ж обʼєкти й звірити з файлами (журнал платформи цього
        не показує: «0 змінених» буває і коли все завантажено, і коли файл пропущено)."""
        objects = [o for o in dict.fromkeys(_file_object(f) for f in v["files"]) if o]
        if not objects:
            job["verify"] = {"note": "для цих файлів звірка не підтримується"}
            return
        vdir = logs / f"{jid}-verify"
        shutil.rmtree(vdir, ignore_errors=True)
        vlist = logs / f"{jid}-verify-list.txt"
        vlist.write_text("\n".join(objects), encoding="utf-8-sig")
        vlog = logs / f"{jid}-verify.log"
        stage("verify", vlog)
        ok, text, _c, _t = launch(["/DumpConfigToFiles", str(vdir), "-Format", "Hierarchical", "-listFile", str(vlist)]
                                  + (["-Extension", v["ext"]] if v.get("ext") else []), vlog, 1800)
        if not ok:
            job["verify"] = {"error": "не вдалося вивантажити обʼєкти для звірки", "log": text[-500:]}
            return
        res = _compare_dump(Path(v["src"]), vdir, _verify_files(v["files"]))
        shutil.rmtree(vdir, ignore_errors=True)
        job["verify"] = res
        if res["differs"] or res["missing_in_base"]:
            job["hint"] = ("Після завантаження в базі не те, що у файлах (verify.differs / missing_in_base). Для "
                           "модуля форми перевірте, що в список потрапив Form.xml саме цієї форми; для нового обʼєкта "
                           "— що він є в Configuration.xml. Формат XML тут уже не враховано: у дужках шлях до "
                           "справжньої відмінності. Якщо вона неочікувана, повторіть designer_load з тим самим списком.")

    def restore_lost(before: dict[str, bytes | None], out: Path, ext: str) -> None:
        lost = _lost_descriptors(out, before)
        if not lost:
            return
        lst = logs / f"{jid}-lost-list.txt"
        lst.write_text("\n".join(o for o in map(_file_object, lost) if o), encoding="utf-8-sig")
        slog = logs / f"{jid}-lost.log"
        stage("dump", slog)
        # в окремий каталог: часткове вивантаження не має зачепити ConfigDumpInfo.xml щойно оновленого
        tmp = logs / f"{jid}-lost"
        launch(["/DumpConfigToFiles", str(tmp), "-Format", "Hierarchical", "-listFile", str(lst)]
               + (["-Extension", ext] if ext else []), slog, 1800)
        done, failed = [], []
        for rel in lost:
            data = (tmp / rel).read_bytes() if (tmp / rel).exists() else before[rel]
            if data is None:
                failed.append(rel)
                continue
            (out / rel).parent.mkdir(parents=True, exist_ok=True)
            (out / rel).write_bytes(data)
            if (tmp / rel).with_suffix("").is_dir():
                shutil.copytree((tmp / rel).with_suffix(""), (out / rel).with_suffix(""), dirs_exist_ok=True)
            done.append(rel)
        shutil.rmtree(tmp, ignore_errors=True)
        if done:
            job["restored"] = done[:50]
            job["restored_note"] = ("Платформа під час вивантаження стерла ці описи, хоча обʼєкти в базі є (так буває з "
                                    "макетом без вмісту). Міст довивантажив їх.")
        if failed:
            job["lost_files"] = failed[:50]
            job["hint"] = "Частину файлів платформа стерла, хоча обʼєкти в базі є: поверніть lost_files з git."

    def run():
        t0 = time.time()
        # state змінюємо лише наприкінці: доки триває перевірка після завантаження, операція ще «running»
        if kind == "check":
            state = run_check(job, log)
        else:
            texts, ok = [], True
            for i, (name, sops) in enumerate(steps):
                slog = log if i == 0 else logs / f"{jid}-{name}.log"
                stage(name, slog)
                ok, text, _code, _ = launch(sops, slog, 4 * 3600)
                texts.append(text)
                if not ok:
                    break
            full = "\n".join(t for t in texts if t.strip())
            if kind == "load":
                summary, new_objects, full = _load_summary(full)
                summary["файлів у списку"] = len(job.get("files") or []) or "увесь каталог"
                job["load_summary"] = summary
                other = [ln.strip() for ln in full.splitlines() if ln.strip()]
                if other:
                    job["log_other"] = [ln[:300] for ln in other[-10:]]
                if new_objects:
                    job["new_objects"] = new_objects[:30] + ([f"… ще {len(new_objects) - 30}"] if len(new_objects) > 30 else [])
                if ok and job.get("_verify"):
                    verify(job["_verify"])
                elif ok and not (summary["нових"] or summary["змінених"] or summary["реєстрацію змінено"]):
                    job["load_note"] = ("платформа не вивела рядків про нові чи змінені обʼєкти (так буває, коли "
                                        "змінено лише модулі чи макети). Завантаження виконано з кодом 0, але звірки "
                                        "не було: для повного каталогу вона не робиться")
                job.pop("_verify", None)
            if ok and job.get("_after"):
                try:
                    job.update(job["_after"]())
                except Exception as e:  # noqa: BLE001
                    ok, full = False, f"{full}\n{e}"
            if ok and job.get("_descriptors"):
                restore_lost(job["_descriptors"], Path(job["dir"]), job.get("extension") or "")
            job.pop("_descriptors", None)
            job["log"] = full[-(1500 if ok else 4000):]
            state = "done" if ok else "error"
            if not ok:
                _lock_hint(job, db, "\n".join(texts))
            if ok and check:
                job["check"] = c = {"modes": check["ops"][1:], "log_file": str(logs / f"{jid}-check.log"),
                                    "state": "running"}
                cstate = run_check(c, logs / f"{jid}-check.log")
                c["state"] = cstate
                if cstate != "done":
                    state = "check_timeout" if cstate == "check_timeout" else "check_failed"
        job["stage"] = "done"
        job.pop("_stage_t", None)
        job.pop("_live_log", None)
        job["seconds"] = round(time.time() - t0)
        job["state"] = state
        audit({"tool": f"designer_{kind}", "base": base, "result": job["state"], "seconds": job["seconds"]})

    threading.Thread(target=run, daemon=True).start()
    return job


def _log_tail(path: str, n: int = 3) -> tuple[list[str], int]:
    """Останні рядки журналу, що ще пишеться (без рядків «Об'єкт змінено» — їх сотні)."""
    try:
        text = _read_log(Path(path))
    except Exception:  # noqa: BLE001
        return [], 0
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    useful = [ln for ln in lines if not (LOAD_CHANGED.match(ln) or LOAD_REG.match(ln))]
    return [ln[:300] for ln in useful[-n:]], len(lines)


COMPACT_DROP_LOG = ("load", "check", "dump")


def _view(job: dict, verbose: bool = False) -> dict:
    """Що бачить агент. Без verbose — стисло: етап, час, кінець журналу, підсумки й лише нові помилки."""
    res = {k: v for k, v in job.items() if not k.startswith("_")}
    if job["state"] == "running" and job.get("_stage_t"):
        res["stage_text"] = STAGE_TEXT.get(job.get("stage", ""), job.get("stage", ""))
        res["stage_seconds"] = round(time.time() - job["_stage_t"])
        if job.get("_live_log"):
            tail, lines = _log_tail(job["_live_log"])
            res["log_tail"], res["log_lines_now"] = tail, lines
    try:
        res["elapsed"] = round((dt.datetime.now() - dt.datetime.fromisoformat(job["started"])).total_seconds())
    except Exception:  # noqa: BLE001
        pass
    if verbose or job["kind"] == "enterprise":
        return res
    if isinstance(res.get("files"), list) and job["kind"] != "package":
        res["files_count"] = len(res.pop("files"))
    if job["kind"] in COMPACT_DROP_LOG:
        if job["state"] in ("done", "check_failed", "check_timeout"):
            res.pop("log", None)  # підсумки вже в load_summary / errors; повний журнал — у log_file
        elif job["state"] == "running":
            res.pop("log", None)
        elif res.get("log"):
            res["log"] = "\n".join(res["log"].splitlines()[-20:])
    if isinstance(res.get("check"), dict):
        c = {k: v for k, v in res["check"].items()
             if not k.startswith("_") and (k != "log" or res["check"].get("state") == "error")}
        res["check"] = c
    return res


async def _designer_wait(job: dict, wait: int, verbose: bool = False) -> dict:
    """Чекає до зміни стану (state) або до wait секунд (не більше 600)."""
    t0 = time.time()
    end = t0 + max(0, min(int(wait), 600))
    while job["state"] == "running" and time.time() < end:
        await asyncio.sleep(1)
    res = _view(job, verbose)
    res["waited"] = round(time.time() - t0)
    if res["state"] == "running":
        if job["kind"] == "enterprise":
            res["hint"] = (f"Ще виконується. Чекайте далі: designer_status(\"{job['job']}\", wait=600). "
                           + UNSAFE_WARNING_HINT)
        else:
            res["hint"] = (f"Ще виконується ({res.get('stage_text', '')}). Чекайте далі: "
                           f"designer_status(\"{job['job']}\", wait=600) — виклик повертається, щойно операція "
                           "завершиться, або через 10 хв.")
    return res


ROOT_NAMES = {"configuration", "конфигурация", "конфігурація"}


def _dev_dir(v: dict, path: str, ext: str) -> Path:
    """Каталог XML: відносний шлях — від робочої папки проєкту бази, а не від поточного каталогу Мосту."""
    root = Path(v["project_dir"]) if v.get("project_dir") else None
    if path:
        p = Path(path)
        if p.is_absolute():
            return p
        if not root:
            raise BridgeError("не задано робочу папку проєкту бази, тож вкажіть повний шлях")
        return root / p
    if not root:
        raise BridgeError("не задано робочу папку проєкту бази (Пульт → база → Розробка)")
    return root / "src" / ("cfe" if ext else "cf") / ext


DUMP_CHILDREN = ("Формы", "Макеты", "Команды")
CHILD_KINDS = re.compile(r"^(.+)\.(Form|Template|Command|Форма|Макет|Команда)\.[^.]+$", re.I)


def _dump_children_com(base: str, db: dict, objects: list[str]) -> tuple[list[str], list[str]]:
    """Форми, макети й команди обʼєкта — окремі обʼєкти метаданих: з «-listFile» платформа вивантажує лише те,
    що перелічено явно. Тому доповнюємо список ними з метаданих бази. Повертає (дочірні, невідомі імена)."""
    c = _ctx(base, db)
    out, unknown = [], []
    for name in objects:
        o = c.Метаданные.НайтиПоПолномуИмени(name)
        if o is None:
            unknown.append(name)
            continue
        for coll in DUMP_CHILDREN:
            try:
                out += [x.ПолноеИмя() for x in _items(getattr(o, coll))]
            except Exception:  # noqa: BLE001 — у цього виду обʼєкта такої колекції немає
                pass
    return out, unknown


def _dump_children_info(info: Path, objects: list[str]) -> list[str]:
    """Запасний шлях без COM: дочірні форми/макети/команди з ConfigDumpInfo.xml попереднього вивантаження."""
    if not info.exists():
        return []
    names = re.findall(r'<Metadata name="([^"]+)"', info.read_text(encoding="utf-8-sig", errors="replace"))
    want = {o.lower() for o in objects}
    return [n for n in names if (m := CHILD_KINDS.match(n)) and m.group(1).lower() in want]


@mcp.tool()
async def designer_dump(base: str, target_dir: str = "", mode: str = "auto", extension: str = "",
                        objects: list[str] | None = None, overwrite_local: bool = False, wait: int = 110,
                        verbose: bool = False, wait_unlock: float = 0) -> dict:
    """Вивантажити конфігурацію бази в XML (Конфігуратор /DumpConfigToFiles). Пароль бази Міст підставляє сам,
    НЕ просіть його в користувача. Потрібен рівень config_access ≥ read.
    target_dir: за замовчуванням <project_dir>\\src\\cf (для розширення <project_dir>\\src\\cfe\\<імʼя>).
    mode: auto (лише зміни, якщо вивантаження вже є; інакше повне) | full | changes.
    extension: імʼя розширення (список дає base_info). objects: вивантажити лише ці обʼєкти
    (напр. ["Документ.РеализацияТоваровУслуг", "ОбщийМодуль.ОбщегоНазначения"]). Для великих конфігурацій це швидше.
    Форми, макети й команди обʼєкта платформа сама не вивантажує, тож Міст додає їх зі складу обʼєкта в базі
    (objects_total — скільки всього вивантажено); невідоме імʼя — помилка зі списком таких імен.
    Якщо в каталозі є незакомічені правки, вивантаження зупиниться, щоб їх не стерти: закомітьте їх у git.
    overwrite_local=true стирає їх. Вказуйте, лише якщо користувач прямо про це попросив.
    Відносний target_dir рахується від робочої папки проєкту бази. objects: корінь — "Configuration" (або «Конфигурация»).
    wait_unlock: якщо база зайнята, чекати до стількох хвилин (не більше 60) і повторювати.
    wait: скільки секунд чекати результату (потім викликайте designer_status)."""
    try:
        v, db, logs = _designer_ctx(base, "read")
        ext = _ext_name(extension)
        out = _dev_dir(v, target_dir, ext)
        out.mkdir(parents=True, exist_ok=True)
        if mode not in ("auto", "full", "changes"):
            raise BridgeError("mode: auto | full | changes")
        if not overwrite_local:
            problem = await asyncio.to_thread(guard.local_changes_error, out)
            if problem:
                raise BridgeError(problem)
        ops = ["/DumpConfigToFiles", str(out), "-Format", "Hierarchical"]
        extra: dict = {}
        if objects:
            objects = ["Configuration" if o.strip().lower() in ROOT_NAMES else o.strip() for o in objects if o.strip()]
            roots = [o for o in objects if o != "Configuration" and not CHILD_KINDS.match(o)]
            children: list[str] = []
            if roots and not ext:
                try:
                    children, unknown = await _run(_dump_children_com, base, db, roots)
                    if unknown:
                        raise BridgeError(f"у конфігурації бази немає обʼєктів: {unknown}. Формат: Report.Имя / "
                                          "Отчет.Имя, Document.Имя / Документ.Имя; список дає list_metadata")
                    await _run(_disconnect, base)
                except BridgeError:
                    raise
                except Exception as e:  # noqa: BLE001 — немає COM (база зайнята тощо): беремо з ConfigDumpInfo
                    children = _dump_children_info(Path(v["project_dir"]) / "src" / "cf" / "ConfigDumpInfo.xml", roots)
                    extra["children_note"] = (f"метадані бази недоступні ({str(e)[:150]}); форми й макети взято з "
                                              "ConfigDumpInfo.xml попереднього вивантаження" if children else
                                              f"метадані бази недоступні ({str(e)[:150]}): форми й макети не додано, "
                                              "перелічіть їх явно (Report.Имя.Form.Ф, Report.Имя.Template.М)")
            objects = list(dict.fromkeys(objects + children))
            extra["objects_total"] = len(objects)
            listfile = logs / f"dump-list-{base}-{_stamp()}.txt"
            listfile.write_text("\n".join(objects), encoding="utf-8-sig")
            ops += ["-listFile", str(listfile)]
            kind = "partial"
        else:
            incremental = mode == "changes" or (mode == "auto" and (out / "ConfigDumpInfo.xml").exists())
            ops += ["-update"] if incremental else []
            kind = "changes" if incremental else "full"
            extra["_descriptors"] = await asyncio.to_thread(_descriptors, out)
        if ext:
            ops += ["-Extension", ext]
        job = _designer_start(base, "dump", db, ops, logs, {"dir": str(out), "mode": kind, "extension": ext,
                                                            "overwrite_local": overwrite_local, **extra,
                                                            "_wait_unlock": min(max(0, wait_unlock), 60)})
        return await _designer_wait(job, wait, verbose)
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool()
async def designer_check(base: str, modes: list[str] | None = None, full: bool = False, extension: str = "",
                         baseline: str = "compare", limit: int = 40, check_timeout: int = 0, wait: int = 110,
                         verbose: bool = False) -> dict:
    """Синтакс-контроль модулів платформою (/CheckModules) у базі. Пароль Міст підставляє сам.
    modes: за замовчуванням за типом форм бази: звичайні → -ThickClientOrdinaryApplication -Server -ExternalConnection,
    керовані → -ThinClient -Server -ExternalConnection. Свої режими виберіть із переліку: -ThinClient -WebClient -Server
    -ExternalConnection -ThickClientOrdinaryApplication -ThickClientManagedApplication -ExtendedModulesCheck та ін.
    full=true запускає повну перевірку конфігурації (/CheckConfig з -ConfigLogIntegrity -IncorrectReferences): довше,
    але знаходить биті посилання й помилки метаданих. extension: перевірити розширення.
    Перевіряється конфігурація В БАЗІ: після правок у файлах завантажте їх designer_load (можна одразу check=true).
    Відповідь містить не журнал, а список помилок errors (не більше limit), їх кількість errors_total і log_lines —
    кількість рядків журналу. baseline: "compare" (за замовчуванням) — лише помилки, яких не було в збереженому
    базовому рівні (якщо рівня ще немає, лише кількість); "save" — запамʼятати поточний стан як базовий (робіть це
    ДО своїх правок; теж лише кількість); "ignore" — усі помилки. Повний журнал — у log_file.
    check_timeout: секунд до примусового завершення зависної перевірки (за замовчуванням 3× від типового часу цієї
    перевірки, не менше 10 хв; без історії 30 хв); тоді state = "check_timeout" і пояснення в result.
    Поки триває: stage, stage_seconds, log_tail (останні рядки), log_lines_now; typical — звичні час і довжина журналу.
    wait: скільки секунд чекати завершення (далі designer_status). verbose=true — повна відповідь."""
    try:
        if baseline not in BASELINE_MODES:
            raise BridgeError("baseline: compare | save | ignore")
        v, db, logs = _designer_ctx(base, "read")
        ext = _ext_name(extension)
        kind = ""
        if not modes:
            kind = await _run(_forms_kind, base, db, v)
            modes = _default_modes(kind)
        bad = [m for m in modes if m not in CHECK_MODES]
        if bad:
            raise BridgeError(f"невідомі прапорці {bad}; дозволено: {' '.join(CHECK_MODES)}")
        if full:
            modes = list(dict.fromkeys([*modes, "-ConfigLogIntegrity", "-IncorrectReferences"]))
        ops = ["/CheckConfig" if full else "/CheckModules", *modes] + (["-Extension", ext] if ext else [])
        job = _designer_start(base, "check", db, ops, logs,
                              {"modes": modes, "forms": kind or "задано вручну", "full": full, "extension": ext},
                              check={"ops": ops, "baseline": baseline, "limit": limit, "timeout": check_timeout})
        return await _designer_wait(job, wait, verbose)
    except Exception as e:  # noqa: BLE001
        return _err(e)


def _check_root_partial(src: Path, lst: list[str], ext: str) -> None:
    """Захист кореня конфігурації під час часткового завантаження.

    Якщо в списку є Configuration.xml, платформа разом із ним бере з каталогу Ext/ модулі сеансу, прикладної
    програми, звичайної прикладної програми, зовнішнього зʼєднання, а також довідку, логотип, заставку й командний
    інтерфейс. Файл, якого в Ext/ немає, платформа вважає порожнім і затирає ним цей обʼєкт у базі. Так 2026-12-02
    було стерто кореневі модулі двох копій. Тому без кореневих модулів в Ext/ таке завантаження заборонено.
    Самі файли Ext/ у список не вносяться: платформа їх не приймає окремо («Невідомий обʼєкт метаданих Ext»).
    """
    if ext:
        return
    if any(f.lower().startswith("ext/") for f in lst):
        raise BridgeError("файли кореня (Ext/...) окремо не завантажуються: внесіть у список лише Configuration.xml, "
                          "а повну папку Ext/ з актуального вивантаження бази покладіть поруч із ним")
    if not any(f.lower() == "configuration.xml" for f in lst):
        return
    root = src / "Ext"
    modules = sorted(p.name for p in root.glob("*Module.bsl")) if root.is_dir() else []
    if not modules:
        raise BridgeError(
            f"у списку є Configuration.xml, але в {root} немає кореневих модулів (SessionModule.bsl, "
            "ManagedApplicationModule.bsl тощо). Платформа затре ними модулі сеансу й прикладної програми в базі. "
            "Скопіюйте повну папку Ext/ з актуального вивантаження цієї бази (designer_dump) у каталог завантаження "
            "й повторіть; після завантаження звірте корінь: designer_dump(base, objects=[\"Configuration\"]).")


EXT_PART = re.compile(r"^(.+/Ext/[^/]+)/.+$", re.I)


def _form_parts(src: Path, lst: list[str]) -> tuple[list[str], list[str]]:
    """Файли всередині …/Ext/Form/, …/Ext/Template/, …/Ext/Help/ тощо платформа окремо не приймає («Невідомий обʼєкт
    метаданих ….Ext»): вони вантажаться разом зі своїм Form.xml / Form.bin / Template.xml / Help.xml. Файли кореня
    (Ext/…) вантажаться разом із Configuration.xml, якщо він є в списку."""
    out: list[str] = []
    replaced: list[str] = []
    root = next((f for f in lst if f.lower() == "configuration.xml"), "")
    for f in lst:
        m = EXT_PART.match(f)
        whole = ""
        if m:
            whole = next((m.group(1) + x for x in (".xml", ".bin") if (src / (m.group(1) + x)).exists()), "")
            if not whole and m.group(1).lower().endswith("/ext/form"):
                raise BridgeError(f"{f}: модуль форми вантажиться разом з Form.xml, а його в {src / m.group(1)}.xml немає")
        elif root and f.lower().startswith("ext/"):
            whole = root
        if whole:
            replaced.append(f"{f} → {whole}")
            f = whole
        if f not in out:
            out.append(f)
    return out, replaced


SERVICE_FILES = re.compile(r"(ParentConfigurations\.bin|ConfigDumpInfo\.xml)$", re.I)


def _load_files(src: Path, project: Path, files: list[str]) -> tuple[list[str], list[str]]:
    """Список від агента (зокрема весь git diff) → шляхи відносно вивантаження і пропущені файли з причиною.
    Невідомий шлях лишається у списку: далі буде помилка, бо це може бути одрук."""
    try:
        prefix = src.resolve().relative_to(project.resolve()).as_posix().strip(".")
    except ValueError:
        prefix = ""
    out: list[str] = []
    skipped: list[str] = []
    for f in dict.fromkeys(x.strip().strip('"').replace("\\", "/") for x in files if x.strip()):
        if Path(f).is_absolute():
            try:
                f = Path(f).resolve().relative_to(src.resolve()).as_posix()
            except ValueError:
                skipped.append(f"{f}: поза вивантаженням {src}")
                continue
        f = f[2:] if f.startswith("./") else f
        if SERVICE_FILES.search(f):
            skipped.append(f"{f}: службовий файл, частково не завантажується")
            continue
        inside = not prefix
        if prefix and f.lower().startswith(prefix.lower() + "/") and not (src / f).exists():
            f, inside = f[len(prefix) + 1:], True
        # поза Ext/ у вивантаженні бувають лише .xml, а в корені — лише Configuration.xml
        if (src / f).exists() and "ext" not in f.lower().split("/")[:-1] and f.lower() != "configuration.xml" and (
                "/" not in f or not f.lower().endswith(".xml")):
            skipped.append(f"{f}: не файл конфігурації")
        elif (src / f).exists():
            out.append(f)
        elif not inside and (project / f).exists():
            skipped.append(f"{f}: поза вивантаженням {prefix}")
        elif guard.was_deleted(src, f):
            skipped.append(f"{f}: файл вилучено. Щоб обʼєкт зник і з бази, у списку має бути XML його батька "
                           "(для обʼєкта верхнього рівня — Configuration.xml)")
        else:
            out.append(f)
    return out, skipped


@mcp.tool()
async def designer_load(base: str, files: list[str] | None = None, source_dir: str = "", update_db: bool = False,
                        extension: str = "", check: bool | str = False, check_timeout: int = 0, wait: int = 110,
                        verbose: bool = False, verify: bool = True, wait_unlock: float = 0) -> dict:
    """Завантажити XML-файли в конфігурацію копії (/LoadConfigFromFiles), за потреби одразу оновити БД (/UpdateDBCfg).
    Потрібен config_access = load. Перед цим зробіть обовʼязкові перевірки з project_info (BSL LS тощо) і коміт.
    files: відносні шляхи для часткового завантаження (напр. "CommonModules/Х/Ext/Module.bsl", "Catalogs/Y.xml");
    можна передати повний список із git diff: частини макетів, довідок і картинок замінюються на їхній XML, файли поза
    вивантаженням і вилучені пропускаються (files_replaced, files_skipped). Без files завантажується весь каталог.
    wait_unlock: якщо база зайнята, чекати до стількох хвилин і повторювати. source_dir: за замовчуванням <project_dir>\\src\\cf.
    extension: завантажити розширення (з <project_dir>\\src\\cfe\\<імʼя>); якщо його ще немає в базі, воно буде створене.
    Для розширень потрібен ще дозвіл «встановлювати розширення» (extensions = true).
    Модуль форми (…/Forms/Ф/Ext/Form/Module.bsl) окремо не вантажиться: Міст сам замінить його на Form.xml форми.
    update_db=true оновлює БД одразу після завантаження, окремого виклику не треба.
    check=true після успішного завантаження запускає синтакс-контроль (як designer_check з baseline="compare")
    і повертає в полі check лише нові помилки (це вся конфігурація: 3–5 хв). check="quick" — замість цього до
    завантаження bsl_diff лише змінених модулів відносно HEAD (секунди): синтаксична помилка зупиняє завантаження, а
    нові зауваження — у полі bsl. Для проміжних завантажень; перед здачею роботи — check=true; check_timeout — як у designer_check.
    Етапи видно в stage: load → update_db → verify → check → done. Після завантаження load_summary («нових: N,
    змінених: M») і new_objects. Платформа часто не пише в журнал про змінені модулі, тож «змінених: 0» нічого не
    доводить. Тому для files Міст після завантаження вивантажує ці ж обʼєкти й звіряє з файлами (verify=true за
    замовчуванням; для форми звіряється і її Module.bsl): verify = {checked, same, differs, missing_in_base}.
    differs — що в базі не так, як у файлі (для .bsl з першим різним рядком). Стан check_timeout — перевірка зависла й зупинена; check_failed — у перевірці є помилки.
    Якщо платформа впала на старті (код 0xC0000005, журнал порожній), Міст один раз повторює запуск (поле retried).
    Перед завантаженням Міст шукає повтори UUID (обʼєкт чи реквізит скопійовано без нових UUID): платформа
    на них відповідає лише «Помилка перетворення даних XML» без місця.
    COM-зʼєднання з базою Міст закриває сам."""
    try:
        v, db, logs = _designer_ctx(base, "load")
        ext = _ext_name(extension)
        if ext and not v.get("extensions"):
            raise BridgeError(f"для бази '{base}' не дозволено встановлювати розширення. Дозволити може людина: "
                              f"settings_base(base, fields={{\"extensions\": true}}) → підтвердження в Пульті.")
        src = _dev_dir(v, source_dir, ext)
        if not (src / "Configuration.xml").exists():
            raise BridgeError(f"у каталозі {src} немає Configuration.xml, тому це не XML-вивантаження конфігурації")
        ops = ["/LoadConfigFromFiles", str(src)]
        extra: dict = {"dir": str(src), "update_db": update_db, "_wait_unlock": min(max(0, wait_unlock), 60)}
        if files:
            lst, skipped = await asyncio.to_thread(_load_files, src, Path(v["project_dir"] or src), files)
            if skipped:
                extra["files_skipped"] = skipped[:50]
            lst, replaced = _form_parts(src, lst)
            if replaced:
                extra["files_replaced"] = replaced
            missing = [f for f in lst if not (src / f).exists()]
            if missing:
                raise BridgeError(f"файлів немає у {src}: {missing[:10]}")
            if not lst:
                raise BridgeError("нічого завантажувати (службові файли підтримки частково не завантажуються)")
            _check_root_partial(src, lst, ext)
            listfile = logs / f"load-list-{base}-{_stamp()}.txt"
            listfile.write_text("\n".join(str(src / f) for f in lst), encoding="utf-8-sig")
            ops += ["-listFile", str(listfile), "-partial", "-updateConfigDumpInfo"]
            extra["files"] = lst
            if verify:
                extra["_verify"] = {"files": lst, "src": str(src), "ext": ext}
        problems, note = await asyncio.to_thread(guard.uuid_conflicts, src, extra.get("files"))
        if problems:
            more = f" та ще {len(problems) - 15}" if len(problems) > 15 else ""
            raise BridgeError("нічого не завантажено: у файлах повторюються UUID (так буває, коли обʼєкт чи реквізит "
                              "скопійовано з наявного). Дайте копіям нові UUID: " + "; ".join(problems[:15]) + more)
        if note:
            extra["uuid_check"] = note
        if check not in (True, False, "quick"):
            raise BridgeError('check: true | false | "quick"')
        if check == "quick":
            check = False
            mods = [f.relative_to(src).as_posix() for x in extra.get("files", []) for f in
                    ([src / x] if x.lower().endswith(".bsl") else (src / re.sub(r"\.(xml|bin)$", "", x, flags=re.I)).glob("*.bsl")
                     if "/ext/" in x.lower() else [])]
            if not extra.get("files"):
                raise BridgeError('check="quick" працює зі списком files; для всієї конфігурації — check=true')
            quick = await asyncio.to_thread(_bsl_check, src, mods, "HEAD", None) if mods else {"note": "модулів у списку немає", "_parse": []}
            if quick.pop("_parse"):
                return {"error": "нічого не завантажено: у модулях синтаксичні помилки", "bsl": quick}
            extra["bsl"] = quick
        ops += ["-Format", "Hierarchical"] + (["-Extension", ext] if ext else [])
        if update_db and ext:  # розширення: в одному запуску, без другого -Extension (двічі платформа не приймає)
            steps = [("load_update_db", ops + ["/UpdateDBCfg"])]
        elif update_db:  # окремими запусками: видно, на якому етапі операція
            steps = [("load", ops), ("update_db", ["/UpdateDBCfg"])]
        else:
            steps = [("load", ops)]
        extra["extension"] = ext
        chk = None
        if check:
            modes = _default_modes(await _run(_forms_kind, base, db, v))
            chk = {"ops": ["/CheckModules", *modes] + (["-Extension", ext] if ext else []), "baseline": "compare",
                   "timeout": check_timeout}
        await _run(_disconnect, base)
        await asyncio.to_thread(_free_for_load, base, v)
        job = _designer_start(base, "load", db, ops, logs, extra, check=chk, steps=steps)
        return await _designer_wait(job, wait, verbose)
    except Exception as e:  # noqa: BLE001
        return _err(e)


def _bsl_check(src: Path, files: list[str], ref: str, base_dir: Path | None) -> dict:
    """Нові зауваження BSL LS у файлах відносно коміту або іншого каталогу (напр. свіжого вивантаження)."""
    import bas_bsl
    tools = bc.dev_tools(bc.load(bc.follow_moved(CONFIG_PATH))[0])
    if not tools["java"] or not tools["bsl_ls"]:
        raise BridgeError("немає " + ", ".join(tools["missing"]) + ": поставити можна в Пульті → «Налаштування» → «Стан системи»")
    try:
        if not files:
            if base_dir:
                raise BridgeError("з base_dir вкажіть files")
            files = bas_bsl.changed_modules(src, ref)
        mods = [f.replace("\\", "/") for f in files if f.lower().endswith(".bsl")]
        after = {f: (src / f).read_bytes() for f in dict.fromkeys(mods) if (src / f).is_file()}
        before = {f: ((base_dir / f).read_bytes() if (base_dir / f).is_file() else None) if base_dir else
                  bas_bsl.git_bytes(src, "show", f"{ref}:./{f}") for f in after}
        res = bas_bsl.new_remarks(tools["java"], tools["bsl_ls"], before, after)
    except (ValueError, OSError, subprocess.SubprocessError) as e:
        raise BridgeError(f"BSL LS: {str(e)[:600]}") from None
    count: dict[str, int] = {}
    for d in res["new"]:
        count[d["severity"]] = count.get(d["severity"], 0) + 1
    main = [d for d in res["new"] if d["severity"] in ("Error", "Warning")]
    out = {"compared_with": str(base_dir or ref), "files": res["files"], "new_count": count,
           "new": main[:40], "known": res["total"] - len(res["new"]), "gone": res["gone"], "_parse": res["parse_errors"]}
    if len(main) > 40:
        out["new_more"] = len(main) - 40
    if not res["files"]:
        out["note"] = f"змінених модулів відносно {base_dir or ref} немає. Якщо правку вже закомічено, вкажіть попередній коміт"
    return out


@mcp.tool()
async def bsl_diff(base: str, files: list[str] | None = None, base_ref: str = "HEAD", base_dir: str = "",
                   source_dir: str = "", extension: str = "") -> dict:
    """Лише НОВІ зауваження BSL Language Server після правки: змінені модулі до й після, одним викликом (секунди,
    а не вся конфігурація). files: шляхи .bsl відносно вивантаження; без них — усі модулі, змінені відносно
    base_ref, і нові файли. base_ref: коміт, з яким порівнювати (HEAD — незакомічені правки). base_dir: замість
    коміту — інший каталог (напр. свіже вивантаження після port_changes). source_dir: за замовчуванням src\\cf.
    Відповідь: new — нові помилки й попередження (файл, рядок, код), new_count за рівнями (стильові Information і Hint
    лише в лічильнику), known — скільки було й раніше, gone — скільки зникло. Перевірку платформою не замінює."""
    try:
        _, _db, _logs = _designer_ctx(base, "read")
        v = _view_of(base)
        ext = _ext_name(extension)
        src = _dev_dir(v, source_dir, ext)
        if not src.is_dir():
            raise BridgeError(f"немає каталогу {src}")
        res = await asyncio.to_thread(_bsl_check, src, files or [], base_ref, _dev_dir(v, base_dir, "") if base_dir else None)
        if res.pop("_parse"):
            res["warning"] = "Є синтаксичні помилки (ParseError): такий модуль не завантажувати"
        return res
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool()
async def port_changes(base: str, from_commit: str, to_commit: str = "HEAD", source_base: str = "",
                       fresh_dir: str = "", out_dir: str = "") -> dict:
    """Перенести доробки у СВІЖУ копію: зміни src\\cf між двома комітами накладаються на свіже вивантаження цієї
    копії триточковим злиттям. У базу нічого не завантажує.
    base: копія, куди переносимо. source_base: база, у проєкті якої коміти (за замовчуванням та сама).
    Крок 1 — без fresh_dir: список обʼєктів, які треба свіжо вивантажити, і готовий виклик designer_dump.
    Крок 2 — з fresh_dir: злиття в out_dir (за замовчуванням src\\port-<час>): taken — свіжа копія цього файлу не
    міняла, взято доробку; merged — злито обидва боки; already — уже є; conflicts — розібрати вручну (файли з мітками
    <<<<<<< лежать у out_dir\\_conflicts і в список завантаження не входять); missing_in_fresh — обʼєкта в новій
    версії немає; deleted_in_source — доробка вилучила файл. files — готовий список для designer_load(source_dir=out_dir).
    Поруч Міст кладе свіжі файли, без яких часткове завантаження затерло б модулі."""
    try:
        import bas_port
        v, _db, _logs = _designer_ctx(base, "read")
        src_view = _view_of(source_base) if source_base else v
        if source_base:
            allowed_base(source_base, "read")
        src = _dev_dir(src_view, "", "")
        if not src.is_dir():
            raise BridgeError(f"немає вивантаження {src}")
        for ref in (from_commit, to_commit):
            if not re.fullmatch(r"[\w./~^@{}\-]{1,100}", ref) or ref.startswith("-"):
                raise BridgeError(f"не схоже на коміт: {ref}")
        items = await asyncio.to_thread(bas_port.changes, src, from_commit, to_commit)
        if not items:
            return {"files": [], "note": f"між {from_commit} і {to_commit} у {src} змін немає"}
        if not fresh_dir:
            new = {f[:-4] for s, f in items if s == "A" and f.count("/") == 1 and f.lower().endswith(".xml")}
            objs, other = [], []
            for s, f in items:
                top = "/".join(f.split("/")[:2])
                if re.sub(r"\.xml$", "", top, flags=re.I) in new:
                    continue  # новий обʼєкт: у свіжій копії його немає
                if f.lower() == "configuration.xml" or f.lower().startswith("ext/"):
                    objs.append("Configuration")
                    continue
                kind, name = MD_FOLDERS.get(f.split("/")[0]), re.sub(r"\.xml$", "", top.split("/")[-1], flags=re.I)
                (objs if kind else other).append(f"{kind}.{name}" if kind else f)
            objs = sorted(set(objs))
            res = {"changed_files": len(items), "new_objects": sorted(new), "objects_to_dump": objs,
                   "next": f"designer_dump(\"{base}\", objects=<objects_to_dump>, target_dir=\"src/fresh\", mode=\"full\"), "
                           "потім port_changes ще раз із тими самими комітами й fresh_dir=\"src/fresh\""}
            if other:
                res["dump_whole"] = other[:20]
                res["next"] += ". Для файлів у dump_whole потрібне повне вивантаження (без objects)"
            return res
        fresh = _dev_dir(v, fresh_dir, "")
        if not fresh.is_dir():
            raise BridgeError(f"немає свіжого вивантаження {fresh}")
        out = _in_project(v, out_dir or f"src/port-{_stamp()}", "out_dir")
        if out.exists() and any(out.iterdir()):
            raise BridgeError(f"{out} не порожній: вкажіть інший каталог, щоб не змішати результати")
        out.mkdir(parents=True, exist_ok=True)
        res = await asyncio.to_thread(bas_port.port, src, from_commit, to_commit, fresh, out, items)
        res = {"out_dir": str(out), **{k: x for k, x in res.items() if x or k in ("files", "conflicts")}}
        res["next"] = (("Спершу розберіть conflicts: виправлений файл покладіть у out_dir на його місце й додайте до files. "
                        if res["conflicts"] or res.get("missing_in_fresh") else "")
                       + f"Перевірте bsl_diff(\"{base}\", files, source_dir=out_dir, base_dir=fresh_dir), потім "
                         f"designer_load(\"{base}\", files, source_dir=out_dir, update_db=true, check=true)")
        audit({"tool": "port_changes", "base": base, "from": from_commit, "to": to_commit, "out": str(out),
               "files": len(res["files"]), "conflicts": len(res["conflicts"])})
        return res
    except (ValueError, OSError, subprocess.SubprocessError) as e:
        return _err(BridgeError(str(e)))
    except Exception as e:  # noqa: BLE001
        return _err(e)


@mcp.tool()
async def client_package(base: str, title: str, from_commit: str = "", to_commit: str = "HEAD", notes: list[str] | None = None,
                         checks: list[str] | None = None, extension: str = "", epf: list[str] | None = None,
                         wait: int = 110) -> dict:
    """Підготувати пакет змін для клієнта: файли встановлення, перелік змінених обʼєктів, інструкція з відкатом і архів .zip
    у <project_dir>\\delivery. У базу клієнта Міст нічого не ставить: це робить людина за інструкцією, після резервної копії.
    title — назва для клієнта («Друк ТТН у накладній»). from_commit — стан до доробки: зміни src\\cf від нього до to_commit
    потрапляють у перелік, а конфігурація копії вивантажується в .cf. extension — імʼя розширення: у пакет іде .cfe. epf —
    імена готових файлів з <project_dir>\\epf (.epf, .erf). notes — що зміниться для користувачів, 1–5 речень звичайною
    мовою без назв модулів; checks — що перевірити після встановлення. Перед пакетом: усе закомічено, завантажено в копію й
    перевірено designer_check. Стан тривалого: designer_status(job)."""
    try:
        import bas_package as pk
        import bas_port
        need_cfg = bool(from_commit or extension)
        v, db, logs = _designer_ctx(base, "read" if need_cfg else "none")
        if not title.strip():
            raise BridgeError("title: назва пакета для клієнта")
        if not need_cfg and not epf:
            raise BridgeError("нема що пакувати: вкажіть from_commit (зміни конфігурації), extension або epf")
        ext, project = _ext_name(extension), Path(v["project_dir"])
        for ref in (from_commit, to_commit):
            if ref and (not re.fullmatch(r"[\w./~^@{}\-]{1,100}", ref) or ref.startswith("-")):
                raise BridgeError(f"не схоже на коміт: {ref}")
        objects, warnings, src = [], [], _dev_dir(v, "", ext)
        if from_commit:
            if not src.is_dir():
                raise BridgeError(f"немає вивантаження {src}")
            items = await asyncio.to_thread(bas_port.changes, src, from_commit, to_commit)
            objects = pk.describe(src, items, MD_FOLDERS)
            if not objects:
                raise BridgeError(f"між {from_commit} і {to_commit} у {src} змін конфігурації немає")
            dirty = await asyncio.to_thread(guard.local_changes, src)
            if dirty[0]:
                warnings.append(f"є незакомічені правки ({len(dirty[0])}): у переліку змін їх немає, а у файлі конфігурації вони можуть бути")
        sources = []
        for name in epf or []:
            f, _rel = _epf_file(v, name, (".epf", ".erf"))
            sources.append(f)
        out = pk.new_dir(project, title)
        files = []
        for f in sources:
            shutil.copy2(f, out / f.name)
            files.append({"file": f.name, "kind": f.suffix.lower()[1:], "name": f.stem})
        steps = []
        if ext:
            files.insert(0, {"file": f"{ext}.cfe", "kind": "cfe", "name": ext})
            steps.append(("package", ["/DumpCfg", str(out / f"{ext}.cfe"), "-Extension", ext]))
        elif from_commit:
            files.insert(0, {"file": "Конфігурація.cf", "kind": "cf", "name": ""})
            steps.append(("package", ["/DumpCfg", str(out / "Конфігурація.cf")]))
        info = v.get("info") or {}
        head = await asyncio.to_thread(snap._git_head, v) if from_commit else ""
        meta = {"title": title.strip()[:120], "date": f"{dt.date.today():%d.%m.%Y}", "from": from_commit,
                "commit": (head if to_commit == "HEAD" else to_commit) if from_commit else "",
                **{k: info.get(k) or "" for k in ("config", "synonym", "version", "platform")},
                "notes": [str(x)[:600] for x in (notes or [])][:20], "checks": [str(x)[:600] for x in (checks or [])][:20]}
        if not meta["notes"]:
            warnings.append("notes порожні: додайте, що зміниться для користувачів, інакше клієнт побачить лише назви обʼєктів")
        tail = {**({"warnings": warnings} if warnings else {}), "objects": len(objects),
                "next": "Перегляньте Інструкція.html, покажіть її користувачу. Надсилає й встановлює пакет людина."}

        def done() -> dict:
            res = {**pk.finish(out, meta, objects, files), **tail}
            audit({"tool": "client_package", "base": base, "title": meta["title"], "dir": str(out), "from": from_commit, "to": to_commit,
                   "files": [f["file"] for f in files], "objects": len(objects)})
            return res
        if not steps:
            return {"state": "done", **await asyncio.to_thread(done)}
        await _run(_disconnect, base)
        job = _designer_start(base, "package", db, [], logs, {"_after": done}, steps=steps)
        return await _designer_wait(job, wait)
    except Exception as e:  # noqa: BLE001
        audit({"tool": "client_package", "base": base, "title": title, "error": str(e)})
        return _err(e)


@mcp.tool()
async def designer_status(job: str = "", wait: int = 300, verbose: bool = False) -> dict:
    """Стан будь-якої тривалої операції Мосту: Конфігуратор, збирання й запуск обробок, знімки, пакети. Без job — список.
    wait: чекати до завершення операції, але не довше wait секунд (максимум 600). Відповідь стисла: state, stage
    (load / update_db / check / done), stage_seconds, elapsed, log_tail — останні рядки журналу, підсумки й лише
    нові помилки. verbose=true — усе, зокрема повний список files і хвіст журналу."""
    if not job:
        return {"jobs": [{k: j.get(k) for k in ("job", "base", "kind", "state", "stage", "started")} for j in _jobs.values()]}
    j = _jobs.get(job)
    if not j:
        return {"error": f"операції '{job}' немає (Міст міг перезапуститися). Запустіть її знову"}
    res = await _designer_wait(j, wait, verbose)
    return _post_view(j, res) if j.get("post_test") else _form_view(j, res) if j.get("form_check") else res


# ───────────────────────────── зовнішні обробки й звіти: розбирання, збирання, перевірка ─────────────────────────────
# Працюють через скрипти cc-1c-skills і тимчасову порожню базу: базу користувача не відкривають, пароль не потрібен.

def _cc_script(name: str) -> Path:
    cc = bc.dev_tools(load_config()).get("cc_skills")
    f = Path(cc or "") / ".claude" / "skills" / name / "scripts" / f"{name}.py"
    if not cc or not f.exists():
        raise BridgeError("не знайдено скіли 1С (cc-1c-skills). Відкрийте Пульт → «Налаштування» → «Стан системи» і натисніть «Встановити»")
    if name == "epf-build":  # скіли могли оновити повз Міст: виправлення накладаються тут же (повторно — ні)
        import bas_cc_patch
        bas_cc_patch.patch_tree(Path(cc))
    return f


def _work_roots(v: dict) -> list[Path]:
    """Де можна читати й складати XML та файли обробок: проєкт цієї бази, проєкти інших копій, тимчасовий каталог."""
    import tempfile
    roots = [v.get("project_dir")]
    try:
        cfg = load_config()
        roots += [(p.get("dev") or {}).get("project_dir") for p in cfg.get("bases", {}).values() if p.get("copy") is True]
    except Exception:  # noqa: BLE001
        pass
    return list(dict.fromkeys(Path(os.path.realpath(r)) for r in [*roots, tempfile.gettempdir()] if r))


def _in_project(v: dict, rel: str, what: str, others: bool = False) -> Path:
    """Шлях лише всередині робочої папки проєкту бази (без виходу через «..»); others — також у проєктах інших
    копій і в тимчасовому каталозі (для XML-джерел обробок)."""
    root = Path(os.path.realpath(v["project_dir"]))
    f = Path(rel)
    f = Path(os.path.realpath(f if f.is_absolute() else root / f))
    if not f.is_relative_to(root) and not (others and any(f != r and f.is_relative_to(r) for r in _work_roots(v))):
        raise BridgeError(f"{what} має бути в робочій папці проєкту {root}"
                          + (", у проєкті іншої бази з list_bases або в тимчасовому каталозі" if others else "")
                          + f", а не {f}")
    return f


def _epf_job(base: str, kind: str, cmd: list[str], logs: Path, extra: dict, done=None) -> dict:
    import subprocess
    jid = f"{kind}-{base}-{_stamp()}"
    job = {"job": jid, "base": base, "kind": kind, "state": "running",
           "started": dt.datetime.now().isoformat(timespec="seconds"), **extra}
    _jobs[jid] = job
    work = logs / jid
    work.mkdir(parents=True, exist_ok=True)

    def run():
        t0 = time.time()
        try:  # cwd — порожній каталог: скрипт не підхопить чужий .v8-project.json
            p = bc.run_quiet(cmd, timeout=1800, cwd=work,  # за таймаутом гине й запущений скриптом 1cv8
                             env={**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"})
            out = (p.stdout or "") + (("\n" + p.stderr) if p.stderr.strip() else "")
            job.update(state="done" if p.returncode == 0 else "error", exit_code=p.returncode, log=out[-4000:])
        except subprocess.TimeoutExpired:
            job.update(state="error", log="перевищено 30 хв")
        except Exception as e:  # noqa: BLE001
            job.update(state="error", log=str(e))
        if job["state"] == "done":
            job["_log"] = job.pop("log", "")  # самі шляхи й командні рядки; потрібен лише з помилкою
        if done:
            try:
                done(job)
            except Exception as e:  # noqa: BLE001
                job["note"] = str(e)
        job["seconds"] = round(time.time() - t0)
        audit({"tool": kind, "base": base, "job": jid, "result": job["state"], "seconds": job["seconds"]})

    threading.Thread(target=run, daemon=True).start()
    return job


def _epf_ctx(base: str) -> tuple[dict, dict, Path, str]:
    v, db, logs = _designer_ctx(base, "none")
    if not v.get("project_dir"):
        raise BridgeError("не задано робочу папку проєкту бази (Пульт → база → Розробка)")
    return v, db, logs, str(Path(db["exe"]).parent)


@mcp.tool()
async def epf_dump(base: str, epf: str, out_dir: str = "", overwrite: bool = False, wait: int = 120) -> dict:
    """Розібрати зовнішню обробку чи звіт (.epf / .erf) у XML-файли, щоб читати й правити код.
    epf: шлях у робочій папці проєкту (зазвичай «epf\\Імʼя.epf»). out_dir: куди (за замовчуванням src\\epf\\<Імʼя>).
    Повним шляхом можна вказати й проєкт іншої бази з list_bases або тимчасовий каталог (порівняти версії).
    Розбирає Конфігуратор цієї копії (потрібен config_access не нижче read): так зберігаються посилальні типи
    реквізитів (СправочникСсылка тощо), які в порожній базі зникли б. Дані бази не змінюються.
    Стан тривалого розбору: designer_status(job)."""
    try:
        v, db, logs = _designer_ctx(base, "read")
        if not v.get("project_dir"):
            raise BridgeError("не задано робочу папку проєкту бази (Пульт → база → Розробка)")
        root = Path(os.path.realpath(v["project_dir"]))
        f = _in_project(v, epf if Path(epf).is_absolute() or Path(epf).parts[:1] == ("epf",) else str(Path("epf") / epf), "обробка", others=True)
        if f.suffix.lower() not in (".epf", ".erf") or not f.is_file():
            raise BridgeError(f"немає файлу обробки чи звіту {f}")
        out = _in_project(v, out_dir or str(Path("src") / "epf" / f.stem), "каталог для XML", others=True)
        if out.exists() and any(out.iterdir()) and not overwrite:
            raise BridgeError(f"каталог {out} не порожній. Щоб перезаписати, overwrite=true (спершу закомітьте правки)")
        out.mkdir(parents=True, exist_ok=True)
        job = _designer_start(base, "dump_epf", db, ["/DumpExternalDataProcessorOrReportToFiles", str(out), str(f)], logs,
                              {"epf": str(f.relative_to(root) if f.is_relative_to(root) else f), "out_dir": str(out)})
        return await _designer_wait(job, wait)
    except Exception as e:  # noqa: BLE001
        return _err(e)


def _epf_build_cmd(v: dict, v8: str, src: Path, out: Path, check: bool) -> list[str]:
    ctx = "ThickClientOrdinaryApplication,Server" if (v.get("info") or {}).get("forms") == "звичайні" else "ThinClient,Server"
    cmd = [sys.executable, "-X", "utf8", str(_cc_script("epf-build")), "-V8Path", v8, "-SourceFile", str(src),
           "-OutputFile", str(out), "-Checks", "modules,handlers" if check else "off", "-Context", ctx]
    cf = Path(v["project_dir"]) / "src" / "cf"
    if (cf / "Configuration.xml").exists():
        # завжди, не лише з перевіркою: звідси перевірка бере загальні модулі, а заглушки спільних картинок —
        # справжні UUID (інакше випадкові)
        cmd += ["-ConfigSrc", str(cf)]
    return cmd


def _epf_src(v: dict, src: str) -> Path:
    f = _in_project(v, src, "XML-джерела обробки", others=True)
    if f.is_dir():
        xml = [x for x in f.glob("*.xml")]
        if len(xml) != 1:
            raise BridgeError(f"у {f} має бути один кореневий XML обробки, знайдено: {[x.name for x in xml]}")
        f = xml[0]
    if not f.is_file():
        raise BridgeError(f"немає файлу {f}")
    return f


def _epf_prepare(f: Path, work: Path) -> tuple[Path, list[str]]:
    """Типові помилки XML зовнішньої обробки, перенесеної з конфігурації (або навпаки), на яких збирання падає
    з малозрозумілою помилкою:
    - VariantsStorage з посиланням на сховище конфігурації — у зовнішнього звіту його бути не може;
    - тип cfg:DataProcessorObject.<своє імʼя> / cfg:ReportObject.<своє імʼя> замість External…Object.
    Вихідні файли не змінюються: виправляється копія в службовому каталозі, а у відповіді — що й де виправлено,
    щоб перенести у свої файли. Повертає (кореневий XML для збирання, список виправлень)."""
    text = f.read_text(encoding="utf-8-sig", errors="replace")
    m = re.search(r"<Name>([^<]+)</Name>", text)
    own = m.group(1).strip() if m else f.stem
    rules = [
        (re.compile(r"<VariantsStorage>[^<]+</VariantsStorage>"), "<VariantsStorage/>",
         "VariantsStorage вказує на сховище конфігурації: у зовнішньому звіті має бути порожнім"),
        (re.compile(rf"cfg:DataProcessorObject\.{re.escape(own)}\b"), f"cfg:ExternalDataProcessorObject.{own}",
         f"cfg:DataProcessorObject.{own} → cfg:ExternalDataProcessorObject.{own}"),
        (re.compile(rf"cfg:ReportObject\.{re.escape(own)}\b"), f"cfg:ExternalReportObject.{own}",
         f"cfg:ReportObject.{own} → cfg:ExternalReportObject.{own}"),
    ]
    files = [f] + ([p for p in (f.parent / f.stem).rglob("*.xml")] if (f.parent / f.stem).is_dir() else [])
    fixes: list[str] = []
    for p in files:
        t = p.read_text(encoding="utf-8-sig", errors="replace")
        for rx, _rep, why in rules:
            for mm in rx.finditer(t):
                fixes.append(f"{p.relative_to(f.parent)}:{t.count(chr(10), 0, mm.start()) + 1}: {why}")
    if not fixes:
        return f, []
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    shutil.copy2(f, work / f.name)
    if (f.parent / f.stem).is_dir():
        shutil.copytree(f.parent / f.stem, work / f.stem)
    for p in [work / f.name] + list((work / f.stem).rglob("*.xml")):
        raw = p.read_bytes()
        bom = raw.startswith(b"\xef\xbb\xbf")
        t = raw.decode("utf-8-sig", errors="replace")
        new = t
        for rx, rep, _why in rules:
            new = rx.sub(rep, new)
        if new != t:
            p.write_bytes((b"\xef\xbb\xbf" if bom else b"") + new.encode("utf-8"))
    return work / f.name, fixes


def _epf_why(job: dict, src: Path) -> None:
    refs = _epf_explain(src, job.get("log", ""))
    if refs:
        job["likely_cause"] = refs
        job["likely_cause_note"] = ("Платформа не прочитала вихідні файли. Найімовірніше, через ці посилання: у тимчасовій "
                                    "базі їх немає. Приберіть їх з форми або замініть (наприклад, картинку — вбудованою).")


# Обʼєкти конфігурації, яких тимчасова база-заглушка не створює: якщо форма посилається на них, платформа не
# читає Form.xml і пише лише «Исключение XDTO». Спільні картинки заглушка робить завдяки виправленню Мосту.
STUB_MISSING_RX = re.compile(r"\b(StyleItem|Style|CommonTemplate|CommonForm|CommonCommand|CommandGroup|"
                             r"CommonAttribute|SessionParameter|FunctionalOption)\.([^\W\d][\w]*)")
SOURCE_REJECT_RX = re.compile(r"XDTO|не приняла исходники|failed to create stub", re.I)


def _epf_explain(src: Path, log: str) -> list[str]:
    """Після «платформа не приняла исходники»: назвати посилання форм на обʼєкти, яких немає в заглушці."""
    if not SOURCE_REJECT_RX.search(log or ""):
        return []
    root = src.parent / src.stem
    found: dict[str, set] = {}
    for p in [src] + (list(root.rglob("*.xml")) if root.is_dir() else []):
        try:
            text = p.read_text(encoding="utf-8-sig", errors="replace")
        except OSError:
            continue
        for m in STUB_MISSING_RX.finditer(text):
            found.setdefault(f"{m.group(1)}.{m.group(2)}", set()).add(str(p.relative_to(src.parent)))
    out = [f"{ref} (у {', '.join(sorted(files)[:3])}): тимчасова база для збирання такого обʼєкта не створює"
           for ref, files in sorted(found.items())]
    cp = re.search(r"CommonPicture\.([^\W\d]\w*)", log or "")
    if cp:
        out.append(f"CommonPicture.{cp.group(1)}: перевірте Пульт → «Налаштування» → «Стан системи» → «Виправлення Мосту для скілів 1С»")
    return out[:20]


@mcp.tool()
async def epf_build(base: str, src: str, epf: str = "", check: bool | str = True, wait: int = 180) -> dict:
    """Зібрати зовнішню обробку чи звіт з XML у файл у <project_dir>\\epf (звідти її бере enterprise_run).
    src: кореневий XML або каталог з ним (наприклад «src\\epf\\МояОбробка»); повним шляхом — також із проєкту іншої
    бази з list_bases або з тимчасового каталогу. epf: імʼя файлу (за замовчуванням
    <Імʼя>.epf). check: перед збиранням синтакс-контроль модулів у режимі бази (звичайний / керований застосунок),
    з загальними модулями з src\\cf, якщо вони вивантажені. З помилками файл не створюється. check="only" — лише
    перевірити, файл не створювати.
    База користувача не відкривається. Стан тривалого збирання: designer_status(job)."""
    try:
        v, db, logs, v8 = _epf_ctx(base)
        f = _epf_src(v, src)
        kind_ext = ".erf" if "ExternalReport" in f.read_text(encoding="utf-8-sig", errors="replace")[:3000] else ".epf"
        only = check == "only"
        if check not in (True, False, "only"):
            raise BridgeError('check: true | false | "only"')
        name = epf or (f.stem + kind_ext)
        out = logs / f"check-{_stamp()}.epf" if only else _in_project(v, str(Path("epf") / name), "файл обробки")
        out.parent.mkdir(parents=True, exist_ok=True)
        build_src, fixes = _epf_prepare(f, logs / f"epf-src-{_stamp()}")
        extra = {"src": str(f), **({} if only else {"epf": str(out)})}
        if fixes:
            extra["fixed_in_build"] = fixes[:30]
            extra["fixed_note"] = ("Ці місця виправлено лише в копії для збирання; ваші файли не змінено. "
                                   "Перенесіть виправлення у вихідні XML, щоб надалі не залежати від цього.")
        def done(j):
            if only:
                out.unlink(missing_ok=True)
            if j["state"] == "done" and out.exists():
                j["sha256"] = bc.file_sha256(out)
            elif j["state"] == "error":
                _epf_why(j, f)

        job = _epf_job(base, "epf_check" if only else "epf_build", _epf_build_cmd(v, v8, build_src, out, bool(check)), logs, extra, done=done)
        return await _designer_wait(job, wait)
    except Exception as e:  # noqa: BLE001
        return _err(e)


# ───────────────────────────── запуск обробки в клієнті 1С ─────────────────────────────
# Для того, що можна зробити лише на клієнті з файлами (Конвертація даних, вивантаження правил тощо).
# Код тут не перевіряється й не відкочується: захист — копія, обробка лише з <project_dir>\epf,
# людина бачить хеш обробки й параметр і дозволяє запуск у Пульті, усе пишеться в журнал.

RUN_MODES = {"ordinary": "/RunModeOrdinaryApplication", "managed": "/RunModeManagedApplication"}
EPF_PARAM_LIMIT = 2000
EPF_REQUEST_TTL = 30 * 60
# Захист від небезпечних дій 1С показує це вікно перед відкриттям зовнішньої обробки. Міст його не вимикає.
UNSAFE_WARNING_HINT = ("Перед відкриттям обробки 1С показує «Попередження безпеки» («Дозволити відкривати цей файл?») "
                       "і чекає, доки людина натисне «Так» у вікні 1С. Попросіть користувача натиснути. Щоб вікно не "
                       "зʼявлялося, адміністратор копії може вимкнути для користувача 1С захист від небезпечних дій "
                       "(Адміністрування → Користувачі) — це рішення людини, не асистента.")


def _epf_file(v: dict, epf: str, kinds: tuple[str, ...] = (".epf",)) -> tuple[Path, str]:
    """Обробка лише з <project_dir>\\epf (без виходу за межі через «..» чи посилання). Повертає (файл, відносний шлях)."""
    if not v.get("project_dir"):
        raise BridgeError("не задано робочу папку проєкту бази (Пульт → база → Розробка)")
    root = Path(v["project_dir"]) / "epf"
    if not root.is_dir():
        raise BridgeError(f"немає каталогу обробок {root}. Покладіть обробку туди")
    f = Path(epf)
    f = f if f.is_absolute() else root / f
    real, real_root = Path(os.path.realpath(f)), Path(os.path.realpath(root))
    if not real.is_relative_to(real_root):
        raise BridgeError(f"обробку можна запускати лише з {root}, а не з {f}")
    if real.suffix.lower() not in kinds:
        raise BridgeError(f"тут потрібен файл {' або '.join(kinds)}")
    if not real.is_file():
        raise BridgeError(f"немає файлу {real}")
    return real, str(real.relative_to(real_root))


def _check_epf_param(param: str) -> str:
    param = str(param or "")
    if len(param) > EPF_PARAM_LIMIT:
        raise BridgeError(f"параметр довший за {EPF_PARAM_LIMIT} символів. Великі дані покладіть у файл у каталозі обміну")
    if re.search(r'["\x00-\x1f]', param):
        raise BridgeError("у параметрі не можна використовувати лапки \" і керівні символи (перевід рядка тощо)")
    return param


def _dir_state(d: Path, limit: int = 20000) -> dict[str, tuple[int, int]]:
    out: dict[str, tuple[int, int]] = {}
    for root, _dirs, files in os.walk(d):
        for name in files:
            f = Path(root) / name
            try:
                st = f.stat()
            except OSError:
                continue
            out[str(f.relative_to(d))] = (st.st_mtime_ns, st.st_size)
            if len(out) >= limit:
                return out
    return out


def _enterprise_cmd(db: dict, epf: Path, cparam: str, mode: str, out_log: Path) -> str:
    """Командний рядок рядком: значення /C беремо в лапки самі (лапок у ньому немає), решту — як завжди."""
    import subprocess
    conn = ["/S", f'{db["server"]}\\{db["ref"]}'] if db.get("type") == "server" else ["/F", db["path"]]
    auth = (["/N", db["user"]] if db.get("user") else []) + (["/P", db["password"]] if db.get("password") else [])
    head = subprocess.list2cmdline([db["exe"], "ENTERPRISE", *conn, *auth, RUN_MODES[mode], "/Execute", str(epf)])
    tail = subprocess.list2cmdline(["/Out", str(out_log), "/DisableStartupDialogs", "/DisableStartupMessages",
                                    "/AllowExecuteScheduledJobs", "-Off"])  # файлова копія не запустить обміни й розсилки
    return f'{head} /C "{cparam}" {tail}'


def _kill_tree(pid: int) -> None:
    """Завершити лише запущений Мостом процес і його дочірні — інші вікна 1С не чіпаємо."""
    bc.kill_tree(pid)


START_STUCK_MIN = 120  # не раніше: 1С із великою конфігурацією стартує хвилину й більше


def _enterprise_start(base: str, db: dict, logs: Path, run: dict, timeout: int, approval: str,
                      start_timeout: int = 0) -> dict:
    import subprocess
    _ensure_idle(base)
    jid = f"enterprise-{base}-{_stamp()}"
    log, out_log = logs / f"{jid}.log", logs / f"{jid}.platform.log"
    xdir = Path(run["exchange_dir"])
    xdir.mkdir(parents=True, exist_ok=True)
    job = {"job": jid, "base": base, "kind": "enterprise", "state": "running",
           "started": dt.datetime.now().isoformat(timespec="seconds"), "epf": run["epf"], "sha256": run["sha256"],
           "param": run["param"], "mode": run["run_mode"], "exchange_dir": str(xdir), "log_file": str(log),
           "timeout": timeout}
    _jobs[jid] = job
    cparam = f"BAS|{log}|{xdir}|{run['param']}"
    cmd = _enterprise_cmd(db, Path(run["epf_path"]), cparam, run["run_mode"], out_log)
    secret = db.get("password") or ""
    before = _dir_state(xdir)
    audit({"tool": "enterprise_run", "base": base, "job": jid, "epf": run["epf"], "sha256": run["sha256"],
           "param": run["param"], "exchange_dir": str(xdir), "mode": run["run_mode"], "approval": approval})

    def tail(f: Path, n: int) -> str:
        text = _read_log(f)
        return (text.replace(secret, "***") if secret else text)[-n:]

    def head_tail(f: Path, n: int = 3000, head_lines: int = 20) -> dict:
        """Короткий журнал — повністю; довгий — перші рядки (там зазвичай підсумок і лічильники) і кінець
        цілими рядками."""
        text = _read_log(f)
        text = text.replace(secret, "***") if secret else text
        if len(text) <= n:
            return {"log": text}
        lines = text.splitlines()
        end = text[-n:].split("\n", 1)[-1]
        return {"log_head": "\n".join(lines[:head_lines])[:3000], "log_tail": end,
                "log_truncated": f"журнал довгий ({len(lines)} рядків): показано початок і кінець, повний — у log_file"}

    def log_empty() -> bool:
        try:
            return not log.exists() or log.stat().st_size == 0
        except OSError:
            return True

    def attempt(limit: int) -> tuple[str, int | None, float]:
        """Один запуск 1С. Стан: done | error | timeout | stuck (лог порожній довше limit секунд)."""
        t0, code, state = time.time(), None, "error"
        for f in (log, out_log):  # порожній лог має означати саме цей запуск
            try:
                f.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                    creationflags=0x08000000)
            job["pid"] = proc.pid
            while True:
                try:
                    code = proc.wait(timeout=2)
                    state = "done" if code == 0 else "error"
                    break
                except subprocess.TimeoutExpired:
                    pass
                spent = time.time() - t0
                if spent > timeout or (limit and spent > limit and log_empty()):
                    _kill_tree(proc.pid)
                    try:
                        code = proc.wait(timeout=30)
                    except subprocess.TimeoutExpired:
                        code = None
                    state = "timeout" if spent > timeout else "stuck"
                    break
        except Exception as e:  # noqa: BLE001
            job["error"] = str(e).replace(secret, "***") if secret else str(e)
        finally:
            job.pop("pid", None)
        return state, code, time.time() - t0

    def run_it():
        t0 = time.time()
        key = f"{base}|enterprise|{run['epf']}"
        typical = _typical(logs, key).get("seconds")
        limit = start_timeout or (max(START_STUCK_MIN, 4 * typical) if typical else 0)
        job["start_timeout"] = limit or "немає (ще не відомо, скільки триває ця обробка)"
        for n in (1, 2):
            state, code, spent = attempt(limit)
            crashed = code in ACCESS_VIOLATION and spent < 60 and log_empty()
            if n == 1 and (crashed or state == "stuck"):
                job.setdefault("retried", []).append(
                    "1С впала на старті (код 0xC0000005, лог порожній)" if crashed else
                    f"лог обробки лишався порожнім {round(spent)} с, Міст завершив свій процес 1С")
                job["retried"][-1] += ", запуск повторено"
                time.sleep(5)
                continue
            break
        if state == "done":
            _remember_run(logs, key, spent, 0)
        elif state == "stuck":
            state = "start_timeout"
            job["hint"] = (f"Двічі поспіль лог обробки лишався порожнім понад {limit} с. Якщо 1С показала "
                           "«Попередження безпеки», «Так» натискає людина. Інакше перевірте, що обробка першим "
                           "кроком пише рядок у лог (шаблон у скілі bas-change), і повторіть виклик.")
        elif code in ACCESS_VIOLATION:
            job["hint"] = "1С двічі поспіль впала на старті (0xC0000005). Зачекайте хвилину й повторіть виклик."
        after = _dir_state(xdir)
        changed = sorted(k for k, v in after.items() if before.get(k) != v)
        job.update(exit_code=code, **head_tail(log), platform_log=tail(out_log, 1500),
                   files=changed[:200], files_more=max(0, len(changed) - 200), seconds=round(time.time() - t0))
        if state == "timeout":
            job["hint"] = (f"1С не завершилася за {timeout} с, Міст завершив лише свій процес. Обробка має сама викликати "
                           "ЗавершитьРаботуСистемы(Ложь). Якщо лог порожній, 1С, найімовірніше, чекала на діалог: "
                           + UNSAFE_WARNING_HINT)
        job.pop("pid", None)
        job["state"] = state
        audit({"tool": "enterprise_run_done", "base": base, "job": jid, "epf": run["epf"], "sha256": run["sha256"],
               "result": state, "exit_code": code, "seconds": job["seconds"], "files": len(changed)})

    threading.Thread(target=run_it, daemon=True).start()
    return job


def _ask_epf_approval(base: str, run: dict) -> tuple[str, bool]:
    with bc.locked():
        cfg, path, reg = _settings_ctx()
        known = {r["id"] for r in bc.load_requests(cfg, path)}
        req = bc.add_epf_request(cfg, path, reg, base, run)
        return req["id"], req["id"] not in known


@mcp.tool()
async def enterprise_run(base: str, epf: str, param: str = "", mode: str = "auto", timeout: int = 600,
                         start_timeout: int = 0, wait: int = 100) -> dict:
    """Запустити зовнішню обробку в клієнті 1С:Підприємство на КОПІЇ (1cv8 ENTERPRISE /Execute). Для дій, які
    можливі лише на клієнті й з файлами: Конвертація даних 2.1, вивантаження/завантаження правил обміну тощо.
    Для зміни даних кодом використовуйте preview_code/apply_code, а не цей інструмент.
    Умови: у базі run_epf = each або allowed і заданий exchange_dir (обидва вмикає лише людина в Пульті;
    settings_base лише створить запит). Обробка лише з <project_dir>\\epf.
    run_epf = free: без підтверджень (людина ввімкнула це для копії в Пульті).
    run_epf = each: перед КОЖНИМ запуском людина бачить у Пульті базу, обробку з SHA-256 і параметр і натискає
    «Дозволити». allowed: повторне підтвердження потрібне, лише якщо змінився файл обробки (хеш).
    Якщо у відповіді needs_approval, попросіть користувача дозволити запуск у Пульті й викличте enterprise_run
    ще раз з тими самими аргументами.
    epf: шлях відносно <project_dir>\\epf. param: рядок для обробки (без лапок і переводів рядка, до 2000 символів).
    Обробка отримує ПараметрЗапуска = "BAS|<лог-файл>|<каталог обміну>|<param>": пише результат і помилки в лог-файл
    і САМА завершує 1С (ЗавершитьРаботуСистемы(Ложь)). Шаблон — у скілі bas-change.
    mode: auto (за основним режимом бази) | ordinary | managed. timeout: секунд до примусового завершення
    (Міст завершує лише свій процес). wait: скільки секунд чекати дозволу й результату (далі designer_status).
    Зависання на старті: якщо лог обробки лишається порожнім довше start_timeout секунд (за замовчуванням 4× від
    звичного часу цієї обробки, не менше 120 с; для нової обробки — вимкнено), Міст завершує свій процес 1С і один
    раз повторює запуск. Так само один раз повторює, якщо 1С впала на старті (0xC0000005). Повтори — у полі retried,
    а двічі порожній лог дає state = "start_timeout". Тому обробка має ПЕРШИМ кроком записати рядок у лог (шаблон).
    Повертає state, exit_code, лог обробки (log; якщо він довгий — log_head з першими рядками, log_tail з кінцем
    і log_truncated, повний файл у log_file), хвіст журналу платформи (platform_log), files — нові й змінені файли
    в каталозі обміну. Пароль бази Міст підставляє сам: не просіть його.
    1С може спершу показати «Попередження безпеки» для зовнішньої обробки: «Так» натискає людина у вікні 1С."""
    try:
        v, db, logs = _designer_ctx(base, "none")
        level = db.get("run_epf", "off")
        if level not in ("each", "allowed", "free"):
            raise BridgeError(f"для бази '{base}' запуск обробок вимкнено (run_epf = off). Увімкнути може лише людина: "
                              f"settings_base(\"{base}\", fields={{\"run_epf\": \"each\"}}) створить запит у Пульті")
        if not db.get("exchange_dir"):
            raise BridgeError(f"для бази '{base}' не задано каталог обміну (exchange_dir). Його задає людина в Пульті: "
                              "база → Налаштувати → Доступ")
        if mode not in ("auto", *RUN_MODES):
            raise BridgeError("mode: auto | ordinary | managed")
        timeout = max(10, min(int(timeout), 4 * 3600))
        param = _check_epf_param(param)
        f, rel = _epf_file(v, epf)
        sha = await asyncio.to_thread(bc.file_sha256, f)
        _ensure_idle(base)
        if mode == "auto":
            kind = await _run(_forms_kind, base, db, v)
            mode = "ordinary" if kind == "звичайні" else "managed"
        run = {"epf": rel, "epf_path": str(f), "sha256": sha, "param": param, "exchange_dir": str(Path(db["exchange_dir"])),
               "run_mode": mode,
               "expires": dt.datetime.fromtimestamp(time.time() + EPF_REQUEST_TTL).isoformat(timespec="seconds")}
        cfg, path, reg = await asyncio.to_thread(_settings_ctx)
        approval = (level if level == "free" else
                    "allowed" if await asyncio.to_thread(bc.epf_trusted, cfg, reg, base, rel, sha) else "")
        end = time.monotonic() + max(0, min(int(wait), 600))
        if not approval:
            rid, created = await asyncio.to_thread(_ask_epf_approval, base, run)
            if created:
                _open_panel("requests")
            state, reason = await asyncio.to_thread(bc.epf_request_state, rid)
            while state == "pending" and time.monotonic() < end:
                await asyncio.sleep(1)
                state, reason = await asyncio.to_thread(bc.epf_request_state, rid)
            if state == "pending":
                audit({"tool": "enterprise_run", "base": base, "epf": rel, "sha256": sha, "param": param,
                       "request": rid, "waiting": True})
                return {"needs_approval": True, "request": rid, "epf": rel, "sha256": sha,
                        "message": "Запуск ще не дозволено: чекаємо рішення людини в Пульті → «Запити асистента». "
                                   "Після дозволу викличте enterprise_run ще раз з тими самими аргументами."}
            if state != "approved":
                raise BridgeError(("людина відхилила цей запуск у Пульті. Не просіть знову без прохання користувача"
                                   if state == "rejected" else "запит на запуск уже не чинний" + (f": {reason}" if reason else ""))
                                  + ". Нічого не запущено")
            # за час очікування налаштування чи файл могли змінитися
            v, db, logs = _designer_ctx(base, "none")
            if db.get("run_epf", "off") not in ("each", "allowed", "free") or str(Path(db.get("exchange_dir") or "")) != run["exchange_dir"]:
                raise BridgeError("налаштування запуску обробок змінилися, тому нічого не запущено. Повторіть виклик")
            if await asyncio.to_thread(bc.file_sha256, f) != sha:
                raise BridgeError("файл обробки змінився після дозволу, тому нічого не запущено. Повторіть виклик")
            await asyncio.to_thread(bc.consume_epf_request, rid, base, rel, sha, param)
            approval = f"request {rid}"
        start_timeout = max(0, min(int(start_timeout), timeout))
        if 0 < start_timeout < 30:
            raise BridgeError("start_timeout: щонайменше 30 с (1С стартує не миттєво) або 0 — за звичним часом обробки")
        job = _enterprise_start(base, db, logs, run, timeout, approval, start_timeout)
        return await _designer_wait(job, max(1, int(end - time.monotonic())))
    except Exception as e:  # noqa: BLE001
        audit({"tool": "enterprise_run", "base": base, "epf": epf, "param": str(param)[:500], "error": str(e)})
        return _err(e)


# ───────────────────────────── пробне проведення документів ─────────────────────────────

POST_EPF = Path(__file__).parent / "epf" / "build" / "BASPostTest.epf"
POST_EPF_REL = "_bas/BASPostTest.epf"  # копія в <project_dir>\epf: запуск іде тим самим шляхом, що й enterprise_run
POST_LIMIT, POST_COM_LIMIT = 500, 100
DOC_ID = re.compile(r"^(?:(?:Документ|Document)\.)?([A-Za-zА-Яа-яЁёІіЇїЄєҐґ_][\wЁёІіЇїЄєҐґ]*)\s*[:|]\s*"
                    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$")
POST_COM_CODE = """Ссылка = Документы[Параметры.Вид].ПолучитьСсылку(Новый УникальныйИдентификатор(Параметры.Ид));
Объект = Ссылка.ПолучитьОбъект();
Если Объект = Неопределено Тогда
	ВызватьИсключение "документа не знайдено";
КонецЕсли;
Если Объект.Метаданные().Проведение = Метаданные.СвойстваОбъектов.Проведение.Запретить Тогда
	Результат = "SKIP|" + Строка(Ссылка) + "|проведення заборонене в метаданих документа";
ИначеЕсли Объект.ПометкаУдаления Тогда
	Результат = "SKIP|" + Строка(Ссылка) + "|документ помічений на вилучення";
Иначе
	Объект.Записать(РежимЗаписиДокумента.Проведение);
	Результат = Строка(Ссылка);
КонецЕсли;"""
# повідомлення конфігурації, що проведення цього документа вимкнене навмисно, — це не помилка
POST_DISABLED = re.compile(r"проведени\w*(\s+\w+){0,2}\s+(отключ|запрещ|не\s+предусмотр|не\s+выполня)|"
                           r"проведення(\s+\w+){0,2}\s+(вимкнен|відключен|заборон|не\s+передбач)|"
                           r"(не\s+проводится|не\s+проводиться)", re.I)


def _post_list(documents: list[str] | None) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    bad = []
    for d in documents or []:
        m = DOC_ID.match(str(d).strip())
        if m:
            out.append((m.group(1), m.group(2).lower()))
        elif str(d).strip():
            bad.append(str(d))
    if bad:
        raise BridgeError(f"documents: формат «Документ.Имя:УникальныйИдентификатор», а не {bad[:5]}. "
                          "Або передайте query, що вибирає посилання на документи")
    return list(dict.fromkeys(out))


def _post_refs(base: str, db: dict, query: str, params: dict, limit: int) -> list[tuple[str, str]]:
    """Посилання з першого поля запиту → (вид документа, УникальныйИдентификатор)."""
    c = _ctx(base, db)
    q = c.NewObject("Запрос", query)
    for k, v in (params or {}).items():
        q.УстановитьПараметр(k, _param(c, v))
    sel = q.Выполнить().Выбрать()
    out, docs = [], c.Метаданные.Документы
    while sel.Следующий() and len(out) < limit + 1:
        ref = sel.Получить(0)
        try:
            md = ref.Метаданные()
            ok = docs.Содержит(md)
        except Exception:  # noqa: BLE001
            ok = False
        if not ok:
            raise BridgeError("перше поле запиту має бути посиланням на документ (напр. ВЫБРАТЬ Д.Ссылка ИЗ Документ.Х КАК Д)")
        out.append((md.Имя, c.String(ref.УникальныйИдентификатор()).lower()))
    return out


async def _post_code(base: str, db: dict, v: dict, code: str, params: dict | None, via: str) -> tuple[str, str]:
    """post_test(code=…): перевірити код так само, як у preview_code, і підготувати параметри для клієнта 1С."""
    allowed_base(base, "data")
    if not _full_access(db):
        raise BridgeError("code дозволено лише для копій з повним доступом (access=data, confirm=none, run_epf=free): "
                          "його вмикає людина в Пульті. Без нього — preview_code")
    if via == "com":
        raise BridgeError("code через COM — це preview_code")
    if await _run(_forms_kind, base, db, v) != "звичайні":
        raise BridgeError("у базі керовані форми: повідомлення проведення показує preview_code, code тут не потрібен")
    try:
        code = guard.normalize_code(code)
    except ValueError as e:
        raise BridgeError(str(e)) from None
    bad = guard.check_code(code)
    if bad:
        raise BridgeError(guard.explain(bad))
    params = check_params(params)
    return code, await _run(_serialized, base, db, params) if params else ""


def _serialized(base: str, db: dict, params: dict) -> str:
    c = _ctx(base, db)
    return str(c.ЗначениеВСтрокуВнутр(_to_1c(c, params)))


def _post_com(base: str, db: dict, docs: list[tuple[str, str]]) -> dict:
    """Кожен документ — окремий пробний запуск обробки-виконавця: транзакцію Міст завжди відкочує."""
    results, changed = [], False
    for kind, uid in docs:
        r = _exec(base, db, POST_COM_CODE, True, {"Вид": kind, "Ид": uid})
        changed = changed or bool(r.get("data_may_have_changed"))
        if r["success"] and r["result"].startswith("SKIP|"):
            _, pres, why = (r["result"].split("|", 2) + ["", ""])[:3]
            results.append({"doc": f"{kind}|{uid}", "status": "SKIP", "ok": False, "presentation": pres, "error": why})
            continue
        text = (r["error"] if not r["success"] else "") + (
            (" повідомлення: " + r["messages"].strip().replace("\n", " / ")) if r["messages"].strip() else "")
        results.append({"doc": f"{kind}|{uid}", "status": "OK" if r["success"] else "ERROR", "ok": r["success"],
                        "presentation": r["result"] if r["success"] else "", "error": text.strip()[:1500]})
    out = _post_summary(results)
    if changed:
        out["data_may_have_changed"] = True
        out["warning"] = "Код проведення завершив транзакцію зсередини: дані могли змінитися. Негайно повідомте користувача."
    return out


def _post_summary(results: list[dict]) -> dict:
    """Помилки окремо від документів, що не проводяться за задумом: інакше справжню проблему не видно."""
    for r in results:
        if r.get("status") == "ERROR" and POST_DISABLED.search(r.get("error") or ""):
            r["status"] = "SKIP"
    skipped = [r for r in results if r.get("status") == "SKIP"]
    errors = [r for r in results if not r["ok"] and r.get("status") != "SKIP"]
    clean = lambda rs: [{k: v for k, v in r.items() if k not in ("ok", "status")} for r in rs]  # noqa: E731
    out = {"total": len(results), "ok": sum(1 for r in results if r["ok"]), "errors_count": len(errors),
           "errors": clean(errors[:50])}
    if len(errors) > 50:
        out["errors_more"] = len(errors) - 50
    if skipped:
        out["skipped_count"] = len(skipped)
        out["skipped"] = clean(skipped[:20])
        out["skipped_note"] = "не проводяться за задумом (заборонено в метаданих, помічені на вилучення або так каже конфігурація): це не помилки"
    with_msgs = [r for r in results if r["ok"] and r.get("error")]
    if with_msgs:
        out["ok_with_messages"] = clean(with_msgs[:20])
    return out


def _platform_messages(text: str) -> dict[int, list[str]]:
    """Журнал платформи (/Out) → повідомлення по документах між мітками «BAS-DOC N». У звичайному застосунку
    справжня причина («Не заполнено значение реквизита…») буває лише тут."""
    out: dict[int, list[str]] = {}
    cur = 0
    for ln in text.splitlines():
        m = re.search(r"BAS-DOC(?:\s+(\d+)|-END)", ln)
        if m:
            cur = int(m.group(1)) if m.group(1) else 0
            continue
        if cur and ln.strip():
            out.setdefault(cur, []).append(ln.strip()[:500])
    return out


def _post_parse(text: str, platform: str = "") -> list[dict]:
    msgs = _platform_messages(platform)
    results = []
    for ln in text.splitlines():
        parts = ln.split("\t")
        if len(parts) >= 3 and parts[1] in ("OK", "ERROR", "SKIP") and parts[0].isdigit():
            err = parts[4] if len(parts) > 4 else ""
            extra = [m for m in msgs.get(int(parts[0]), []) if m not in err]
            if extra:
                err = (err + " | повідомлення 1С: " + " / ".join(extra[:10])).strip(" |")
            results.append({"doc": parts[2], "status": parts[1], "ok": parts[1] == "OK",
                            "presentation": parts[3] if len(parts) > 3 else "", "error": err[:2000]})
    return results


def _post_view(job: dict, res: dict) -> dict:
    """Запуск у клієнті: замість сирого логу — підсумок по документах."""
    if job["state"] == "running":
        return res
    text = _read_log(Path(job["log_file"]))
    platform = _read_log(Path(job["log_file"][:-4] + ".platform.log"))
    results = _post_parse(text, platform)
    for k in ("log", "log_head", "log_tail", "log_truncated", "files", "files_more", "platform_log"):
        res.pop(k, None)
    if job.get("post_code"):
        for f in job.get("post_files", []):
            Path(f).unlink(missing_ok=True)
        r = results[0] if results else {"ok": False, "presentation": "", "error": "код не виконано: " + text.strip()[-500:]}
        res.update(via="client", success=r["ok"], result=r["presentation"], error="" if r["ok"] else r["error"])
        if r["ok"] and r["error"]:
            res["messages"] = r["error"]
        if "BAS-TX" in r["error"]:
            res["data_may_have_changed"] = True
            res["warning"] = "Код завершив транзакцію зсередини: дані могли змінитися. Негайно повідомте користувача."
        else:
            res["rolled_back"] = "код виконано в транзакції, яку обробка відмінила: дані не змінено"
        return res
    res.update(via="client", **_post_summary(results))
    if job["state"] == "done" and len(results) < job.get("post_count", 0):
        res["warning"] = (f"оброблено {len(results)} з {job['post_count']} документів: обробка зупинилася раніше. "
                          f"Останні рядки логу: {text.strip().splitlines()[-3:]}")
    res["rolled_back"] = "кожен документ проведено в окремій транзакції, яку обробка відмінила: дані не змінено"
    return res


@mcp.tool()
async def post_test(base: str, documents: list[str] | None = None, query: str = "", params: dict | None = None,
                    via: str = "auto", timeout: int = 1800, start_timeout: int = 0, wait: int = 300,
                    code: str = "") -> dict:
    """ПРОБНЕ проведення документів на копії: кожен документ проводиться в окремій транзакції, яку завжди
    відкочують, і повертаються помилки проведення й повідомлення. Дані не змінюються.
    documents: ["Документ.РеализацияТоваровУслуг:<УникальныйИдентификатор>", …] або query — запит, перше поле
    якого посилання на документи (з params). Не більше 500 (через COM — 100).
    via: auto | com | client. com — через COM (обробка-виконавець, як preview_code; потрібен access = "data").
    client — у клієнті 1С звичайного застосунку власною обробкою Мосту (запуск як enterprise_run: потрібні run_epf
    і exchange_dir, підтвердження — як для інших обробок). auto: звичайні форми → client (через COM код проведення
    таких конфігурацій часто падає з «Неприпустимий стан об'єкта»), керовані → com.
    code (замість documents і query) — для документа, якого в базі ще немає: код 1С, що створює його й проводить
    (той самий, що в preview_code; params → Параметры, Результат). Виконується в клієнті 1С звичайного застосунку й
    відкочується, а повідомлення конфігурації про причину відмови видно у відповіді (через COM їх не видно). Лише для
    копій з повним доступом (access=data, confirm=none, run_epf=free); для керованих форм вистачає preview_code.
    Відповідь: total, ok, errors_count, errors [{doc, presentation, error}] — у error і повідомлення 1С цього
    документа; skipped_count і skipped — документи, що не проводяться за задумом (проведення заборонене в
    метаданих, помічені на вилучення, або конфігурація так повідомляє): це не помилки; ok_with_messages. Для client, поки
    триває, — job: стан через designer_status(job, wait=600), там і підсумок."""
    try:
        if via not in ("auto", "com", "client"):
            raise BridgeError("via: auto | com | client")
        if [bool(documents), bool(query.strip()), bool(code.strip())].count(True) != 1:
            raise BridgeError("вкажіть щось одне: documents, query або code")
        v, db, logs = _designer_ctx(base, "none")
        extra = ""
        if code.strip():
            code, extra = await _post_code(base, db, v, code, params, via)
            via, docs = "client", [("код", "")]
        elif query.strip():
            params = check_params(params)
            docs = await _run(_post_refs, base, db, query, params, POST_LIMIT)
        else:
            docs = _post_list(documents)
        if not docs:
            return {"total": 0, "ok": 0, "errors_count": 0, "errors": [], "note": "документів немає"}
        if len(docs) > POST_LIMIT:
            raise BridgeError(f"забагато документів (понад {POST_LIMIT}): розбийте на частини")
        if via == "auto":
            via = "client" if await _run(_forms_kind, base, db, v) == "звичайні" else "com"
        if via == "com":
            _, db = allowed_base(base, "data")
            if len(docs) > POST_COM_LIMIT:
                raise BridgeError(f"через COM не більше {POST_COM_LIMIT} документів за виклик: розбийте на частини "
                                  "або via=\"client\"")
            res = await _run(_post_com, base, db, docs)
            res["via"] = "com"
            res["rolled_back"] = "кожен документ — окремий пробний запуск, транзакцію Міст відкотив: дані не змінено"
            audit({"tool": "post_test", "base": base, "via": "com", "total": res["total"], "errors": res["errors_count"]})
            return res
        # у клієнті: власна обробка Мосту, скопійована в <project_dir>\epf\_bas (звідти й лише звідти бере enterprise_run)
        if not POST_EPF.exists():
            raise BridgeError(f"немає {POST_EPF}. Зберіть bridge/epf/src/BASPostTest.xml")
        if not v.get("project_dir"):
            raise BridgeError("не задано робочу папку проєкту бази (Пульт → база → Розробка)")
        if not db.get("exchange_dir"):
            raise BridgeError(f"для бази '{base}' не задано каталог обміну (exchange_dir): його задає людина в Пульті")
        dst = Path(v["project_dir"]) / "epf" / POST_EPF_REL
        if not dst.exists() or dst.read_bytes() != POST_EPF.read_bytes():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(POST_EPF, dst)
        import hashlib  # імʼя за вмістом: повторний виклик після дозволу в Пульті — той самий параметр запуску
        listing = "#КОД\n" + code if code else "\n".join(f"{k}|{u}" for k, u in docs)
        name = f"post-test-{hashlib.sha1((listing + extra).encode('utf-8')).hexdigest()[:12]}.txt"
        xdir = Path(db["exchange_dir"])
        xdir.mkdir(parents=True, exist_ok=True)
        (xdir / name).write_text(listing, encoding="utf-8-sig")
        if extra:
            (xdir / (name + ".params")).write_text(extra, encoding="utf-8-sig", newline="")
        res = await enterprise_run(base, POST_EPF_REL, name, mode="ordinary", timeout=timeout,
                                   start_timeout=start_timeout, wait=wait)
        j = _jobs.get(res.get("job", ""))
        if not j:
            return res  # потрібне підтвердження в Пульті або помилка — як у enterprise_run
        j.update(post_test=True, post_count=len(docs), post_code=bool(code),
                 post_files=[str(xdir / name), str(xdir / (name + ".params"))] if code else [])
        audit({"tool": "post_test", "base": base, "via": "client", "job": j["job"], "total": len(docs),
               **({"code": _shown_code(code, params or {})[:20000]} if code else {})})
        out = _post_view(j, res)
        if out["state"] == "running":
            out["hint"] = f"Проведення ще триває: designer_status(\"{j['job']}\", wait=600) поверне підсумок."
        return out
    except Exception as e:  # noqa: BLE001
        return _err(e)


FORM_EPF = Path(__file__).parent / "epf" / "build" / "BASFormCheck.epf"
FORM_EPF_REL = "_bas/BASFormCheck.epf"


def _form_view(job: dict, res: dict) -> dict:
    """Лог BASFormCheck → налаштування форми за розділами."""
    if job["state"] == "running":
        return res
    for f in job.get("post_files", []):
        Path(f).unlink(missing_ok=True)
    text = _read_log(Path(job["log_file"]))
    for k in ("log", "log_head", "log_tail", "log_truncated", "files", "files_more"):
        res.pop(k, None)
    sections: dict[str, list] = {}
    success, error = False, ""
    for ln in text.splitlines():
        x = ln.split("\t")
        if x[0] == "ИТОГ":
            success, error = x[1:2] == ["OK"], " ".join(x[2:])
        elif x[0] == "форма":
            res["form"] = {"name": x[1], "title": x[2] if len(x) > 2 else "", "state": x[3] if len(x) > 3 else ""}
        elif len(x) >= 4:
            sections.setdefault(x[0], []).append(f"{x[1]} = {x[2]}" + (" (вимкнено)" if x[3] == "вимкнено" else ""))
    res.update(success=success, settings=sections)
    if not success:
        res["error"] = error[:3000] or ("1С завершилася, не дійшовши до кінця. Можливо, її тримало вікно: «Попередження "
                                        "безпеки», вибір користувача чи повідомлення під час запуску")
    else:
        res.pop("platform_log", None)
        if not sections:
            res["note"] = ("форма відкрилася, але налаштувань компонування в неї немає: такий звіт збирає запит власним "
                           "кодом, а період і відбори тримає у своїх реквізитах")
    return res


@mcp.tool()
async def form_check(base: str, form: str, params: dict | None = None, report: str = "", timeout: int = 180,
                     wait: int = 150) -> dict:
    """Що стоїть у налаштуваннях звіту після відкриття його ФОРМИ з параметрами: перевірка розшифровок, команд і
    параметрів БСП («Отбор», «КлючВарианта», «СформироватьПриОткрытии») без людини за екраном. Міст запускає клієнт 1С
    копії, власною обробкою відкриває форму, за 2 с читає КомпоновщикНастроек і закриває 1С. Звіт не формується.
    form: "Отчет.ИмяОтчета.Форма" або "Отчет.Имя.Форма.ФормаОтчета"; для зовнішнього звіту report — файл .erf з
    <project_dir>\\epf, а form — імʼя форми (порожньо — основна). params: параметри форми, посилання — {"$ref": …}.
    Відповідь: form (імʼя, заголовок, чи відкрилася) і settings за розділами: параметр, відбір, фіксований відбір,
    користувацький параметр, користувацький відбір. Лише керовані форми й копії з повним доступом (run_epf=free) та
    каталогом обміну. Дані звіту — report_run."""
    try:
        v, db, _logs = _designer_ctx(base, "none")
        allowed_base(base, "data")
        if not _full_access(db):
            raise BridgeError("form_check потребує повного доступу до копії (access=data, confirm=none, run_epf=free): "
                              "його вмикає людина в Пульті")
        if not db.get("exchange_dir"):
            raise BridgeError(f"для бази '{base}' не задано каталог обміну (exchange_dir): його задає людина в Пульті")
        if not FORM_EPF.exists():
            raise BridgeError(f"немає {FORM_EPF}. Зберіть bridge/epf/src/BASFormCheck.xml")
        if not report and not re.fullmatch(r"(Отчет|Обработка|ОбщаяФорма)\.\w+(\.Форма(\.\w+)?)?", form):
            raise BridgeError('form: "Отчет.ИмяОтчета.Форма" або "Отчет.ИмяОтчета.Форма.ІмʼяФорми"')
        if report and form and not form.isidentifier():
            raise BridgeError("для зовнішнього звіту form — лише імʼя форми")
        ext = await asyncio.to_thread(_external_file, base, db, report) if report else None
        if await _run(_forms_kind, base, db, v) != "керовані":
            raise BridgeError("у базі звичайні форми: form_check працює лише з керованими")
        task = await _run(_serialized, base, db, {"Форма": form, "Параметры": check_params(params), "Файл": ext["path"] if ext else ""})
        dst = Path(v["project_dir"]) / "epf" / FORM_EPF_REL
        if not dst.exists() or dst.read_bytes() != FORM_EPF.read_bytes():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(FORM_EPF, dst)
        xdir = Path(db["exchange_dir"])
        xdir.mkdir(parents=True, exist_ok=True)
        f = xdir / f"form-check-{_stamp()}.txt"
        f.write_text(task, encoding="utf-8-sig", newline="")
        res = await enterprise_run(base, FORM_EPF_REL, f.name, mode="managed", timeout=timeout, wait=wait)
        j = _jobs.get(res.get("job", ""))
        if not j:
            f.unlink(missing_ok=True)
            return res
        j.update(form_check=True, post_files=[str(f)])
        return _form_view(j, res)
    except Exception as e:  # noqa: BLE001
        return _err(e)


# ───────────────────────────── тест-ранер YaXUnit ─────────────────────────────

def _python() -> str:
    exe = Path(sys.executable)
    return str(exe.with_name("python.exe") if exe.name.lower() == "pythonw.exe" else exe)


def _testrunner_switch(base: str, on: bool) -> dict:
    """Увімкнути тест-ранер YaXUnit для бази (YAML без пароля, запис у .mcp.json проєктів) або прибрати його з .mcp.json:
    інакше Java-процес стартує з кожною сесією агента, навіть коли тестів ніхто не запускає."""
    import bas_testrunner as tr
    with bc.locked():
        cfg, path, reg = _settings_ctx()
        if on:
            tr.check(cfg, reg, base)
            cfg.setdefault("testrunner", {})["active"] = base
            files = tr.wire(cfg, path, reg, _python())
        else:
            files = tr.unwire(cfg, path, reg)
        bc.save(cfg, path)
    audit({"tool": "testrunner_setup", "base": base, "activate": on})
    if not on:
        return {"testrunner": "вимкнено", "mcp_json": files, "message": "Діє з наступної сесії агента. Повернути: testrunner=true."}
    res = {"testrunner": "увімкнено", "config": tr.write_config(cfg, path, reg, base), "mcp_json": files,
           "message": f"Перезапустіть сесію агента, щоб тест-ранер підхопив базу «{base}»."}
    if not files:
        res["hint"] = ("У відомих .mcp.json немає сервера yaxunit-runner. Додайте його (java -jar mcp-yaxunit-runner-*.jar) у "
                       ".mcp.json проєкту й повторіть виклик.")
    return res


def _testrunner_status() -> dict:
    try:
        import bas_testrunner as tr
        cfg, path, reg = _settings_ctx()
        return tr.status(cfg, path, reg)
    except Exception as e:  # noqa: BLE001
        return {"error": str(e)}


if __name__ == "__main__":
    bc.migrate_passwords_safe()
    _start_sweeper()
    mcp.run()
