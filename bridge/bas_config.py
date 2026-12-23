"""BAS Асистент — спільна логіка налаштувань (Міст, Пульт, інсталятор).

Файли:
  config.json   — профілі баз (доступ, розробка, правила), дозволені сервери, каталог даних;
  bases.json    — реєстр підключень (формат .v8-project.json: шлях/сервер, користувач, пароль, платформа);
  journal/      — журнал дій (РРРР-ММ.jsonl);
  requests.json — запити асистента на розширення прав, які людина підтверджує в Пульті.

Принцип: з чату можна все, що ЗМЕНШУЄ або не змінює права. Усе, що розширює доступ
(позначка «копія», зміна даних, підтвердження «не питати», рівень роботи з конфігурацією, розширення,
новий сервер, інший шлях/сервер бази), стає запитом і застосовується лише після кліку людини в Пульті.
Так агент не може сам собі видати права — навіть якщо дані в базі чи файл «попросять» його про це.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
import subprocess

NO_WINDOW = 0x08000000


def kill_tree(pid: int) -> None:
    """Процес разом із дочірніми: обгортки на кшталт Git\\cmd\\git.exe запускають справжню програму окремим
    процесом, і вбивство лише обгортки лишає її жити (а з нею — відкриті stdout/stderr)."""
    try:
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, stdin=subprocess.DEVNULL,
                       creationflags=NO_WINDOW, timeout=30)
    except Exception:  # noqa: BLE001
        pass


def run_quiet(cmd: list[str], timeout: float, **kw) -> subprocess.CompletedProcess:
    """subprocess.run для Мосту: stdin завжди закритий (інакше дочірній процес успадковує канал MCP, з якого
    Міст читає запити, і Git for Windows висне на ньому до наступного повідомлення), без вікна, за таймаутом
    вбивається все дерево процесів. Текстовий вивід — UTF-8."""
    kw.setdefault("creationflags", NO_WINDOW)
    text = kw.pop("text", True)
    enc = kw.pop("encoding", "utf-8") if text else None
    err = kw.pop("errors", "replace") if text else None
    with subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=text, encoding=enc, errors=err, **kw) as p:
        try:
            out, errs = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_tree(p.pid)
            try:
                p.communicate(timeout=10)
            except subprocess.TimeoutExpired:  # нащадок усе ще тримає канали — не чекаємо його
                pass
            raise subprocess.TimeoutExpired(cmd, timeout) from None
        return subprocess.CompletedProcess(cmd, p.returncode, out, errs)

APP_DIR =Path(os.environ.get("BAS_ASSISTANT_HOME") or Path(os.environ.get("APPDATA", str(Path.home()))) / "BAS-Assistant")
LOCATION_FILE = APP_DIR / "location.json"  # {"config": "<шлях до config.json>"} — де шукати налаштування за замовчуванням
# Сторонні інструменти розробника (cc-1c-skills, BSL Language Server) — окремо від програми й даних
VENDOR_DIR = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "BAS-Assistant" / "vendor"
CC_SKILLS_REPO = "https://github.com/Nikolay-Shirokov/cc-1c-skills"
BSL_LS_RELEASES = "https://api.github.com/repos/1c-syntax/bsl-language-server/releases/latest"


def _first(paths) -> str:
    for p in paths:
        if p and Path(p).exists():
            return str(p)
    return ""


def _glob_last(patterns: list[str]) -> str:
    import glob
    found = []
    for pat in patterns:
        found += glob.glob(pat)
    return sorted(found)[-1] if found else ""


def dev_tools(cfg: dict | None = None) -> dict:
    """Інструменти розробника 1С на цьому компʼютері: скіли cc-1c-skills, Java, BSL Language Server."""
    t = (cfg or {}).get("tools") or {}
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    cc = _first([t.get("cc_skills"), VENDOR_DIR / "cc-1c-skills", r"C:\1C-AI\tools\cc-1c-skills"])
    if cc and not (Path(cc) / ".claude" / "skills").is_dir():
        cc = ""
    java = t.get("java") or ""
    if not java or not Path(java).exists():
        jh = os.environ.get("JAVA_HOME")
        java = _first([VENDOR_DIR / "java" / "bin" / "java.exe", Path(jh) / "bin" / "java.exe" if jh else None]) or _glob_last(
            [rf"{pf}\Eclipse Adoptium\jdk-2*\bin\java.exe", rf"{pf}\Eclipse Adoptium\jre-2*\bin\java.exe",
             rf"{pf}\Java\jdk-2*\bin\java.exe", rf"{pf}\Microsoft\jdk-2*\bin\java.exe"]) or (shutil.which("java") or "")
    bsl = t.get("bsl_ls") if t.get("bsl_ls") and Path(t["bsl_ls"]).exists() else _glob_last(
        [str(VENDOR_DIR / "bsl-ls" / "bsl-language-server-*-exec.jar"), r"C:\1C-AI\mcp\bsl-language-server-*-exec.jar"])
    res = {"cc_skills": cc, "java": java, "bsl_ls": bsl}
    if cc:
        try:
            import bas_cc_patch
            res["cc_patch"] = bas_cc_patch.status(cc)
        except Exception as e:  # noqa: BLE001
            res["cc_patch"] = f"error: {e}"
    res["bsl_ls_cmd"] = (f'"{java}" -jar "{bsl}" --analyze --srcDir <каталог> --workspaceDir <каталог> --reporter console' if java and bsl else "")
    res["missing"] = [n for n, k in (("скіли 1С (cc-1c-skills)", cc), ("Java 17+", java), ("BSL Language Server", bsl)) if not k]
    return res

# read — лише читання; entry — ще й внесення довідників і документів готовими полями (enter_data), без коду;
# data — будь-яка зміна даних кодом (лише копії)
ACCESS = ("read", "entry", "data")
CONFIRM = ("each", "none")
CONFIG_ACCESS = ("none", "read", "edit", "load")
APPROACHES = ("config", "extension", "external")
RUN_EPF = ("off", "each", "allowed", "free")  # запуск зовнішніх обробок у клієнті 1С (enterprise_run)

REG_FIELDS = ("name", "type", "path", "server", "ref", "user", "password", "v8path")
PROF_FIELDS = ("copy", "prod", "entry_objects", "entry_post", "access", "confirm", "config_access", "extensions", "run_epf", "exchange_dir", "note", "rules")
DEV_FIELDS = ("project_dir", "approach", "prefix", "marker_begin", "marker_end", "checks", "commit_before")
CONN_FIELDS = ("type", "path", "server", "ref")  # зміна будь-якого = інша база → потрібне підтвердження

DEFAULT_PROFILE = {"copy": False, "prod": False, "entry_objects": "", "entry_post": False, "access": "read", "confirm": "each", "config_access": "read", "extensions": False,
                   "run_epf": "off", "exchange_dir": "", "note": "", "rules": "", "dev": {}}
DEFAULT_DEV = {"project_dir": "", "approach": "config", "prefix": "", "marker_begin": "", "marker_end": "",
               "checks": {"bsl_ls": True, "syntax": True, "tests": False}, "commit_before": True}


class ConfigError(Exception):
    pass


# ───────────────────────────── робоча база ─────────────────────────────
# Робочою (prod) базу позначає лише людина в Пульті. Для неї діє вузький набір дій, хоч би що стояло в налаштуваннях:
# конфігурацію, розширення, обробки й довільний код не дозволено, а кожне внесення даних підтверджує людина.

PROD_LIMITS = {"copy": False, "confirm": "each", "config_access": "none", "extensions": False, "run_epf": "off",
               "exchange_dir": ""}


def effective(prof: dict) -> dict:
    """Профіль із правами, які справді діють. Для робочої бази зайве обрізається, навіть якщо файл правили руками."""
    if not prof.get("prod"):
        return prof
    return {**prof, **PROD_LIMITS, "access": "entry" if prof.get("access") == "entry" else "read"}


_same_dir: dict[tuple[str, str], tuple[float, bool]] = {}  # недоступна мережева папка відповідає секундами: памʼятаємо


def same_database(a: dict, b: dict) -> bool:
    """Чи два записи реєстру вказують на ту саму базу."""
    if (a.get("type") or "file") != (b.get("type") or "file"):
        return False
    n = lambda x: str(x or "").strip().rstrip("\\/").replace("/", "\\").lower()  # noqa: E731
    if (a.get("type") or "file") == "server":
        here = {"localhost", "127.0.0.1", "::1", ".", os.environ.get("COMPUTERNAME", "").lower()}

        def srv(x):  # той самий кластер можна назвати по-різному; 1541 — порт за замовчуванням
            s = re.sub(r":1541$", "", n(x.get("server")))
            return "localhost" if s in here else s
        return bool(a.get("ref")) and (srv(a), n(a.get("ref"))) == (srv(b), n(b.get("ref")))
    if not a.get("path") or not b.get("path"):
        return False
    p, q = n(a["path"]), n(b["path"])
    if p == q:
        return True
    if p.rsplit("\\", 1)[-1] != q.rsplit("\\", 1)[-1]:
        return False
    was = _same_dir.get((p, q))  # та сама папка через мережевий диск, посилання чи спільний ресурс
    if not was or time.monotonic() - was[0] > 600:
        try:
            same = os.path.samefile(a["path"], b["path"])
        except OSError:
            same = False
        was = _same_dir[(p, q)] = (time.monotonic(), same)
    return was[1]


def role_conflict(cfg: dict, reg: dict, bid: str) -> str:
    """Та сама база не може бути водночас копією і робочою: права копії обійшли б захист робочої."""
    me = next((x for x in reg["databases"] if x["id"] == bid), None)
    prof = cfg["bases"].get(bid) or {}
    if not me or not (prof.get("prod") or prof.get("copy")):
        return ""
    for d in reg["databases"]:
        p = cfg["bases"].get(d["id"]) or {}
        if (d["id"] != bid and bool(p.get("prod")) != bool(prof.get("prod")) and (p.get("prod") or p.get("copy"))
                and same_database(me, d)):
            return f"це та сама база, що й «{d.get('name') or d['id']}», яку позначено як {'робочу' if p.get('prod') else 'копію'}"
    return ""


def ask_release(cfg: dict, path: Path, bid: str) -> None:
    """Попросити всі Мости (кожна сесія агента — окремий процес) закрити зʼєднання з базою: потрібен монопольний доступ."""
    d = data_dir(cfg, path) / "release"
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{bid}.flag").write_text(_now(), encoding="utf-8")


def release_asked(cfg: dict, path: Path, bid: str) -> float:
    """Коли востаннє просили звільнити базу (час файлу) або 0."""
    try:
        return (data_dir(cfg, path) / "release" / f"{bid}.flag").stat().st_mtime
    except OSError:
        return 0.0


# ───────────────────────────── файли ─────────────────────────────

def read_json(p: Path, default=None):
    p = Path(p)
    if not p.exists():
        return default
    text = p.read_text(encoding="utf-8-sig")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return json.loads(strip_jsonc(text))


def strip_jsonc(text: str) -> str:
    """Прибирає коментарі // і /* */ та коми перед } ] (формат .jsonc), не чіпаючи рядки."""
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1]); i += 2; continue
            if c == '"':
                in_str = False
        elif c == '"':
            in_str = True; out.append(c)
        elif text.startswith("//", i):
            j = text.find("\n", i); i = n if j < 0 else j; continue
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2); i = n if j < 0 else j + 2; continue
        else:
            out.append(c)
        i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def write_json(p: Path, data, backup_dir: Path | None = None) -> None:
    """Атомарний запис; попередня версія — у backups/ каталогу даних (або поруч як .bak)."""
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    if p.exists():
        if backup_dir:
            backup_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(p, backup_dir / f"{p.name}.{dt.datetime.now():%Y%m%d-%H%M%S}.bak")
            _trim_backups(backup_dir, p.name)
        else:
            shutil.copy2(p, p.with_name(p.name + ".bak"))
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    for i in range(20):  # файл може на мить читати інший процес (Міст, Пульт)
        try:
            os.replace(tmp, p)
            return
        except PermissionError:
            if i == 19:
                raise
            time.sleep(0.05)


