"""BAS Асистент — «Пульт»: вікно налаштувань, журналу й підтвердження запитів.

Нативне вікно (pywebview + WebView2), інтерфейс — ui/index.html, звʼязок із Python — через js_api.
Мережевих портів не відкриває. Усе, що робиться тут, — дії людини (зокрема підтвердження запитів асистента).

Запуск: pythonw panel.py [--page=requests] [--config=<шлях до налаштувань>]
"""
from __future__ import annotations

import csv
import ctypes
import datetime as dt
import functools
import importlib.util
import json
import os
import re
import subprocess
import sys
import threading
import winreg
from pathlib import Path

import webview

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "bridge"))
for _a in sys.argv[1:]:  # ярлик передає шлях до налаштувань явно
    if _a.startswith("--config="):
        os.environ["BAS_ASSISTANT_CONFIG"] = _a.split("=", 1)[1]
import bas_config as bc  # noqa: E402
import bas_guard  # noqa: E402
import bas_project  # noqa: E402
import bas_snapshot  # noqa: E402
import bas_tools  # noqa: E402

BRIDGE = ROOT / "bridge" / "bas_bridge.py"
EXEC_EPF = ROOT / "bridge" / "epf" / "build" / "BASAssistantExec.epf"
UI = HERE / "ui" / "index.html"
CONNECTOR_CLSID = "{181E893D-73A4-4722-B61D-D604B3D67D47}"
NO_WINDOW = 0x08000000
VERSION = (ROOT / "VERSION").read_text(encoding="utf-8").strip() if (ROOT / "VERSION").exists() else "dev"


def python_exe() -> str:
    exe = Path(sys.executable)
    return str(exe.with_name("python.exe")) if exe.name.lower() == "pythonw.exe" else str(exe)


TITLE = "BAS Асистент — Пульт"


def _side_file(suffix: str) -> Path:
    p = bc.config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    return p.with_name(p.name + suffix)


def single_instance(page: str):
    """Одне вікно Пульта на ці налаштування. Якщо вже відкрито — показати його на потрібній сторінці (None)."""
    import msvcrt
    f = open(_side_file(".panel.lock"), "a+b")  # noqa: SIM115 — тримаємо відкритим, поки працює Пульт
    try:
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        return f
    except OSError:
        f.close()
    _side_file(".panel.goto").write_text(page, encoding="utf-8")
    u = ctypes.windll.user32
    u.FindWindowW.restype = ctypes.c_void_p
    hwnd = ctypes.c_void_p(u.FindWindowW(None, TITLE))
    if hwnd:
        if u.IsIconic(hwnd):
            u.ShowWindow(hwnd, 9)  # SW_RESTORE
        u.SetForegroundWindow(hwnd)
        u.FlashWindow(hwnd, True)
    return None


def locked(fn):
    """Дія змінює налаштування: читання, перевірка й запис — під спільним із Мостом блокуванням."""
    @functools.wraps(fn)
    def wrap(*a, **kw):
        try:
            with bc.locked():
                return fn(*a, **kw)
        except bc.ConfigError as e:
            return fail(e)
    return wrap


MODULES = ("mcp", "win32com", "comtypes", "webview")  # webview — сам Пульт, решта — Міст


def sandbox_copies(module: str) -> list[Path]:
    """Копії бібліотеки в пісочницях програм із Microsoft Store (напр. Claude Desktop).

    Такій програмі Windows підміняє %APPDATA% власною папкою. Бібліотеку, яку встановив агент усередині Claude,
    Міст бачить, а Пульт, відкритий ярликом, — ні.
    """
    import site
    try:
        rel = Path(site.getusersitepackages()).relative_to(os.environ["APPDATA"])
    except (KeyError, ValueError):
        return []
    root = Path(os.environ.get("LOCALAPPDATA", "")) / "Packages"
    return [p for p in root.glob(f"*/LocalCache/Roaming/{rel.as_posix()}/{module}") if p.is_dir()]


def check_modules() -> tuple[list[str], list[str]]:
    """(бібліотеки, яких не бачить цей процес; бібліотеки, які він бачить лише з пісочниці)."""
    import importlib.machinery
    import site
    importlib.invalidate_caches()  # бібліотеку могли щойно встановити
    user = os.path.normcase(site.getusersitepackages())
    main_paths = [p for p in sys.path if os.path.normcase(p) != user]  # без особистої папки бібліотек
    missing, boxed = [], []
    for m in MODULES:
        spec = importlib.util.find_spec(m)
        if spec is None:
            missing.append(m)
            continue
        if importlib.machinery.PathFinder.find_spec(m, main_paths):
            continue  # є в основній папці — видно й поза пісочницею
        where = Path(spec.origin).parent if spec.origin else Path(next(iter(spec.submodule_search_locations)))
        try:
            if any(os.path.samefile(where, c) for c in sandbox_copies(m)):
                boxed.append(m)
        except OSError:
            pass
    return missing, boxed


def pip_command() -> str:
    """Команда PowerShell саме для Python цього Пульта: в основну папку Python, а не в особисту в %APPDATA%."""
    def q(s) -> str:
        return "'" + str(s).replace("'", "''") + "'"
    return f"& {q(python_exe())} -s -m pip install --no-user -r {q(ROOT / 'requirements.txt')}"


