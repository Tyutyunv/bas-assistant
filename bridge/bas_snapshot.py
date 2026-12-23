"""BAS Асистент — знімки файлових баз: зробити, повернутися, оновити копію зі свіжого архіву.

Спільний модуль Мосту й Пульта. Знімок — це файл 1Cv8.1CD і опис snapshot.json у
<каталог знімків>/<id бази>/<час>/. За замовчуванням каталог знімків лежить поруч із папкою бази («_Знімки»):
на тому самому диску заміна файлу бази — це перейменування, а не друге копіювання.

Правила безпеки:
  * поки триває копіювання, файл бази відкрито без права запису для інших, тож 1С не змінить його посередині;
  * база, з якою хтось працює, не копіюється: знімок вийшов би зіпсований;
  * повернення й оновлення спершу готують новий файл повністю, а вже потім міняють файли місцями; попередній
    стан бази стає автоматичним знімком, тому будь-яке повернення теж можна скасувати;
  * серверні бази тут не підтримуються: їх копіює СУБД.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Callable

import bas_config as bc

DB_FILE = "1Cv8.1CD"
META = "snapshot.json"
KEEP_DEFAULT = 2                    # скільки останніх зроблених навмисно знімків бази тримати
KEEP_AUTO = 1                       # і скільки автоматичних («стан перед поверненням»)
RESERVE = 1 << 30                   # стільки місця на диску лишаємо вільним
CHUNK = 8 << 20
ID_RE = re.compile(r"^\d{8}-\d{6}-[0-9a-f]{4}$")
MAGIC = b"1CDBMSV8"
SERVER_TEXT = ("Знімки працюють лише з файловими базами. Для серверної бази резервну копію робить СУБД: у SQL Server "
               "Management Studio «Завдання → Створити резервну копію» з позначкою «Лише копіювання» (COPY_ONLY). Перед "
               "відновленням заблокуйте в кластері регламентні завдання цієї бази.")

Progress = Callable[[str, int, int], None]


class SnapshotError(Exception):
    pass


def _gb(n: int) -> str:
    return f"{n / (1 << 30):.1f} ГБ" if n >= (1 << 30) else f"{max(1, round(n / (1 << 20)))} МБ"


def db_file(v: dict) -> Path:
    if (v.get("type") or "file") != "file":
        raise SnapshotError(SERVER_TEXT)
    f = Path(v.get("path") or "") / DB_FILE
    if not v.get("path") or not f.is_file():
        raise SnapshotError(f"не знайдено файл бази {f}")
    return f


def root(cfg: dict, v: dict) -> Path:
    base = cfg.get("snapshots_dir") or str(Path(v["path"]).parent / "_Знімки")
    return Path(base) / v["id"]


def listing(cfg: dict, v: dict) -> list[dict]:
    """Знімки бази, найновіші перші. Каталоги без опису (перервані) не показуємо."""
    out = []
    if (v.get("type") or "file") != "file" or not v.get("path"):
        return out
    d = root(cfg, v)
    for x in sorted(d.glob("*/" + META), reverse=True) if d.is_dir() else []:
        try:
            m = json.loads(x.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if ID_RE.match(x.parent.name) and (x.parent / DB_FILE).is_file():
            out.append({**m, "id": x.parent.name, "file": str(x.parent / DB_FILE)})
    return out


def find(cfg: dict, v: dict, sid: str) -> dict:
    snaps = listing(cfg, v)
    if sid in ("last", ""):
        s = snaps[0] if snaps else None
    else:
        s = next((x for x in snaps if x["id"] == sid), None)
    if not s:
        raise SnapshotError(f"немає знімка «{sid or 'last'}». Є: " + (", ".join(x["id"] for x in snaps[:10]) or "жодного"))
    return s


def _open_still(f: Path):
    """Відкрити файл так, щоб ніхто інший не міг у нього писати. Зайнятий файл — зрозуміла відмова."""
    import msvcrt
    import pywintypes
    import win32con
    import win32file
    try:
        h = win32file.CreateFile(str(f), win32con.GENERIC_READ, win32con.FILE_SHARE_READ, None, win32con.OPEN_EXISTING,
                                 win32con.FILE_FLAG_SEQUENTIAL_SCAN, None)
    except pywintypes.error as e:
        if e.winerror in (32, 33):
            raise SnapshotError(f"файл {f.name} зайнятий: з базою зараз працюють (відкрита 1С, Конфігуратор або сеанс "
                                "агента). Закрийте їх і повторіть") from None
        raise SnapshotError(f"не вдалося відкрити {f}: {e.strerror}") from None
    return os.fdopen(msvcrt.open_osfhandle(h.Detach(), os.O_RDONLY | os.O_BINARY), "rb", buffering=0)


def busy(f: Path) -> str:
    """Чому файл бази зараз не можна копіювати, або порожній рядок."""
    try:
        _open_still(f).close()
        return ""
    except SnapshotError as e:
        return str(e)


def wait_free(cfg: dict, path: Path, bid: str, f: Path, seconds: int = 20) -> None:
    """Попросити всі Мости відпустити базу (кожна сесія агента тримає своє зʼєднання) і дочекатися."""
    if not busy(f):
        return
    bc.ask_release(cfg, path, bid)
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        time.sleep(1)
        if not busy(f):
            return
    raise SnapshotError(busy(f) or "база зайнята")


def _need_space(where: Path, size: int, snaps: list[dict]) -> None:
    where.mkdir(parents=True, exist_ok=True)
    free = shutil.disk_usage(where).free
    if free < size + RESERVE:
        old = ", ".join(f"{s['id']} ({_gb(s.get('size', 0))})" for s in snaps[-5:])
        raise SnapshotError(f"на диску {where.anchor} вільно {_gb(free)}, а треба {_gb(size + RESERVE)}. "
                            + (f"Зайві знімки можна видалити в Пульті: {old}" if old else "Звільніть місце або вкажіть "
                               "інший каталог знімків у Пульті → «Налаштування» → «Дані й сервери»"))


def _copy(src: Path, dst: Path, progress: Progress | None, stage: str, want: str = "") -> tuple[int, str]:
    """Копія з хешем. dst зʼявляється лише повністю записаним; want — хеш, який має вийти."""
    part = dst.with_name(dst.name + ".part")
    h, done = hashlib.sha256(), 0
    try:
        with _open_still(src) as r, open(part, "wb", buffering=0) as w:
            total = os.fstat(r.fileno()).st_size
            while True:
                b = r.read(CHUNK)
                if not b:
                    break
                if not done and not b[:8] == MAGIC:
                    raise SnapshotError(f"{src} — це не файл бази 1С (1Cv8.1CD)")
                h.update(b)
                w.write(b)
                done += len(b)
                if progress:
                    progress(stage, done, total)
            os.fsync(w.fileno())
        if done != total or done == 0:
            raise SnapshotError(f"скопійовано {done} байтів із {total}")
        if want and h.hexdigest() != want:
            raise SnapshotError("файл знімка пошкоджено: контрольна сума не збігається. База не змінилася")
        os.replace(part, dst)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return done, h.hexdigest()


def _new_id() -> str:
    now = dt.datetime.now()  # кінцівка — частки секунди: сортування за іменем = сортування за часом
    return f"{now:%Y%m%d-%H%M%S}-{now.microsecond // 16:04x}"


def _git_head(v: dict) -> str:
    d = v.get("project_dir")
    if not d or not (Path(d) / ".git").exists():
        return ""
    try:
        r = bc.run_quiet(["git", "-C", str(d), "rev-parse", "--short", "HEAD"], timeout=15)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _write_meta(d: Path, v: dict, size: int, sha: str, note: str, keep: bool, auto: bool) -> dict:
    info = v.get("info") or {}
    m = {"base": v["id"], "name": v.get("name", ""), "created": dt.datetime.now().isoformat(timespec="seconds"),
         "note": note[:300], "keep": keep, "auto": auto, "size": size, "sha256": sha, "source": str(v.get("path", "")),
         "config": info.get("config", ""), "version": info.get("version", ""), "commit": _git_head(v)}
    tmp = d / (META + ".tmp")
    tmp.write_text(json.dumps(m, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, d / META)
    return {**m, "id": d.name, "file": str(d / DB_FILE)}


def prune(cfg: dict, v: dict, but: tuple = ()) -> list[str]:
    """Прибрати старі знімки цієї бази понад ліміт: окремо навмисні й окремо автоматичні, щоб автоматичні не
    витісняли зроблених людиною. Позначені «зберігати» й перелічені в but не чіпаємо."""
    keep = max(1, int(cfg.get("snapshots_keep") or KEEP_DEFAULT))
    free = [s for s in listing(cfg, v) if not s.get("keep")]
    extra = [s for s in free if not s.get("auto")][keep:] + [s for s in free if s.get("auto")][KEEP_AUTO:]
    extra = [s for s in extra if s["id"] not in but]
    for s in extra:
        delete(cfg, v, s["id"])
    return [s["id"] for s in extra]


def delete(cfg: dict, v: dict, sid: str) -> dict:
    """Видалити один знімок: лише два файли, які створив цей модуль, у каталозі знімків цієї бази."""
    s = find(cfg, v, sid) if ID_RE.match(sid) else None
    if not s:
        raise SnapshotError("вкажіть точний ідентифікатор знімка")
    d = Path(s["file"]).parent
    for n in (DB_FILE, META):
        (d / n).unlink(missing_ok=True)
    try:
        d.rmdir()
    except OSError:
        pass  # у каталозі є ще щось — не наше, лишаємо
    return s


def create(cfg: dict, v: dict, note: str = "", keep: bool = False, auto: bool = False,
           progress: Progress | None = None) -> dict:
    f = db_file(v)
    where = root(cfg, v)
    _need_space(where, f.stat().st_size, listing(cfg, v))
    d = where / _new_id()
    d.mkdir(parents=True)
    try:
        size, sha = _copy(f, d / DB_FILE, progress, "копіювання бази")
    except BaseException:
        shutil.rmtree(d, ignore_errors=True)
        raise
    m = _write_meta(d, v, size, sha, note, keep, auto)
    m["pruned"] = prune(cfg, v)
    return m


def _swap(cfg: dict, v: dict, new: Path, note: str, progress: Progress | None) -> dict:
    """Поставити підготовлений файл new на місце бази; теперішній стан зберегти знімком. new — поруч із базою."""
    f = db_file(v)
    if busy(f):
        raise SnapshotError(busy(f))
    where = root(cfg, v)
    d = where / _new_id()
    d.mkdir(parents=True)
    kept = d / DB_FILE
    if d.stat().st_dev == f.parent.stat().st_dev:
        os.replace(f, kept)  # той самий диск: миттєво й без другого обсягу
    else:
        _need_space(where, f.stat().st_size, listing(cfg, v))
        _copy(f, kept, progress, "збереження теперішнього стану")
    try:
        # опис без хешу — одразу: якщо процес перервуть далі, попередній стан однаково видно в списку
        _write_meta(d, v, kept.stat().st_size, "", note, False, True)
        os.replace(new, f)
    except BaseException:
        if not f.exists():
            os.replace(kept, f)
        shutil.rmtree(d, ignore_errors=True)
        raise
    if progress:
        progress("контрольна сума попереднього стану", 0, 1)
    return _write_meta(d, v, kept.stat().st_size, bc.file_sha256(kept), note, False, True)


def restore(cfg: dict, v: dict, sid: str, progress: Progress | None = None) -> dict:
    s = find(cfg, v, sid)
    f = db_file(v)
    if busy(f):
        raise SnapshotError(busy(f))
    _need_space(f.parent, s.get("size", 0), listing(cfg, v))
    new = f.with_name(DB_FILE + ".new")
    _copy(Path(s["file"]), new, progress, "підготовка файлу зі знімка", s.get("sha256", ""))
    try:
        before = _swap(cfg, v, new, f"стан перед поверненням до {s['id']}", progress)
    finally:
        new.unlink(missing_ok=True)
    return {"restored": s, "previous": before, "pruned": prune(cfg, v, (s["id"], before["id"]))}


def check_source(v: dict, source: str) -> Path:
    """Архів клієнта: повний шлях до 1Cv8.1CD (або папки з ним) чи .dt."""
    src = Path(str(source or "").strip().strip('"'))
    if src.is_dir():
        src = src / DB_FILE
    if not src.is_absolute() or not src.is_file():
        raise SnapshotError(f"немає файлу «{source}». Потрібен повний шлях до 1Cv8.1CD або .dt зі свіжого архіву")
    if src.suffix.lower() not in (".1cd", ".dt"):
        raise SnapshotError("підтримуються 1Cv8.1CD і .dt; архів .zip чи .rar спершу розпакуйте")
    if os.path.realpath(src).lower() == os.path.realpath(db_file(v)).lower():
        raise SnapshotError("це файл самої копії, а не свіжий архів")
    if src.suffix.lower() == ".1cd":
        with open(src, "rb") as fh:
            if fh.read(8) != MAGIC:
                raise SnapshotError(f"{src} — це не файл бази 1С (1Cv8.1CD)")
    return src


def refresh(cfg: dict, v: dict, source: str, exe: str = "", progress: Progress | None = None) -> dict:
    """Замінити вміст копії свіжим архівом клієнта: файл 1Cv8.1CD або вивантаження .dt."""
    src, f = check_source(v, source), db_file(v)
    if busy(f):
        raise SnapshotError(busy(f))
    kind = src.suffix.lower()
    new = f.with_name(DB_FILE + ".new")
    work = f.parent / f"_bas-refresh-{uuid.uuid4().hex[:6]}"
    try:
        if kind == ".1cd":
            _need_space(f.parent, src.stat().st_size, listing(cfg, v))
            _copy(src, new, progress, "копіювання архіву")
        else:
            _need_space(f.parent, src.stat().st_size * 4, listing(cfg, v))  # .dt стиснутий; база буває в кілька разів більша
            work.mkdir()
            _from_dt(exe, src, work, progress)
            os.replace(work / DB_FILE, new)
        before = _swap(cfg, v, new, f"стан перед оновленням з {src.name}", progress)
    finally:
        new.unlink(missing_ok=True)
        shutil.rmtree(work, ignore_errors=True)
    return {"source": str(src), "source_time": dt.datetime.fromtimestamp(src.stat().st_mtime).isoformat(timespec="seconds"),
            "previous": before, "pruned": prune(cfg, v, (before["id"],))}


def _from_dt(exe: str, src: Path, work: Path, progress: Progress | None) -> None:
    """Розгорнути .dt у нову порожню базу: теперішня копія недоторкана, доки новий файл не готовий."""
    if not exe or not Path(exe).is_file():
        raise SnapshotError("для .dt потрібна платформа 1С: вкажіть її в Пульті (база → Підключення)")
    log = work / "restore.log"
    if progress:
        progress("створення порожньої бази", 0, 1)
    # лапки в рядку підключення платформа чекає як є, тому цю команду складаємо рядком
    create_cmd = f'"{exe}" CREATEINFOBASE File="{work}"; /Out "{work / "create.log"}" /DisableStartupDialogs'
    steps = [("створення порожньої бази", create_cmd, 600),
             ("завантаження .dt", [exe, "DESIGNER", "/F", str(work), "/RestoreIB", str(src), "/Out", str(log),
                                   "/DisableStartupDialogs", "/DisableStartupMessages"], 4 * 3600)]
    for name, cmd, limit in steps:
        if progress:
            progress(name, 0, 1)
        r = bc.run_quiet(cmd, timeout=limit)
        if r.returncode:
            text = ""
            for lf in (log, work / "create.log"):
                if lf.exists():
                    raw = lf.read_bytes()
                    for enc in ("utf-8-sig", "cp1251"):
                        try:
                            text = raw.decode(enc).strip()
                            break
                        except UnicodeDecodeError:
                            continue
                if text:
                    break
            raise SnapshotError(f"{name}: код {r.returncode}. {text[-600:]}")
    if not (work / DB_FILE).is_file():
        raise SnapshotError("платформа не створила файл бази")