def _trim_backups(d: Path, name: str, keep: int = 30) -> None:
    files = sorted(d.glob(f"{name}.*.bak"))
    for f in files[:-keep]:
        f.unlink(missing_ok=True)


# ───────────────────────────── де лежить конфіг ─────────────────────────────

def config_path() -> Path:
    env = os.environ.get("BAS_ASSISTANT_CONFIG")
    if env:
        p = Path(env)
    else:
        loc = read_json(LOCATION_FILE, {}) or {}
        p = Path(loc["config"]) if loc.get("config") else APP_DIR / "config.json"
    return follow_moved(p)


def follow_moved(p: Path) -> Path:
    """Після перенесення каталогу даних на старому місці лишається {"moved_to": "<новий config.json>"}."""
    for _ in range(5):
        if not p.exists():
            return p
        try:
            d = read_json(p, {}) or {}
        except Exception:  # noqa: BLE001
            return p
        if not d.get("moved_to"):
            return p
        p = Path(d["moved_to"])
    return p


def new_config(data_dir: Path) -> dict:
    return {"data_dir": str(data_dir), "registry": str(data_dir / "bases.json"), "bases": {}, "servers": [],
            "limits": {"rows": 200, "cell_chars": 500}, "agents": {"projects": []}}


def load(path: Path | None = None) -> tuple[dict, Path]:
    path = follow_moved(Path(path)) if path else config_path()
    cfg = read_json(path, None)
    if cfg is None:
        cfg = new_config(path.parent)
    cfg.setdefault("bases", {})
    cfg.setdefault("servers", [])
    cfg.setdefault("limits", {}).setdefault("rows", 200)
    cfg["limits"].setdefault("cell_chars", 500)
    agents = cfg.setdefault("agents", {})
    agents.setdefault("projects", [])
    old = cfg.get("panel", {}).get("claude_code_projects")  # формат Пульта v0.2
    if old:
        for d in old:
            if d not in agents["projects"]:
                agents["projects"].append(d)
        cfg["panel"].pop("claude_code_projects", None)
        if not cfg["panel"]:
            cfg.pop("panel")
    return cfg, path