def pip_console() -> list[str]:
    """Видиме вікно PowerShell: виконує pip_command() і лишається відкритим, щоб було видно результат."""
    script = (f"{pip_command()}; $c = $LASTEXITCODE; Write-Host ''; "
              "if ($c -eq 0) { Write-Host 'Готово. Бібліотеки встановлено.' -ForegroundColor Green } "
              "else { Write-Host ('Не вдалося встановити, код ' + $c + '. Текст помилки вище.') -ForegroundColor Red }; "
              "$null = Read-Host 'Натисніть Enter, щоб закрити вікно'; exit $c")
    return ["powershell.exe", "-NoProfile", "-Command", script]


def ok(**kw) -> dict:
    return {"ok": True, **kw}


def fail(e) -> dict:
    return {"ok": False, "error": str(e)}


def read_launcher(f: Path) -> list[dict]:
    """ibases.v8i → [{name, type, path | server, ref}]. Вебклієнти й порожні групи пропускаємо."""
    try:
        text = f.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return []
    out, name = [], ""
    for ln in text.splitlines():
        if ln.startswith("[") and ln.rstrip().endswith("]"):
            name = ln.strip()[1:-1]
        elif ln.lower().startswith("connect="):
            conn = {k.lower(): x for k, x in re.findall(r'(\w+)="([^"]*)"', ln)}
            if conn.get("file"):
                out.append({"name": name, "type": "file", "path": conn["file"]})
            elif conn.get("srvr") and conn.get("ref"):
                out.append({"name": name, "type": "server", "server": conn["srvr"], "ref": conn["ref"]})
    return out