_lock = threading.RLock()
_lock_depth = 0


@contextmanager
def locked(timeout: float = 15):
    """Спільне блокування налаштувань для Мосту й Пульта (різні процеси).

    Усередині: перечитати налаштування → перевірити → записати. Інакше процес зі старою копією
    міг би повернути права чи шлях, які людина щойно змінила або схвалила.
    Файл лежить поруч із налаштуваннями: %APPDATA% у Claude Desktop із Microsoft Store — окрема копія.
    """
    global _lock_depth
    import msvcrt
    with _lock:
        if _lock_depth:
            _lock_depth += 1
            try:
                yield
            finally:
                _lock_depth -= 1
            return
        p = config_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p.with_name(p.name + ".lock"), "a+b") as f:
            end = time.monotonic() + timeout
            while True:
                try:
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError:
                    if time.monotonic() > end:
                        raise ConfigError("налаштування зайняті іншим процесом, спробуйте ще раз") from None
                    time.sleep(0.05)
            _lock_depth = 1
            try:
                yield
            finally:
                _lock_depth = 0
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)


def data_dir(cfg: dict, path: Path) -> Path:
    """Каталог даних. Старі налаштування без data_dir (файл не config.json у довільній папці) — APP_DIR."""
    if cfg.get("data_dir"):
        return Path(cfg["data_dir"])
    return path.parent if path.name == "config.json" else APP_DIR


def save(cfg: dict, path: Path) -> None:
    write_json(path, cfg, data_dir(cfg, path) / "backups")


def registry_path(cfg: dict, path: Path) -> Path:
    return Path(cfg.get("registry") or data_dir(cfg, path) / "bases.json")


# ───────────────────────────── паролі баз: сховище облікових даних Windows ─────────────────────────────
# У файлі реєстру (.v8-project.json) пароля немає: його легко прочитати будь-якому агенту чи програмі.
# Міст і Пульт підставляють пароль у памʼяті після читання реєстру.

SECRET_PREFIX = "BAS-Assistant"
_secret_store: dict | None = None  # для тестів: словник замість сховища Windows


def _secret_scope(reg_file: Path) -> str:
    return f"{SECRET_PREFIX}:{hashlib.sha256(str(Path(reg_file).resolve()).lower().encode('utf-8')).hexdigest()[:10]}:"


def secret_get(target: str) -> str:
    if _secret_store is not None:
        return _secret_store.get(target, "")
    import pywintypes
    import win32cred
    try:
        blob = win32cred.CredRead(target, win32cred.CRED_TYPE_GENERIC)["CredentialBlob"] or b""
    except pywintypes.error:
        return ""
    return blob.decode("utf-16-le") if isinstance(blob, bytes) else str(blob)


def secret_set(target: str, value: str, user: str = "") -> None:
    if _secret_store is not None:
        _secret_store[target] = value
        return
    import win32cred
    win32cred.CredWrite({"Type": win32cred.CRED_TYPE_GENERIC, "TargetName": target, "UserName": user or "1c",
                         "CredentialBlob": value, "Persist": win32cred.CRED_PERSIST_LOCAL_MACHINE,
                         "Comment": "BAS Асистент: пароль копії бази 1С"}, 0)


def secret_delete(target: str) -> None:
    if _secret_store is not None:
        _secret_store.pop(target, None)
        return
    import pywintypes
    import win32cred
    try:
        win32cred.CredDelete(target, win32cred.CRED_TYPE_GENERIC, 0)
    except pywintypes.error:
        pass


def _secret_targets(scope: str) -> list[str]:
    if _secret_store is not None:
        return [t for t in _secret_store if t.startswith(scope)]
    import pywintypes
    import win32cred
    try:
        return [c["TargetName"] for c in win32cred.CredEnumerate(scope + "*", 0) or []]
    except pywintypes.error:
        return []


def load_registry(cfg: dict, path: Path) -> dict:
    rf = registry_path(cfg, path)
    reg = read_json(rf, None) or {"databases": []}
    reg.setdefault("databases", [])
    scope = _secret_scope(rf)
    for d in reg["databases"]:
        if not d.get("password") and d.get("id"):
            pw = secret_get(scope + d["id"])
            if pw:
                d["password"] = pw
    return reg


def _strip_passwords(data: dict) -> bool:
    changed = False
    for d in (data or {}).get("databases") or []:
        if isinstance(d, dict) and "password" in d:
            d.pop("password")
            changed = True
    return changed


def save_registry(cfg: dict, path: Path, reg: dict) -> None:
    """Паролі — у сховище Windows, у файл — решта. Пароль бази, якої вже немає в реєстрі, видаляється."""
    import copy
    rf = registry_path(cfg, path)
    scope = _secret_scope(rf)
    out = copy.deepcopy(reg)
    ids = set()
    for d in out["databases"]:
        ids.add(d.get("id"))
        pw = d.pop("password", None)
        if pw:
            if secret_get(scope + d["id"]) != pw:
                secret_set(scope + d["id"], pw, d.get("user", ""))
        elif pw == "":
            secret_delete(scope + d["id"])
    for t in _secret_targets(scope):
        if t[len(scope):] not in ids:
            secret_delete(t)
    write_json(rf, out, data_dir(cfg, path) / "backups")


def move_secrets(old_reg_file: Path, new_reg_file: Path) -> None:
    """Реєстр переїхав (каталог даних): паролі переходять разом з ним."""
    old, new = _secret_scope(old_reg_file), _secret_scope(new_reg_file)
    if old == new:
        return
    for t in _secret_targets(old):
        secret_set(new + t[len(old):], secret_get(t))  # копіюємо: якщо переїзд не вдасться, старий реєстр працює


def migrate_passwords(cfg: dict, path: Path) -> int:
    """Перенести відкриті паролі з файлу реєстру (і його резервних копій) у сховище Windows.
    Повертає кількість перенесених паролів. Викликати всередині locked()."""
    rf = registry_path(cfg, path)
    raw = read_json(rf, None) or {}
    n = sum(1 for d in raw.get("databases") or [] if isinstance(d, dict) and d.get("password"))
    if n:
        save_registry(cfg, path, load_registry(cfg, path))
    files = [*(data_dir(cfg, path) / "backups").glob(f"{rf.name}.*.bak"), *rf.parent.glob(f"{rf.name}*.bak")]
    reg = read_json(rf, None) or {"databases": []}
    for bid in cfg.get("bases") or {}:  # копії реєстру в робочих папках проєктів (для скілів cc-1c-skills)
        pd = base_view(cfg, reg, bid).get("project_dir")
        if pd:
            files += [Path(pd) / ".v8-project.json", *Path(pd).glob(".v8-project.json*.bak")]
    for f in files:
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if _strip_passwords(data):
            f.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return n


def migrate_passwords_safe() -> None:
    """Відкриті паролі з реєстру баз — у сховище Windows (одноразово, мовчки, якщо нічого переносити)."""
    try:
        with locked():
            cfg, path = load(follow_moved(config_path()))
            n = migrate_passwords(cfg, path)
        if n:
            append_journal({"tool": "passwords_moved", "count": n, "registry": str(registry_path(cfg, path))})
    except Exception as e:  # noqa: BLE001 — запуск не зупиняємо, але сліди лишаємо
        append_journal({"tool": "passwords_moved", "error": str(e)})


def default_v8path(reg: dict) -> str:
    if reg.get("v8path"):
        return reg["v8path"]
    for root in (r"C:\Program Files\BAF", r"C:\Program Files\1cv8", r"C:\Program Files (x86)\1cv8"):
        if Path(root).exists():
            vers = sorted(Path(root).glob("8.3.*/bin/1cv8.exe"), key=lambda p: [int(x) for x in re.findall(r"\d+", p.parent.parent.name)])
            if vers:
                return str(vers[-1].parent)
    return ""


# ───────────────────────────── журнал ─────────────────────────────

def journal_file(cfg: dict | None, path: Path | None) -> Path:
    if cfg is not None and cfg.get("data_dir"):
        return Path(cfg["data_dir"]) / "journal" / f"{dt.date.today():%Y-%m}.jsonl"
    return APP_DIR / "audit.jsonl"


def journal_files(cfg: dict, path: Path) -> list[Path]:
    """Усі файли журналу: поточний каталог даних + старі місця (у т.ч. пісочниця Claude з Microsoft Store)."""
    cands = []
    if cfg.get("data_dir"):
        cands += sorted((Path(cfg["data_dir"]) / "journal").glob("*.jsonl"))
    cands.append(APP_DIR / "audit.jsonl")
    pk = Path(os.environ.get("LOCALAPPDATA", "")) / "Packages"
    if pk.exists():
        cands += [p / "LocalCache" / "Roaming" / "BAS-Assistant" / "audit.jsonl" for p in pk.glob("Claude_*")]
    seen, out = set(), []
    for c in cands:
        if c.exists() and c.resolve() not in seen:
            seen.add(c.resolve())
            out.append(c)
    return out