class Api:
    def __init__(self, page: str = "bases") -> None:
        self._window = None
        self._page = page
        self._jobs: dict[str, dict] = {}

    # ───── загальне ─────
    def _ctx(self):
        cfg, path = bc.load()
        return cfg, path, bc.load_registry(cfg, path)

    def _goto(self) -> str:
        """Сторінка, яку попросив відкрити інший запуск Пульта (одноразово)."""
        f = _side_file(".panel.goto")
        try:
            page = f.read_text(encoding="utf-8").strip() if f.exists() else ""
            f.unlink(missing_ok=True)
            return page
        except OSError:
            return ""

    def start_page(self) -> str:
        return self._page

    def state(self) -> dict:
        try:
            cfg, path, reg = self._ctx()
            last = {}
            for ev in bc.read_journal(cfg, path, 5000):
                b = ev.get("base")
                if b and ev.get("ts", "") > last.get(b, ""):
                    last[b] = ev["ts"]
            bases = []
            for bid in cfg["bases"]:
                v = bc.base_view(cfg, reg, bid)
                v["last"] = last.get(bid, "")
                v["conflict"] = bc.role_conflict(cfg, reg, bid)
                bases.append(v)
            unlinked = [{k: d.get(k, "") for k in ("id", "name", "type", "path", "server", "ref", "user")}
                        for d in reg["databases"] if d["id"] not in cfg["bases"]]
            pending = [r for r in bc.load_requests(cfg, path) if r["status"] == "pending" and not bc.stale_reason(cfg, reg, r)]
            return ok(pending_ids=[r["id"] for r in pending], goto=self._goto(), config=str(path), data_dir=str(bc.data_dir(cfg, path)), bases=bases, unlinked=unlinked,
                      servers=cfg["servers"], pending=len(pending), version=VERSION,
                      default_v8path=bc.default_v8path(reg))
        except Exception as e:  # noqa: BLE001
            return fail(f"Не вдалося прочитати налаштування: {e}")

    # ───── перевірка підключення ─────
    def _probe(self, db: dict) -> dict:
        try:
            p = subprocess.run([python_exe(), "-E", str(HERE / "probe.py")], input=json.dumps(db, ensure_ascii=False).encode("utf-8"),
                               capture_output=True, timeout=180, creationflags=NO_WINDOW)
            out = p.stdout.decode("utf-8", "replace").strip()
            if not out:
                return fail(p.stderr.decode("utf-8", "replace")[-800:] or "перевірка не повернула результату")
            return json.loads(out)
        except subprocess.TimeoutExpired:
            return fail("1С не відповіла за 3 хвилини")
        except Exception as e:  # noqa: BLE001
            return fail(e)

    def _db(self, reg: dict, bid: str) -> dict | None:
        d = next((x for x in reg["databases"] if x["id"] == bid), None)
        return {**d, "v8path": d.get("v8path") or bc.default_v8path(reg)} if d else None

    def test_base(self, bid: str) -> dict:
        cfg, path, reg = self._ctx()
        db = self._db(reg, bid)
        if not db:
            return fail("бази немає в реєстрі підключень")
        jobs_off = bool((cfg["bases"].get(bid) or {}).get("jobs_off"))  # після оновлення з архіву завдання ще не вимкнено
        res = self._probe({**db, "disable_jobs": jobs_off})
        if res.get("ok"):
            res["checked"] = dt.datetime.now().isoformat(timespec="seconds")
            with bc.locked():  # перевірка триває до 3 хв: записуємо у свіжі налаштування і лише для тієї самої бази
                fresh, fpath, freg = self._ctx()
                same = [(self._db(freg, bid) or {}).get(k) == db.get(k) for k in bc.IDENTITY_FIELDS]
                if bid in fresh["bases"] and all(same):
                    old = (fresh["bases"][bid].get("info") or {}).get("safe_mode")
                    fresh["bases"][bid]["info"] = {k: res.get(k) for k in ("config", "synonym", "version", "platform",
                                                                           "compatibility", "forms", "checked")}
                    if old:
                        fresh["bases"][bid]["info"]["safe_mode"] = old
                    if jobs_off and isinstance(res.get("jobs_disabled"), int):
                        fresh["bases"][bid].pop("jobs_off", None)
                    bc.save(fresh, fpath)
        return res

    def test_new(self, form: dict) -> dict:
        cfg, path, reg = self._ctx()
        old = self._db(reg, form.get("id") or "") or {}
        db = {"id": form.get("id") or "new", "type": form.get("type", "file"), "path": form.get("path", ""),
              "server": form.get("server", ""), "ref": form.get("ref", ""), "user": form.get("user", ""),
              "password": form.get("password") or old.get("password", ""),
              "v8path": form.get("v8path") or old.get("v8path") or bc.default_v8path(reg)}
        return self._probe(db)

    def launcher_bases(self) -> dict:
        """Бази зі списку запуску 1С цього користувача Windows: щоб у майстрі вибирати, а не вписувати шлях."""
        return ok(bases=read_launcher(Path(os.environ.get("APPDATA", "")) / "1C" / "1CEStart" / "ibases.v8i"))

    # ───── бази (дії людини — застосовуються одразу) ─────
    @locked
    def save_base(self, form: dict) -> dict:
        try:
            bid = str(form.get("id", "")).strip().lower()
            cfg, path, reg = self._ctx()
            is_new = bool(form.get("is_new"))
            fields = bc.REG_FIELDS + bc.PROF_FIELDS + bc.DEV_FIELDS
            bc.validate({k: v for k, v in form.items() if k in fields}, bid if is_new else None)
            if is_new and bid in cfg["bases"]:
                return fail(f"База «{bid}» уже підключена до асистента.")
            prod = form.get("prod") is True
            if (form.get("copy") is True) == prod:
                return fail("Вкажіть, що це за база: копія чи робоча.")
            if prod:
                form = {**form, **bc.effective({**form, "prod": True})}
            if form.get("type") == "file" and not form.get("path"):
                return fail("Вкажіть каталог бази.")
            if form.get("type") == "server":
                if not form.get("server") or not form.get("ref"):
                    return fail("Вкажіть сервер 1С та імʼя бази на сервері.")
                if not prod and form["server"].lower() not in [s.lower() for s in cfg["servers"]] and not form.get("allow_server"):
                    return fail(f"Сервер «{form['server']}» ще не дозволений. Поставте позначку, що на ньому лише копії.")
            if form.get("run_epf", "off") not in ("", "off") and not form.get("exchange_dir"):
                form["exchange_dir"] = str(Path(form.get("project_dir") or bc.default_project_dir(cfg, bid)) / "exchange")
            ch = {k: form[k] for k in fields if k in form}
            if not ch.get("password"):
                ch.pop("password", None)
            bc.apply(cfg, reg, bid, ch)
            clash = bc.role_conflict(cfg, reg, bid)
            if clash:
                return fail(f"Не збережено: {clash}. Одна база не може бути і копією, і робочою.")
            if form.get("info"):
                cfg["bases"][bid]["info"] = form["info"]
            bc.save_registry(cfg, path, reg)
            bc.save(cfg, path)
            bc.append_journal({"tool": "panel_save_base", "base": bid, "changes": {k: v for k, v in ch.items() if k != "password"}})
            return ok()
        except Exception as e:  # noqa: BLE001
            return fail(e)

    @locked
    def remove_base(self, bid: str) -> dict:
        cfg, path, _ = self._ctx()
        if bc.remove(cfg, bid):
            bc.save(cfg, path)
            bc.append_journal({"tool": "panel_remove_base", "base": bid})
        return ok()

    def browse_folder(self) -> str:
        kind = getattr(getattr(webview, "FileDialog", None), "FOLDER", None) or webview.FOLDER_DIALOG
        res = self._window.create_file_dialog(kind)
        return res[0] if res else ""

    def open_path(self, p: str) -> dict:
        if p and Path(p).exists():
            os.startfile(p)  # noqa: S606 — відкрити каталог у провіднику
            return ok()
        return fail("каталогу немає")

    # ───── дії з базою: Конфігуратор, 1С, вивантаження, файли проєкту ─────
    def _v8_args(self, db: dict) -> list[str]:
        exe = str(Path(db["v8path"]) / "1cv8.exe")
        conn = ["/S", f'{db["server"]}\\{db["ref"]}'] if db.get("type") == "server" else ["/F", db["path"]]
        auth = (["/N", db["user"]] if db.get("user") else []) + (["/P", db["password"]] if db.get("password") else [])
        return [exe, *conn, *auth]

    def launch(self, bid: str, mode: str) -> dict:
        cfg, path, reg = self._ctx()
        db = self._db(reg, bid)
        if not db or not cfg["bases"].get(bid, {}).get("copy"):
            return fail("база не підтверджена як копія")
        if mode not in ("DESIGNER", "ENTERPRISE"):
            return fail("невідомий режим")
        args = self._v8_args(db)
        # копія не повинна сама обмінюватися з іншими базами чи слати пошту, поки в ній працюють
        jobs = ["/AllowExecuteScheduledJobs", "-Off"] if mode == "ENTERPRISE" else []
        subprocess.Popen([args[0], mode, *args[1:], *jobs], close_fds=True)
        bc.append_journal({"tool": "panel_launch", "base": bid, "mode": mode})
        return ok()

    def dump_config(self, bid: str) -> dict:
        """Вивантаження конфігурації в XML (у фоні); стан — через job_status."""
        cfg, path, reg = self._ctx()
        db = self._db(reg, bid)
        v = bc.base_view(cfg, reg, bid)
        if not db or not v["copy"]:
            return fail("база не підтверджена як копія")
        if v["config_access"] == "none":
            return fail("для цієї бази роботу з конфігурацією вимкнено (Доступ → Конфігурація)")
        if not v["project_dir"]:
            return fail("спершу вкажіть робочу папку проєкту (вкладка «Розробка»)")
        out = Path(v["project_dir"]) / "src" / "cf"
        problem = bas_guard.local_changes_error(out)
        if problem:
            return fail(problem)
        out.mkdir(parents=True, exist_ok=True)
        log = Path(v["project_dir"]) / "dump.log"
        args = self._v8_args(db)
        cmd = [args[0], "DESIGNER", *args[1:], "/DisableStartupDialogs", "/DumpConfigToFiles", str(out), "/Out", str(log)]
        job = {"id": f"dump-{bid}", "state": "running", "started": dt.datetime.now().isoformat(timespec="seconds"), "dir": str(out)}
        self._jobs[job["id"]] = job

        def run():
            try:
                p = subprocess.run(cmd, capture_output=True, timeout=3600)
                text = log.read_text(encoding="utf-8-sig", errors="replace") if log.exists() else ""
                job.update(state="done" if p.returncode == 0 else "error", log=text[-2000:], code=p.returncode)
            except Exception as e:  # noqa: BLE001
                job.update(state="error", log=str(e))
            bc.append_journal({"tool": "panel_dump_config", "base": bid, "result": job["state"]})

        threading.Thread(target=run, daemon=True).start()
        return ok(job=job["id"])

    # ───── знімки файлових баз ─────
    def snapshots(self, bid: str) -> dict:
        try:
            cfg, path, reg = self._ctx()
            v = bc.base_view(cfg, reg, bid)
            if v["type"] == "server":
                return ok(server=True, note=bas_snapshot.SERVER_TEXT, snapshots=[])
            snaps = [{**{k: s.get(k) for k in ("id", "created", "note", "keep", "auto", "version")},
                      "size": bas_snapshot._gb(s.get("size", 0))} for s in bas_snapshot.listing(cfg, v)]
            job = self._jobs.get(f"snap-{bid}") or {}
            return ok(snapshots=snaps, dir=str(bas_snapshot.root(cfg, v)), prod=bool(v["prod"]),
                      size=bas_snapshot._gb(bas_snapshot.db_file(v).stat().st_size),
                      job={k: x for k, x in job.items() if k != "id"})
        except Exception as e:  # noqa: BLE001
            return {**fail(e), "snapshots": []}

    def pick_archive(self) -> str:
        kind = getattr(getattr(webview, "FileDialog", None), "OPEN", None) or webview.OPEN_DIALOG
        res = self._window.create_file_dialog(kind, file_types=("База 1С або її вивантаження (*.1CD;*.dt)",))
        return res[0] if res else ""

    def delete_snapshot(self, bid: str, sid: str) -> dict:
        try:
            cfg, path, reg = self._ctx()
            bas_snapshot.delete(cfg, bc.base_view(cfg, reg, bid), sid)
            bc.append_journal({"tool": "panel_snapshot_delete", "base": bid, "snapshot": sid})
            return ok()
        except Exception as e:  # noqa: BLE001
            return fail(e)

    def snapshot_run(self, bid: str, action: str, arg: str = "") -> dict:
        """create (arg — примітка) | restore (arg — знімок) | refresh (arg — файл архіву). У фоні; стан — у snapshots()."""
        try:
            cfg, path, reg = self._ctx()
            v, db = bc.base_view(cfg, reg, bid), self._db(reg, bid)
            if action not in ("create", "restore", "refresh"):
                return fail("невідома дія")
            if not (v["copy"] or (v["prod"] and action == "create")):
                return fail("повертати й оновлювати можна лише копію")
            if (self._jobs.get(f"snap-{bid}") or {}).get("state") == "running":
                return fail("попередня дія зі знімками ще триває")
            f = bas_snapshot.db_file(v)
            if action == "refresh":
                bas_snapshot.check_source(v, arg)
        except Exception as e:  # noqa: BLE001
            return fail(e)
        job = {"id": f"snap-{bid}", "state": "running", "action": action, "stage": "звільнення бази", "percent": 0}
        self._jobs[job["id"]] = job

        def progress(stage: str, done: int, total: int) -> None:
            job.update(stage=stage, percent=done * 100 // total if total > 1 else 0)

        def flag(on: bool) -> None:  # завдання свіжої копії вимкне перше ж підключення, навіть якщо Пульт закриють
            with bc.locked():
                c, p = bc.load()
                if on:
                    c["bases"][bid]["jobs_off"] = True
                else:
                    c["bases"][bid].pop("jobs_off", None)
                bc.save(c, p)

        def run() -> None:
            try:
                bas_snapshot.wait_free(cfg, path, bid, f)
                if action == "create":
                    m = bas_snapshot.create(cfg, v, arg, False, False, progress)
                    job["result"] = f"Знімок зроблено ({bas_snapshot._gb(m['size'])})"
                elif action == "restore":
                    bas_snapshot.restore(cfg, v, arg, progress)
                    job["result"] = "Базу повернуто. Попередній стан лишився знімком"
                else:
                    had = bool((cfg["bases"].get(bid) or {}).get("jobs_off"))
                    flag(True)
                    try:
                        bas_snapshot.refresh(cfg, v, arg, str(Path(db["v8path"]) / "1cv8.exe"), progress)
                    except Exception:
                        flag(had)
                        raise
                    job["stage"] = "вимкнення регламентних завдань"
                    r = self._probe({**db, "disable_jobs": True})
                    if r.get("ok") and isinstance(r.get("jobs_disabled"), int):
                        flag(False)
                        job["result"] = f"Копію оновлено. Вимкнено регламентних завдань: {r['jobs_disabled']}"
                    else:
                        job["warning"] = ("Копію оновлено, але регламентні завдання ще не вимкнено: "
                                          + str(r.get("jobs_disabled") or r.get("error"))[:300]
                                          + ". Не відкривайте її поза Пультом. Якщо в архіві інший користувач або пароль, вкажіть їх у "
                                            "«Налаштувати» і натисніть «Перевірити підключення».")
                job["state"] = "done"
            except Exception as e:  # noqa: BLE001
                job.update(state="error", error=str(e))
            bc.append_journal({"tool": f"panel_snapshot_{action}", "base": bid, "result": job["state"],
                               **({"arg": arg} if arg else {}), **{k: job[k] for k in ("error", "warning") if job.get(k)}})

        threading.Thread(target=run, daemon=True).start()
        return ok()

    def detect_markers(self, bid: str) -> dict:
        """Маркери й префікс доробок — з коду XML-вивантаження бази."""
        cfg, path, reg = self._ctx()
        src = Path(bc.base_view(cfg, reg, bid)["project_dir"]) / "src" / "cf"
        if not src.exists():
            return fail("спершу вивантажте конфігурацію (меню бази → «Вивантажити XML»)")
        return ok(**bas_project.detect_markers(src))

    def job_status(self, jid: str) -> dict:
        return self._jobs.get(jid) or {"state": "unknown"}

    def generate_project(self, bid: str) -> dict:
        try:
            cfg, path, reg = self._ctx()
            return ok(**bas_project.generate(cfg, path, reg, bid, python_exe(), BRIDGE))
        except Exception as e:  # noqa: BLE001
            return fail(e)

    # ───── запити асистента на дозвіл ─────
    def requests(self) -> dict:
        try:
            with bc.locked():
                cfg, path, reg = self._ctx()
                reqs = bc.refresh_requests(cfg, path, reg)
            return ok(requests=sorted(reqs, key=lambda r: r["ts"], reverse=True)[:100])
        except Exception as e:  # noqa: BLE001
            return {**fail(e), "requests": []}

    def resolve_request(self, rid: str, approve: bool, extra: dict | None = None) -> dict:
        try:
            extra = {k: v for k, v in (extra or {}).items() if v not in ("", None) and k in ("password", "user")}
            return ok(request=bc.resolve_request(rid, bool(approve), extra))
        except Exception as e:  # noqa: BLE001
            return fail(e)

    # ───── журнал ─────
    def log(self, limit: int = 2000) -> dict:
        try:
            cfg, path = bc.load()
            return ok(events=bc.read_journal(cfg, path, limit), files=[str(f) for f in bc.journal_files(cfg, path)])
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e), "events": []}

    def export_log(self) -> dict:
        kind = getattr(getattr(webview, "FileDialog", None), "SAVE", None) or webview.SAVE_DIALOG
        res = self._window.create_file_dialog(kind, save_filename=f"BAS-Асистент-журнал-{dt.date.today()}.csv")
        if not res:
            return {"ok": False}
        p = res if isinstance(res, str) else res[0]
        cfg, path = bc.load()
        with open(p, "w", encoding="utf-8-sig", newline="") as f:  # BOM — щоб Excel відкрив кирилицю
            w = csv.writer(f, delimiter=";")
            w.writerow(["Час", "База", "Дія", "Код / запит", "Результат", "Помилка"])
            for e in bc.read_journal(cfg, path, 100000):
                w.writerow([e.get("ts", ""), e.get("base", ""), e.get("tool", ""), e.get("code") or e.get("query") or e.get("object", ""),
                            e.get("result") or e.get("rows", ""), e.get("error", "")])
        return ok(path=p)

    # ───── налаштування: каталог даних, сервери, ліміти ─────
    def settings(self) -> dict:
        cfg, path = bc.load()
        return ok(config=str(path), data_dir=str(bc.data_dir(cfg, path)), registry=str(bc.registry_path(cfg, path)),
                  snapshots_dir=cfg.get("snapshots_dir") or "", snapshots_keep=int(cfg.get("snapshots_keep") or bas_snapshot.KEEP_DEFAULT),
                  servers=cfg["servers"], limits=cfg["limits"], has_data_dir=bool(cfg.get("data_dir")),
                  install_dir=str(ROOT), version=VERSION)

    @locked
    def save_settings(self, form: dict) -> dict:
        try:
            cfg, path = bc.load()
            servers = [s.strip() for s in form.get("servers", []) if s.strip()]
            cfg["servers"] = list(dict.fromkeys(servers))
            lim = form.get("limits") or {}
            cfg["limits"] = {"rows": max(1, min(int(lim.get("rows", 200)), 5000)),
                             "cell_chars": max(50, min(int(lim.get("cell_chars", 500)), 20000))}
            sdir = str(form.get("snapshots_dir") or "").strip()
            if sdir and not Path(sdir).is_absolute():
                return fail("Каталог знімків: потрібен повний шлях, наприклад E:\\Знімки")
            cfg["snapshots_dir"] = sdir
            cfg["snapshots_keep"] = max(1, min(int(form.get("snapshots_keep") or bas_snapshot.KEEP_DEFAULT), 20))
            bc.save(cfg, path)
            bc.append_journal({"tool": "panel_settings", "servers": cfg["servers"], "limits": cfg["limits"]})
            return ok()
        except Exception as e:  # noqa: BLE001
            return fail(e)

    @locked
    def move_data_dir(self, new_dir: str) -> dict:
        """Переносить налаштування, журнал і запити в новий каталог даних і перепідключає агентів."""
        try:
            new = Path(new_dir)
            cfg, path = bc.load()
            old_data = bc.data_dir(cfg, path)
            if cfg.get("data_dir") and new.resolve() == old_data.resolve():
                return fail("це вже поточний каталог даних")
            new.mkdir(parents=True, exist_ok=True)
            bc.freeze_project_dirs(cfg)  # проєкти лишаються, де були
            new_cfg = json.loads(json.dumps(cfg))
            new_cfg["data_dir"] = str(new)
            reg_old = bc.registry_path(cfg, path)
            if reg_old.name == "bases.json" and reg_old.parent.resolve() == old_data.resolve():
                bc.write_json(new / "bases.json", bc.read_json(reg_old, {"databases": []}))
                new_cfg["registry"] = str(new / "bases.json")
                bc.move_secrets(reg_old, new / "bases.json")
            months: dict[str, list[str]] = {}
            for e in sorted(bc.read_journal(cfg, path, 10**7), key=lambda x: x.get("ts", "")):
                months.setdefault(e.get("ts", "")[:7] or "unknown", []).append(json.dumps(e, ensure_ascii=False))
            (new / "journal").mkdir(exist_ok=True)
            for m, lines in months.items():
                f = new / "journal" / f"{m}.jsonl"
                existing = set(f.read_text(encoding="utf-8").splitlines()) if f.exists() else set()
                with open(f, "a", encoding="utf-8") as fh:
                    for ln in lines:
                        if ln not in existing:
                            fh.write(ln + "\n")
            reqs = bc.load_requests(cfg, path)
            if reqs:
                bc.write_json(new / "requests.json", reqs)
            new_path = new / "config.json"
            bc.write_json(new_path, new_cfg, new / "backups")
            if path.exists() and path.resolve() != new_path.resolve():
                bc.write_json(path, {"moved_to": str(new_path), "note": "Налаштування BAS Асистента перенесено"}, new / "backups")
            bc.write_json(bc.LOCATION_FILE, {"config": str(new_path)})
            os.environ["BAS_ASSISTANT_CONFIG"] = str(new_path)
            reconnected = self._reconnect_all()
            bc.append_journal({"tool": "panel_move_data_dir", "from": str(old_data), "to": str(new)})
            return ok(config=str(new_path), reconnected=reconnected)
        except Exception as e:  # noqa: BLE001
            return fail(e)

    # ───── агенти ─────
    def _spec(self) -> dict:
        return bc.server_spec(python_exe(), BRIDGE, bc.config_path())

    def agents(self) -> dict:
        cfg, path = bc.load()
        spec, out = self._spec(), []
        for t in bc.agent_targets(cfg):
            err = ""
            try:
                e = bc.agent_entry(t)
            except Exception as ex:  # noqa: BLE001
                e, err = None, f"не вдалося прочитати файл: {ex}"
            current = bool(e) and (e.get("args") or [None])[-1:] == spec["args"][-1:] \
                and (e.get("env") or {}).get("BAS_ASSISTANT_CONFIG") == spec["env"]["BAS_ASSISTANT_CONFIG"]
            out.append({"id": t["id"], "app": t["app"], "project": t.get("project", ""), "file": str(t["file"]),
                        "installed": t["installed"], "connected": bool(e), "current": current, "error": err})
        manual = json.dumps({"mcpServers": {bc.SERVER_NAME: spec}}, ensure_ascii=False, indent=2)
        return ok(targets=out, manual=manual)

    def agent_connect(self, tid: str) -> dict:
        cfg, path = bc.load()
        t = next((x for x in bc.agent_targets(cfg) if x["id"] == tid), None)
        if not t:
            return fail("невідомий агент")
        try:
            bc.agent_connect(t, self._spec(), bc.data_dir(cfg, path) / "backups")
            bc.append_journal({"tool": "panel_agent_connect", "agent": tid})
            return ok()
        except Exception as e:  # noqa: BLE001
            return fail(e)

    def agent_disconnect(self, tid: str) -> dict:
        cfg, path = bc.load()
        t = next((x for x in bc.agent_targets(cfg) if x["id"] == tid), None)
        if not t:
            return fail("невідомий агент")
        bc.agent_disconnect(t, bc.data_dir(cfg, path) / "backups")
        bc.append_journal({"tool": "panel_agent_disconnect", "agent": tid})
        return ok()

    def _reconnect_all(self) -> list[str]:
        cfg, path = bc.load()
        done = []
        for t in bc.agent_targets(cfg):
            try:
                if bc.agent_entry(t):
                    bc.agent_connect(t, self._spec(), bc.data_dir(cfg, path) / "backups")
                    done.append(t["app"] + (f" ({t['project']})" if t.get("project") else ""))
            except Exception:  # noqa: BLE001
                pass
        return done

    def add_project(self) -> dict:
        folder = self.browse_folder()
        if not folder:
            return {"ok": False}
        with bc.locked():  # після вибору папки: вікно вибору може бути відкрите довго
            cfg, path = bc.load()
            if folder not in cfg["agents"]["projects"]:
                cfg["agents"]["projects"].append(folder)
                bc.save(cfg, path)
        return ok()

    @locked
    def remove_project(self, folder: str) -> dict:
        cfg, path = bc.load()
        if folder in cfg["agents"]["projects"]:
            cfg["agents"]["projects"].remove(folder)
            bc.save(cfg, path)
        return ok()

    # ───── стан системи ─────
    def health(self) -> dict:
        checks = []

        def add(st, name, text, fix=None, cmd=""):
            checks.append({"st": st, "name": name, "text": text, "fix": fix, "cmd": cmd})

        try:
            cfg, path = bc.load()
            reg = bc.load_registry(cfg, path)
            add("ok" if path.exists() else "warn", "Налаштування асистента",
                str(path) if path.exists() else f"Файлу ще немає. Він зʼявиться після додавання першої бази ({path})")
            pending = len([r for r in bc.load_requests(cfg, path) if r["status"] == "pending" and not bc.stale_reason(cfg, reg, r)])
            if pending:
                add("warn", "Запити асистента", f"Чекають вашого рішення: {pending}", {"action": "goto", "arg": "requests", "label": "Переглянути"})
        except Exception as e:  # noqa: BLE001
            add("err", "Налаштування асистента", f"Файл пошкоджено: {e}")
            cfg, reg = {"bases": {}}, {"databases": []}

        v8 = bc.default_v8path(reg)
        if v8 and (Path(v8) / "1cv8.exe").exists():
            add("ok", "Платформа 1С / BAS", v8)
        else:
            add("err", "Платформа 1С / BAS", "Не знайдено 1cv8.exe. Встановіть платформу або вкажіть шлях у налаштуваннях бази.")

        try:
            with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, rf"CLSID\{CONNECTOR_CLSID}\InprocServer32") as k:
                dll = winreg.QueryValue(k, None)
            if not Path(dll).exists():
                add("err", "COM-компонента (comcntr.dll)", f"Зареєстрована, але файлу немає: {dll}.", {"action": "register_com", "label": "Зареєструвати"})
            elif v8 and Path(dll).parent.resolve() != Path(v8).resolve():
                add("warn", "COM-компонента (comcntr.dll)", f"Зареєстрована інша версія: {dll}. Працює, але краще зареєструвати з {v8}.",
                    {"action": "register_com", "label": "Зареєструвати поточну"})
            else:
                add("ok", "COM-компонента (comcntr.dll)", dll)
        except OSError:
            add("err", "COM-компонента (comcntr.dll)", "Не зареєстрована, тому асистент не зможе підключатися до баз.",
                {"action": "register_com", "label": "Зареєструвати"})

        missing, boxed = check_modules()
        if missing:
            inside = [m for m in missing if sandbox_copies(m)]
            add("err", "Python і бібліотеки", f"Бракує: {', '.join(missing)}. "
                + (f"Є лише в пісочниці програми з Microsoft Store, напр. Claude ({', '.join(inside)}): агент їх бачить, "
                   "а Пульт із ярлика не бачить. " if inside else "")
                + "Натисніть «Встановити»: відкриється PowerShell і встановить бібліотеки. Потрібен інтернет, "
                  "права адміністратора зазвичай не потрібні.",
                {"action": "install_python", "label": "Встановити"}, cmd=pip_command())
        elif boxed:
            add("warn", "Python і бібліотеки", f"Цей Пульт відкрито з пісочниці, напр. із Claude. Лише в ній є: {', '.join(boxed)}. "
                "Якщо відкрити Пульт ярликом, він їх не побачить. Закрийте це вікно, відкрийте Пульт ярликом "
                "і натисніть там «Встановити» (звідси бібліотеки могли б знову потрапити в пісочницю).")
        else:
            add("ok", "Python і бібліотеки", f"Python {sys.version.split()[0]}, mcp, pywin32, comtypes, pywebview")
        add("ok" if EXEC_EPF.exists() else "err", "Обробка-виконавець",
            "BASAssistantExec.epf на місці" if EXEC_EPF.exists() else f"Немає {EXEC_EPF}. Без цієї обробки не працює зміна даних")

        if any(d.get("type") == "server" for d in reg.get("databases", []) if d["id"] in cfg.get("bases", {})):
            for svc in self._services():
                add("ok" if svc["running"] else "warn", f"Служба «{svc['display']}»", "Працює" if svc["running"] else "Зупинена, тому серверні бази зараз недоступні.",
                    None if svc["running"] else {"action": "start_service", "arg": svc["name"], "label": "Запустити службу"})

        tools = bc.dev_tools(cfg)
        add("ok" if tools["cc_skills"] else "warn", "Скіли 1С (cc-1c-skills)",
            tools["cc_skills"] or "Не встановлено. Без них агент не має інструментів для метаданих, форм, розширень, EPF і СКД.",
            None if tools["cc_skills"] else {"action": "install_cc_skills", "label": "Встановити"})
        if tools["cc_skills"]:
            st = tools.get("cc_patch", "")
            good = st in ("накладено", "не потрібне (є в cc-1c-skills)")
            add("ok" if good else "warn", "Виправлення Мосту для скілів 1С",
                f"Спільні картинки у формах обробок (збирання EPF): {st}" + ("" if good else
                ". Без нього обробки з картинками конфігурації не збираються. Міст накладе його при наступному "
                "збиранні обробки або після «Встановити» скілів знову."))
        add("ok" if tools["java"] else "warn", "Java (для BSL Language Server)",
            tools["java"] or "Не знайдено. Потрібна для перевірки коду BSL Language Server.",
            None if tools["java"] else {"action": "install_java", "label": "Встановити"})
        add("ok" if tools["bsl_ls"] else "warn", "BSL Language Server",
            tools["bsl_ls"] or "Не знайдено. Це обовʼязкова перевірка коду після правок.",
            None if tools["bsl_ls"] else {"action": "install_bsl_ls", "label": "Завантажити"})

        ag = [t for t in self.agents()["targets"] if t["connected"]]
        if not ag:
            add("warn", "Агенти", "Асистент не підключений до жодного агента (Claude, Cursor, OpenCode…).", {"action": "goto", "arg": "agents", "label": "Підключити"})
        else:
            stale = [t["app"] for t in ag if not t["current"]]
            add("warn" if stale else "ok", "Агенти", ", ".join(sorted({t["app"] for t in ag}))
                + (f". Застарілі налаштування: {', '.join(stale)}" if stale else ""),
                {"action": "goto", "arg": "agents", "label": "Виправити"} if stale else None)
        return {"checks": checks}

    def _services(self) -> list[dict]:
        import win32service
        out = []
        scm = win32service.OpenSCManager(None, None, win32service.SC_MANAGER_ENUMERATE_SERVICE)
        try:
            for name, display, status in win32service.EnumServicesStatus(scm, win32service.SERVICE_WIN32, win32service.SERVICE_STATE_ALL):
                n = name.lower()
                if (n == "mssqlserver" or n.startswith("mssql$") or n.startswith("postgresql")
                        or re.match(r"(1c:enterprise|baf) .*server agent", n)):
                    out.append({"name": name, "display": display, "running": status[1] == win32service.SERVICE_RUNNING})
        finally:
            win32service.CloseServiceHandle(scm)
        return out

    def _install_tool(self, action: str) -> dict:
        """Встановлення інструментів розробника (без прав адміністратора), у фоні; стан — job_status."""
        job = {"id": action, "state": "running"}
        self._jobs[action] = job

        def run():
            try:
                job["result"] = bas_tools.install(action, python_exe())
                job["state"] = "done"
            except Exception as e:  # noqa: BLE001
                job.update(state="error", log=str(e) or type(e).__name__)
            bc.append_journal({"tool": f"panel_{action}", "result": job["state"],
                               **({"error": job["log"]} if job["state"] == "error" else {})})

        threading.Thread(target=run, daemon=True).start()
        return ok(job=action)

    def _install_python(self) -> dict:
        """Бібліотеки Python у видимому вікні PowerShell; стан — job_status."""
        job = self._jobs.get("install_python")
        if job and job["state"] == "running":
            return ok(job="install_python")
        missing, boxed = check_modules()
        if boxed:
            return fail("Пульт відкрито з пісочниці. Закрийте його, відкрийте ярликом і спробуйте ще раз.")
        if not missing:
            return fail("усі бібліотеки вже встановлено")
        job = {"id": "install_python", "state": "running"}
        try:
            p = subprocess.Popen(pip_console(), creationflags=subprocess.CREATE_NEW_CONSOLE)
        except OSError as e:
            return fail(f"не вдалося відкрити PowerShell: {e}")
        self._jobs["install_python"] = job

        def wait():
            p.wait()  # доки людина не закриє вікно PowerShell
            left = check_modules()[0]  # судимо за результатом: вікно могли закрити хрестиком
            if left:
                job.update(state="error", log=f"досі бракує: {', '.join(left)}. Спробуйте ще раз або виконайте команду вручну")
            else:
                job.update(state="done", result="бібліотеки Python встановлено")
            bc.append_journal({"tool": "panel_install_python", "result": job["state"],
                               **({"error": job["log"]} if left else {})})

        threading.Thread(target=wait, daemon=True).start()
        return ok(job="install_python")

    def fix(self, action: str, arg: str = "") -> dict:
        """Дії з правами адміністратора — через стандартний запит Windows (UAC); встановлення інструментів — без них."""
        if action == "install_python":
            return self._install_python()
        if action in ("install_cc_skills", "install_bsl_ls", "install_java"):
            return self._install_tool(action)
        if action == "start_service":
            if not re.fullmatch(r"[\w$ .:()-]+", arg or ""):
                return fail("некоректне імʼя служби")
            rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", "net", f'start "{arg}"', None, 0)
        elif action == "register_com":
            cfg, path, reg = self._ctx()
            dll = Path(bc.default_v8path(reg)) / "comcntr.dll"
            if not dll.exists():
                return fail(f"немає {dll}")
            rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", "regsvr32", f'/s "{dll}"', None, 0)
        else:
            return fail("невідома дія")
        return ok() if rc > 32 else fail("дію скасовано або відмовлено")


def main() -> None:
    page = next((a.split("=", 1)[1] for a in sys.argv[1:] if a.startswith("--page=")), "bases")
    lock = single_instance(page)
    if lock is None:
        return
    bc.migrate_passwords_safe()
    api = Api(page)
    # Сторінку передаємо вікну напряму, а не адресою файлу: інакше pywebview відкриває локальний порт,
    # а WebView2 після оновлення показує стару сторінку з кешу.
    win = webview.create_window(TITLE, html=UI.read_text(encoding="utf-8"), js_api=api, width=1240, height=800, min_size=(940, 580))
    api._window = win
    webview.start(private_mode=False, storage_path=str(bc.APP_DIR / "webview"))


if __name__ == "__main__":
    main()