def append_journal(event: dict) -> None:
    try:
        cfg, path = load()
    except Exception:  # noqa: BLE001
        cfg, path = None, None
    f = journal_file(cfg, path)
    f.parent.mkdir(parents=True, exist_ok=True)
    event = {"ts": dt.datetime.now().isoformat(timespec="seconds"), **event}
    with open(f, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")


def read_journal(cfg: dict, path: Path, limit: int = 2000) -> list[dict]:
    out, seen = [], set()
    for f in journal_files(cfg, path):
        with open(f, encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line or line in seen:
                    continue
                seen.add(line)
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    out.sort(key=lambda e: e.get("ts", ""), reverse=True)
    return out[:limit]


# ───────────────────────────── бази ─────────────────────────────

def base_view(cfg: dict, reg: dict, bid: str, with_secrets: bool = False) -> dict:
    """Плоский опис бази (реєстр + профіль). Пароль — лише ознака наявності."""
    d = next((x for x in reg["databases"] if x["id"] == bid), {})
    prof = effective({**DEFAULT_PROFILE, **cfg["bases"].get(bid, {})})
    dev = {**DEFAULT_DEV, **(prof.get("dev") or {})}
    v = {"id": bid, "in_registry": bool(d), "has_password": bool(d.get("password"))}
    for k in REG_FIELDS:
        if k != "password" or with_secrets:
            v[k] = d.get(k, "" if k != "type" else "file")
    v["name"] = v.get("name") or bid
    for k in PROF_FIELDS:
        v[k] = prof.get(k, DEFAULT_PROFILE.get(k))
    for k in DEV_FIELDS:
        v[k] = dev.get(k)
    v["project_dir_auto"] = not v["project_dir"]
    if not v["project_dir"]:  # робоча папка за замовчуванням — у каталозі даних асистента
        v["project_dir"] = default_project_dir(cfg, bid)
    v["info"] = prof.get("info") or {}
    # список серверів — для копій; робочу базу людина вказує в Пульті поіменно
    v["server_allowed"] = v["type"] != "server" or bool(v["prod"]) or str(v.get("server", "")).lower() in [s.lower() for s in cfg["servers"]]
    return v


def default_project_dir(cfg: dict, bid: str) -> str:
    return str(Path(cfg.get("data_dir") or APP_DIR) / "projects" / bid)


def freeze_project_dirs(cfg: dict) -> None:
    """Записати явно робочі папки «за замовчуванням» (перед перенесенням каталогу даних, щоб проєкти не загубились)."""
    for bid, prof in cfg["bases"].items():
        dev = prof.setdefault("dev", {})
        if not dev.get("project_dir"):
            dev["project_dir"] = default_project_dir(cfg, bid)


def _rank(seq, v):
    return seq.index(v) if v in seq else 0


def classify(cfg: dict, reg: dict, bid: str, changes: dict) -> tuple[dict, dict, list[str]]:
    """Ділить зміни на безпечні (застосовуються одразу) та ті, що розширюють права (лише через Пульт)."""
    exists = bid in cfg["bases"] or any(x["id"] == bid for x in reg["databases"])
    cur = base_view(cfg, reg, bid) if exists else {**{k: "" for k in REG_FIELDS}, **DEFAULT_PROFILE, **DEFAULT_DEV, "type": "file", "copy": False}
    safe, risky, why = {}, {}, []
    known = set(REG_FIELDS) | set(PROF_FIELDS) | set(DEV_FIELDS)
    for k, v in changes.items():
        if k not in known:
            raise ConfigError(f"невідоме поле «{k}». Доступні: {', '.join(sorted(known))}")
        if k == "password":
            raise ConfigError("пароль не передається через чат, його вводить людина в Пульті")
        old = cur.get(k)
        if v == old:
            continue
        r = False
        if k in ("prod", "entry_objects", "entry_post"):
            raise ConfigError("робочу базу й права на внесення даних до неї налаштовує лише людина в Пульті")
        if cur.get("prod") and k in ("copy", "confirm", "config_access", "extensions", "run_epf", "exchange_dir"):
            raise ConfigError(f"це робоча база: «{k}» для неї не змінюється")
        if k == "copy":
            r = v is True
            if r: why.append("позначити базу як копію")
        elif k == "access":
            r = _rank(ACCESS, v) > _rank(ACCESS, old)
            if r: why.append("вносити дані в РОБОЧУ базу (кожен пакет підтверджує людина)" if cur.get("prod")
                             else "вносити довідники й документи" if v == "entry" else "дозволити зміну даних")
        elif k == "confirm":
            r = v == "none"
            if r: why.append("змінювати дані без підтвердження")
        elif k == "config_access":
            r = _rank(CONFIG_ACCESS, v) > _rank(CONFIG_ACCESS, old)
            if r: why.append(f"рівень роботи з конфігурацією «{v}»")
        elif k == "extensions":
            r = v is True
            if r: why.append("встановлювати розширення й обробки в базу")
        elif k == "run_epf":
            r = _rank(RUN_EPF, v) > _rank(RUN_EPF, old)
            if r: why.append("запускати зовнішні обробки в клієнті 1С" + ({"allowed": " без підтвердження перевіреної версії", "free": " БЕЗ ЖОДНИХ ПІДТВЕРДЖЕНЬ (нові й змінені обробки теж)"}.get(v, "")))
        elif k == "exchange_dir":
            r = bool(v)  # каталог, куди обробки пишуть файли, задає лише людина
            if r: why.append(f"каталог обміну для обробок «{v}»")
        elif k in CONN_FIELDS and exists and (cur.get("copy") or cur.get("prod")):
            r = True
            why.append(f"змінити {k} " + ("робочої бази" if cur.get("prod") else "уже підтвердженої копії"))
        elif k == "server" and str(v).lower() not in [s.lower() for s in cfg["servers"]]:
            r = True
            why.append(f"дозволити сервер «{v}»")
        (risky if r else safe)[k] = v
    if "server" in safe and str(safe["server"]).lower() not in [s.lower() for s in cfg["servers"]]:
        risky["server"] = safe.pop("server")
    return safe, risky, why


def validate(changes: dict, bid: str | None = None) -> None:
    if bid is not None and not re.fullmatch(r"[a-z0-9_-]{2,40}", bid):
        raise ConfigError("коротке імʼя бази: від 2 до 40 символів, латиниця в нижньому регістрі, цифри, «-», «_»")
    checks = {"access": ACCESS, "confirm": CONFIRM, "config_access": CONFIG_ACCESS, "approach": APPROACHES,
              "type": ("file", "server"), "run_epf": RUN_EPF}
    for k, allowed in checks.items():
        if k in changes and changes[k] not in allowed:
            raise ConfigError(f"«{k}» має бути одним із: {', '.join(allowed)}")
    for k in ("copy", "prod", "entry_post", "extensions", "commit_before"):
        if k in changes and not isinstance(changes[k], bool):
            raise ConfigError(f"«{k}» має бути true або false")
    if changes.get("exchange_dir") and not Path(str(changes["exchange_dir"])).is_absolute():
        raise ConfigError("«exchange_dir» має бути повним шляхом до каталогу, наприклад D:\\Обмін\\KD")
    if "checks" in changes and not isinstance(changes["checks"], dict):
        raise ConfigError("«checks» має бути обʼєктом {\"bsl_ls\": true, \"syntax\": true, \"tests\": false}")


def apply(cfg: dict, reg: dict, bid: str, changes: dict) -> None:
    """Застосовує зміни без перевірки прав (викликати лише для безпечних або підтверджених людиною)."""
    entry = next((x for x in reg["databases"] if x["id"] == bid), None)
    if entry is None:
        entry = {"id": bid, "aliases": [bid], "type": "file", "v8path": default_v8path(reg)}
        reg["databases"].append(entry)
    prof = cfg["bases"].setdefault(bid, {k: v for k, v in DEFAULT_PROFILE.items() if k != "dev"})
    dev = prof.setdefault("dev", {})
    for k, v in changes.items():
        if k in REG_FIELDS:
            if v in ("", None) and k in ("path", "server", "ref", "password"):
                if k != "password":
                    entry.pop(k, None)
            else:
                entry[k] = v
        elif k in DEV_FIELDS:
            dev[k] = v
        elif k in PROF_FIELDS:
            prof[k] = v
    if changes.get("server") and not prof.get("prod") and str(changes["server"]).lower() not in [s.lower() for s in cfg["servers"]]:
        cfg["servers"].append(changes["server"])
    if prof.get("prod"):
        prof.update(effective(prof))
    if prof.get("access") != "data":
        prof["confirm"] = "each"
    if prof.get("run_epf") != "allowed":
        prof.pop("epf_trusted", None)  # дозволи «без підтвердження» не повертаються самі після вимкнення
    if entry.get("type") == "server":
        entry.pop("path", None)
    else:
        entry.pop("server", None), entry.pop("ref", None)


def remove(cfg: dict, bid: str) -> bool:
    """Прибирає базу з асистента (запис у реєстрі підключень лишається — він може бути спільним з іншими інструментами)."""
    return cfg["bases"].pop(bid, None) is not None


# ───────────────────────────── запити на дозвіл ─────────────────────────────

# Запит — незмінна картка: що саме за база (знімок), що зміниться (before → after), для коду — повний текст.
# Схвалити можна лише те, що показано: якщо база відтоді змінилася, запит скасовується (stale).

GUARD_FIELDS = ("type", "path", "server", "ref", "user", "v8path",
                "copy", "prod", "entry_objects", "entry_post", "access", "confirm", "config_access", "extensions",
                "run_epf", "exchange_dir")
IDENTITY_FIELDS = ("type", "path", "server", "ref", "user", "v8path")
STALE_TEXT = "налаштування бази змінилися після створення запиту"


def requests_path(cfg: dict, path: Path) -> Path:
    """Поруч із налаштуваннями, а не в %APPDATA%: інакше Міст усередині Claude Desktop (Microsoft Store)
    і Пульт з ярлика бачили б різні файли."""
    if cfg.get("data_dir") or path.name == "config.json":
        return data_dir(cfg, path) / "requests.json"
    return path.with_name(f"{path.stem}.requests.json")


def load_requests(cfg: dict, path: Path) -> list[dict]:
    p = requests_path(cfg, path)
    if not p.exists():
        p = data_dir(cfg, path) / "requests.json"  # до 0.4.2
    return read_json(p, []) or []


def _save_requests(cfg: dict, path: Path, reqs: list[dict]) -> None:
    pending = [r for r in reqs if r["status"] == "pending"]
    done = [r for r in reqs if r["status"] != "pending"]
    keep = {id(r) for r in pending + done[-200:]}
    write_json(requests_path(cfg, path), [r for r in reqs if id(r) in keep])


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="seconds")


def snapshot(cfg: dict, reg: dict, bid: str) -> dict:
    """Що за база й які права — без пароля. Порожньо, якщо бази в асистенті немає."""
    if bid not in cfg["bases"]:
        return {}
    v = base_view(cfg, reg, bid)
    return {k: v.get(k) for k in GUARD_FIELDS}


def _planned(cfg: dict, reg: dict, bid: str, changes: dict) -> dict:
    """Яким стане знімок після схвалення (з усіма побічними наслідками apply)."""
    c, r = json.loads(json.dumps(cfg)), json.loads(json.dumps(reg))
    apply(c, r, bid, changes)
    return snapshot(c, r, bid)


def raised_rights(before: dict, after: dict) -> list[str]:
    """Поля, де схвалення розширює права або змінює саму базу."""
    res = [k for k in IDENTITY_FIELDS if (before.get("copy") or before.get("prod")) and before.get(k) != after.get(k)]
    if after.get("copy") and not before.get("copy"):
        res.append("copy")
    for k, seq in (("access", ACCESS), ("config_access", CONFIG_ACCESS)):
        if _rank(seq, after.get(k)) > _rank(seq, before.get(k)):
            res.append(k)
    if after.get("confirm") == "none" and before.get("confirm") != "none":
        res.append("confirm")
    if after.get("extensions") and not before.get("extensions"):
        res.append("extensions")
    if _rank(RUN_EPF, after.get("run_epf")) > _rank(RUN_EPF, before.get("run_epf")):
        res.append("run_epf")
    if after.get("exchange_dir") and after.get("exchange_dir") != before.get("exchange_dir"):
        res.append("exchange_dir")
    return res


def _close(req: dict, status: str, reason: str = "") -> None:
    req.update(status=status, resolved=_now())
    if reason:
        req["reason"] = reason


def stale_reason(cfg: dict, reg: dict, req: dict) -> str:
    if "before" not in req:
        return "запит створила попередня версія асистента"
    if req.get("expires") and _now() > req["expires"]:
        return "минув час на рішення"
    return STALE_TEXT if snapshot(cfg, reg, req["base"]) != req["before"] else ""


def refresh_requests(cfg: dict, path: Path, reg: dict) -> list[dict]:
    """Скасувати запити, які вже не відповідають налаштуванням. Викликати всередині locked()."""
    reqs = load_requests(cfg, path)
    changed = False
    for r in reqs:
        if r["status"] in ("pending", "approved") and (r["status"] == "pending" or r.get("kind", "settings") != "settings"):
            why = stale_reason(cfg, reg, r)
            if why:
                _close(r, "stale", why)
                changed = True
    if changed:
        _save_requests(cfg, path, reqs)
    return reqs


def add_request(cfg: dict, path: Path, reg: dict, base: str, changes: dict, why: list[str], source: str = "chat") -> dict:
    """Запит на зміну прав. Попередній чинний запит цієї бази не губиться: його зміни входять у новий.
    Викликати всередині locked(), після збереження безпечних змін."""
    reqs = refresh_requests(cfg, path, reg)
    rid = uuid.uuid4().hex[:8]
    for r in reqs:
        if r["base"] == base and r["status"] == "pending" and r.get("kind", "settings") == "settings":
            changes = {**r["changes"], **changes}
            why = list(dict.fromkeys([*r["why"], *why]))
            _close(r, "merged", f"увійшов у новий запит {rid}")
    _, risky, texts = classify(cfg, reg, base, changes)  # причини — саме для підсумкових змін
    before, after = snapshot(cfg, reg, base), _planned(cfg, reg, base, changes)
    req = {"id": rid, "kind": "settings", "ts": _now(), "base": base, "changes": changes, "why": texts if risky else why,
           "source": source, "status": "pending", "before": before, "after": after, "raised": raised_rights(before, after),
           "new_servers": [s for s in [changes.get("server")] if s and str(s).lower() not in [x.lower() for x in cfg["servers"]]]}
    reqs.append(req)
    _save_requests(cfg, path, reqs)
    return req


CODE_KINDS = ("code", "data")  # показане людині = те, що буде записано; звіряється хешем


def code_hash(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def add_code_request(cfg: dict, path: Path, reg: dict, base: str, change_id: str, code: str,
                     preview: dict, expires: str, kind: str = "code", why: str = "змінити дані в базі") -> dict:
    """Запит на одноразове застосування коду (kind = code) або пакета даних enter_data (kind = data).
    Викликати всередині locked()."""
    reqs = refresh_requests(cfg, path, reg)
    # один запит на один пробний запуск: після відхилення чи скасування попросити знову можна лише з новим preview_code
    old = next((r for r in reqs if r.get("change_id") == change_id), None)
    if old:
        return old
    req = {"id": uuid.uuid4().hex[:8], "kind": kind, "ts": _now(), "base": base, "change_id": change_id,
           "changes": {}, "why": [why], "source": "chat", "status": "pending", "expires": expires,
           "code": code, "code_sha256": code_hash(code), "preview": preview,
           "before": snapshot(cfg, reg, base)}
    reqs.append(req)
    _save_requests(cfg, path, reqs)
    return req


def code_request_state(req_id: str) -> tuple[str, str]:
    with locked():
        cfg, path = load()
        req = next((r for r in refresh_requests(cfg, path, load_registry(cfg, path)) if r["id"] == req_id), None)
        return (req["status"], req.get("reason", "")) if req else ("missing", "")


def consume_code_request(req_id: str, base: str, change_id: str, code: str) -> None:
    """Одноразово використати схвалення: лише для цієї бази, цього запуску й цього тексту коду."""
    with locked():
        cfg, path = load()
        reqs = refresh_requests(cfg, path, load_registry(cfg, path))
        req = next((r for r in reqs if r["id"] == req_id), None)
        if (not req or req.get("kind") not in CODE_KINDS or req["status"] != "approved" or req["base"] != base
                or req["change_id"] != change_id or req["code_sha256"] != code_hash(code)
                or code_hash(req["code"]) != req["code_sha256"]):
            raise ConfigError("немає чинного схвалення саме цієї зміни" + (f" ({req['reason']})" if req and req.get("reason") else ""))
        req.update(status="used", used=_now())
        _save_requests(cfg, path, reqs)


# ───────────────────────────── дія з базою, яку дозволяє людина (повернення до знімка, оновлення копії) ─────────────

def add_action_request(cfg: dict, path: Path, reg: dict, base: str, action: dict, why: str, expires: str) -> dict:
    """action: {"action": "restore", "title": …, "details": [рядки], …}. Та сама дія — той самий запит.
    Викликати всередині locked()."""
    reqs = refresh_requests(cfg, path, reg)
    key = code_hash(json.dumps([base, action], ensure_ascii=False, sort_keys=True))
    for r in reversed(reqs):
        if r.get("kind") == "action" and r.get("action_key") == key:
            if r["status"] in ("pending", "approved"):
                return r
            if r["status"] == "rejected" and time.time() - dt.datetime.fromisoformat(r["resolved"]).timestamp() < 600:
                return r  # щойно відмовили: не питати те саме ще раз
            break
    req = {"id": uuid.uuid4().hex[:8], "kind": "action", "ts": _now(), "base": base, "changes": {}, "why": [why],
           "source": "chat", "status": "pending", "expires": expires, "action_key": key, "action": action,
           "before": snapshot(cfg, reg, base)}
    reqs.append(req)
    _save_requests(cfg, path, reqs)
    return req


def consume_action_request(req_id: str, base: str, action: dict) -> None:
    """Одноразово використати дозвіл саме на цю дію."""
    key = code_hash(json.dumps([base, action], ensure_ascii=False, sort_keys=True))
    with locked():
        cfg, path = load()
        reqs = refresh_requests(cfg, path, load_registry(cfg, path))
        req = next((r for r in reqs if r["id"] == req_id), None)
        if not req or req.get("kind") != "action" or req["status"] != "approved" or req.get("action_key") != key:
            raise ConfigError("немає чинного дозволу саме цієї дії" + (f" ({req['reason']})" if req and req.get("reason") else ""))
        req.update(status="used", used=_now())
        _save_requests(cfg, path, reqs)


# ───────────────────────────── запуск зовнішніх обробок (enterprise_run) ─────────────────────────────

EPF_REJECT_HOLD = 30 * 60  # після відмови той самий запуск не просимо знову пів години


def file_sha256(f: Path) -> str:
    h = hashlib.sha256()
    with open(f, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def epf_identity(cfg: dict, reg: dict, bid: str) -> str:
    """Відбиток бази й каталогу обміну: довіра до обробки діє лише для них."""
    snap = snapshot(cfg, reg, bid)
    return hashlib.sha256(json.dumps([snap.get(k) for k in (*IDENTITY_FIELDS, "exchange_dir")],
                                     ensure_ascii=False).encode("utf-8")).hexdigest()


def epf_trusted(cfg: dict, reg: dict, bid: str, epf: str, sha: str) -> bool:
    """Режим allowed: цю обробку з цим хешем людина вже дозволила для цієї бази й цього каталогу обміну."""
    prof = cfg["bases"].get(bid) or {}
    if prof.get("run_epf") != "allowed":
        return False
    ident = epf_identity(cfg, reg, bid)
    return any(t.get("epf", "").lower() == epf.lower() and t.get("sha256") == sha and t.get("ident") == ident
               for t in prof.get("epf_trusted") or [])


def _epf_key(base: str, epf: str, sha: str, param: str) -> str:
    return hashlib.sha256(json.dumps([base, epf.lower(), sha, param], ensure_ascii=False).encode("utf-8")).hexdigest()


def add_epf_request(cfg: dict, path: Path, reg: dict, base: str, run: dict) -> dict:
    """Запит на запуск обробки. run: epf (відносно <project_dir>/epf), epf_path, sha256, param, exchange_dir,
    run_mode, expires. Той самий запуск (база, обробка, хеш, параметр) — той самий запит. Викликати всередині locked()."""
    reqs = refresh_requests(cfg, path, reg)
    key = _epf_key(base, run["epf"], run["sha256"], run["param"])
    for r in reversed(reqs):
        if r.get("kind") == "epf" and r.get("epf_key") == key:
            if r["status"] in ("pending", "approved"):
                return r
            if r["status"] == "rejected" and r.get("resolved", "") > (
                    dt.datetime.now() - dt.timedelta(seconds=EPF_REJECT_HOLD)).isoformat(timespec="seconds"):
                return r
            break
    req = {"id": uuid.uuid4().hex[:8], "kind": "epf", "ts": _now(), "base": base, "changes": {},
           "why": ["запустити зовнішню обробку в клієнті 1С"], "source": "chat", "status": "pending",
           "expires": run["expires"], "epf_key": key, "run": run, "run_epf": (cfg["bases"].get(base) or {}).get("run_epf", "off"),
           "before": snapshot(cfg, reg, base)}
    reqs.append(req)
    _save_requests(cfg, path, reqs)
    return req


def epf_request_state(req_id: str) -> tuple[str, str]:
    return code_request_state(req_id)


def consume_epf_request(req_id: str, base: str, epf: str, sha: str, param: str) -> None:
    """Одноразово використати дозвіл: лише цей запуск цієї обробки з цим хешем і параметром."""
    with locked():
        cfg, path = load()
        reqs = refresh_requests(cfg, path, load_registry(cfg, path))
        req = next((r for r in reqs if r["id"] == req_id), None)
        if (not req or req.get("kind") != "epf" or req["status"] != "approved" or req["base"] != base
                or req.get("epf_key") != _epf_key(base, epf, sha, param)):
            raise ConfigError("немає чинного дозволу саме цього запуску" + (f" ({req['reason']})" if req and req.get("reason") else ""))
        req.update(status="used", used=_now())
        _save_requests(cfg, path, reqs)


def _approve_epf(cfg: dict, reg: dict, req: dict) -> None:
    """Перед дозволом: файл обробки той самий, що в запиті. У режимі allowed — запамʼятати хеш як довірений."""
    run = req["run"]
    f = Path(run["epf_path"])
    if not f.exists() or file_sha256(f) != run["sha256"]:
        raise ConfigError("файл обробки змінився або зник після запиту, тому запуск не дозволено")
    prof = cfg["bases"].get(req["base"]) or {}
    if prof.get("run_epf") == "allowed":
        trusted = [t for t in prof.get("epf_trusted") or [] if t.get("epf", "").lower() != run["epf"].lower()]
        trusted.append({"epf": run["epf"], "sha256": run["sha256"], "ident": epf_identity(cfg, reg, req["base"]), "ts": _now()})
        prof["epf_trusted"] = trusted[-50:]
        req["trusted"] = True


def resolve_request(req_id: str, approve: bool, extra: dict | None = None) -> dict:
    """Викликає лише Пульт (дія людини). extra — те, що людина ввела сама (пароль, користувач)."""
    with locked():
        cfg, path = load()
        reg = load_registry(cfg, path)
        reqs = refresh_requests(cfg, path, reg)
        req = next((r for r in reqs if r["id"] == req_id), None)
        if not req or req["status"] != "pending":
            why = f": {req['reason']}" if req and req.get("reason") else ""
            raise ConfigError(f"запит уже не чинний{why}. Нічого не змінено. Перевірте список запитів")
        if approve and req.get("kind") in CODE_KINDS and code_hash(req["code"]) != req["code_sha256"]:
            _close(req, "stale", "код у запиті змінено")
            _save_requests(cfg, path, reqs)
            raise ConfigError("код у запиті змінено, тому нічого не застосовано")
        if approve and req.get("kind") == "epf":
            try:
                _approve_epf(cfg, reg, req)
            except ConfigError as e:
                _close(req, "stale", str(e))
                _save_requests(cfg, path, reqs)
                raise
            save(cfg, path)
        if approve and req.get("kind", "settings") == "settings":
            apply(cfg, reg, req["base"], {**req["changes"], **(extra or {})})
            save_registry(cfg, path, reg)
            save(cfg, path)
            req["after"] = snapshot(cfg, reg, req["base"])  # що стало насправді — для історії
        _close(req, "approved" if approve else "rejected")
        _save_requests(cfg, path, reqs)
        refresh_requests(cfg, path, reg)
    append_journal({"tool": "panel_request", "base": req["base"], "request": req_id, "kind": req.get("kind", "settings"),
                    "approved": approve, "changes": {k: v for k, v in req["changes"].items() if k != "password"},
                    **({"change_id": req["change_id"], "code_sha256": req["code_sha256"]} if req.get("kind") in CODE_KINDS else {}),
                    **({"action": req["action"]} if req.get("kind") == "action" else {}),
                    **({"epf": req["run"]["epf"], "epf_sha256": req["run"]["sha256"], "param": req["run"]["param"],
                        "trusted": bool(req.get("trusted"))} if req.get("kind") == "epf" else {})})
    return req


# ───────────────────────────── агенти (куди прописати Міст) ─────────────────────────────

SERVER_NAME = "bas-assistant"


def home() -> Path:
    return Path(os.environ.get("USERPROFILE") or Path.home())


def claude_desktop_config() -> Path:
    pk = Path(os.environ.get("LOCALAPPDATA", "")) / "Packages"
    pkgs = sorted(pk.glob("Claude_*")) if pk.exists() else []
    if pkgs:  # версія з Microsoft Store читає налаштування зі своєї пісочниці
        return pkgs[0] / "LocalCache" / "Roaming" / "Claude" / "claude_desktop_config.json"
    return Path(os.environ.get("APPDATA", "")) / "Claude" / "claude_desktop_config.json"


def opencode_config() -> Path:
    d = home() / ".config" / "opencode"
    for n in ("opencode.jsonc", "opencode.json"):
        if (d / n).exists():
            return d / n
    return d / "opencode.json"


def agent_targets(cfg: dict) -> list[dict]:
    """Відомі агенти: формат налаштувань і ознака, що програма встановлена."""
    appdata, local = Path(os.environ.get("APPDATA", "")), Path(os.environ.get("LOCALAPPDATA", ""))
    pk = local / "Packages"
    t = [
        {"id": "claude-desktop", "app": "Claude Desktop", "fmt": "mcpServers", "file": claude_desktop_config(),
         "installed": bool(list(pk.glob("Claude_*"))) if pk.exists() else (appdata / "Claude").exists()},
        {"id": "cursor", "app": "Cursor", "fmt": "mcpServers", "file": home() / ".cursor" / "mcp.json",
         "installed": (home() / ".cursor").exists()},
        {"id": "opencode", "app": "OpenCode", "fmt": "opencode", "file": opencode_config(),
         "installed": (home() / ".config" / "opencode").exists() or (local / "Programs" / "ai.opencode.desktop").exists()},
        {"id": "vscode", "app": "VS Code (Copilot)", "fmt": "servers", "file": appdata / "Code" / "User" / "mcp.json",
         "installed": (appdata / "Code" / "User").exists()},
        {"id": "windsurf", "app": "Windsurf", "fmt": "mcpServers", "file": home() / ".codeium" / "windsurf" / "mcp_config.json",
         "installed": (home() / ".codeium" / "windsurf").exists()},
        {"id": "gemini", "app": "Gemini CLI", "fmt": "mcpServers", "file": home() / ".gemini" / "settings.json",
         "installed": (home() / ".gemini").exists()},
        {"id": "codex", "app": "Codex", "fmt": "toml", "file": home() / ".codex" / "config.toml",
         "installed": (home() / ".codex").exists()},
    ]
    for d in cfg.get("agents", {}).get("projects", []):
        t.append({"id": "claude-code:" + d, "app": "Claude Code", "project": d, "fmt": "mcpServers",
                  "file": Path(d) / ".mcp.json", "installed": True})
    return t


def server_spec(python: str, bridge: Path, config: Path) -> dict:
    return {"command": python, "args": ["-E", str(bridge)],
            "env": {"BAS_ASSISTANT_CONFIG": str(config), "PYTHONIOENCODING": "utf-8"}}


def _toml_block(spec: dict) -> str:
    q = lambda s: json.dumps(s, ensure_ascii=False)  # noqa: E731 — рядок TOML = рядок JSON (подвійні лапки)
    env = ", ".join(f"{k} = {q(v)}" for k, v in spec["env"].items())
    return (f"# >>> {SERVER_NAME} (керує Пульт BAS Асистента)\n[mcp_servers.{SERVER_NAME}]\n"
            f"command = {q(spec['command'])}\nargs = [{', '.join(q(a) for a in spec['args'])}]\nenv = {{ {env} }}\n# <<< {SERVER_NAME}\n")


_TOML_RE = re.compile(rf"# >>> {SERVER_NAME}.*?# <<< {SERVER_NAME}\n?", re.S)


def agent_entry(t: dict) -> dict | None:
    f = Path(t["file"])
    if not f.exists():
        return None
    if t["fmt"] == "toml":
        m = _TOML_RE.search(f.read_text(encoding="utf-8"))
        if not m:
            return None
        cfgm = re.search(r'BAS_ASSISTANT_CONFIG = "((?:[^"\\]|\\.)*)"', m.group(0))
        argm = re.search(r"args = \[(.*)\]", m.group(0))
        return {"args": json.loads("[" + argm.group(1) + "]") if argm else [],
                "env": {"BAS_ASSISTANT_CONFIG": json.loads('"' + cfgm.group(1) + '"')} if cfgm else {}}
    data = read_json(f, {}) or {}
    if t["fmt"] == "opencode":
        e = (data.get("mcp") or {}).get(SERVER_NAME)
        return {"args": (e.get("command") or [])[1:], "env": e.get("environment") or {}} if e else None
    key = "servers" if t["fmt"] == "servers" else "mcpServers"
    return (data.get(key) or {}).get(SERVER_NAME)


def agent_connect(t: dict, spec: dict, backup_dir: Path) -> None:
    f = Path(t["file"])
    if t["fmt"] == "toml":
        text = f.read_text(encoding="utf-8") if f.exists() else ""
        if f.exists():
            backup_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(f, backup_dir / f"{f.name}.{dt.datetime.now():%Y%m%d-%H%M%S}.bak")
        text = _TOML_RE.sub("", text).rstrip()
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text((text + "\n\n" if text else "") + _toml_block(spec), encoding="utf-8")
        return
    data = read_json(f, {}) or {}
    if t["fmt"] == "opencode":
        data.setdefault("$schema", "https://opencode.ai/config.json")
        data.setdefault("mcp", {})[SERVER_NAME] = {"type": "local", "command": [spec["command"], *spec["args"]],
                                                   "environment": spec["env"], "enabled": True}
    elif t["fmt"] == "servers":
        data.setdefault("servers", {})[SERVER_NAME] = {"type": "stdio", **spec}
    else:
        data.setdefault("mcpServers", {})[SERVER_NAME] = {"type": "stdio", **spec} if t["id"].startswith("claude-code") else spec
    write_json(f, data, backup_dir)


def agent_disconnect(t: dict, backup_dir: Path) -> None:
    f = Path(t["file"])
    if not f.exists():
        return
    if t["fmt"] == "toml":
        f.write_text(_TOML_RE.sub("", f.read_text(encoding="utf-8")), encoding="utf-8")
        return
    data = read_json(f, {}) or {}
    key = {"opencode": "mcp", "servers": "servers"}.get(t["fmt"], "mcpServers")
    if SERVER_NAME in (data.get(key) or {}):
        del data[key][SERVER_NAME]
        write_json(f, data, backup_dir)
