"""BAS Асистент — встановлення інструментів розробника в каталог vendor.

Без git, winget і прав адміністратора: завантажуємо офіційні архіви й розпаковуємо самі.
Спершу все готується в тимчасовому каталозі, і лише готовий результат стає на місце —
тож обірване встановлення не виглядає як успішне й не псує попередню версію.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
import time
import urllib.request
import zipfile
from pathlib import Path

import bas_config as bc

NO_WINDOW = 0x08000000
JAVA_API = ("https://api.adoptium.net/v3/assets/latest/21/hotspot"
            "?architecture=x64&image_type=jre&os=windows&vendor=eclipse")
# Решта репозиторію (tests, regress-example, docs…) для роботи не потрібна, а шляхи в tests довші за 260 символів.
CC_KEEP = (".claude/skills/", "scripts/", "hooks/", "requirements.txt", "LICENSE", "README.md")


class ToolError(Exception):
    pass


def _open(url: str, timeout: int = 120):
    return urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "bas-assistant"}), timeout=timeout)


def _download(url: str, out: Path, sha256: str = "") -> None:
    h = hashlib.sha256()
    try:
        with _open(url) as r, open(out, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            size = 0
            while chunk := r.read(1 << 20):
                f.write(chunk)
                h.update(chunk)
                size += len(chunk)
    except OSError as e:
        raise ToolError(f"не вдалося завантажити {url}: {e}. Перевірте інтернет, проксі й антивірус.") from e
    if total and size != total:
        raise ToolError(f"файл завантажено не повністю ({size} з {total} байтів). Спробуйте ще раз")
    if sha256 and h.hexdigest().lower() != sha256.lower():
        raise ToolError("контрольна сума завантаженого файлу не збігається, тому файл не використано")


def _extract(archive: Path, dst: Path, keep: tuple[str, ...] = ()) -> int:
    """Розпакувати архів без верхнього каталогу (лише keep, якщо задано). Повертає кількість файлів."""
    root, n = dst.resolve(), 0
    with zipfile.ZipFile(archive) as z:
        for m in z.infolist():
            rel = m.filename.replace("\\", "/").partition("/")[2]
            if not rel or m.is_dir() or (keep and not any(rel == k or (k.endswith("/") and rel.startswith(k)) for k in keep)):
                continue
            out = (root / rel).resolve()
            if not out.is_relative_to(root):
                raise ToolError(f"небезпечний шлях в архіві: {m.filename}")
            out.parent.mkdir(parents=True, exist_ok=True)
            with z.open(m) as src, open(out, "wb") as f:
                shutil.copyfileobj(src, f)
            n += 1
    return n


def _rmtree(p: Path) -> None:
    def retry(func, path, _exc):  # файли .git бувають «лише для читання»
        try:
            os.chmod(path, stat.S_IWRITE)
            func(path)
        except OSError:
            pass
    if p.exists():
        shutil.rmtree(p, onerror=retry)


def _rename(src: Path, dst: Path) -> None:
    for i in range(10):  # антивірус може кілька секунд тримати щойно розпаковані файли
        try:
            src.rename(dst)
            return
        except PermissionError:
            if i == 9:
                raise ToolError(f"не вдалося замінити {dst}: каталог зайнятий іншою програмою. "
                                "Закрийте агентів (Claude, Cursor…) і спробуйте ще раз.") from None
            time.sleep(1)


def _swap(new: Path, dst: Path) -> None:
    old = dst.with_name(f"{dst.name}.old")
    _rmtree(old)
    had = dst.exists()
    if had:
        _rename(dst, old)
    try:
        _rename(new, dst)
    except Exception:
        if had:
            _rename(old, dst)
        raise
    _rmtree(old)


def _run(cmd: list[str], what: str, timeout: int) -> str:
    r = bc.run_quiet(cmd, timeout=timeout)
    out = (r.stderr + r.stdout).strip()
    if r.returncode:
        raise ToolError(f"{what}: {out[-400:] or f'код {r.returncode}'}")
    return out


def install_cc_skills(python: str) -> str:
    dst = bc.VENDOR_DIR / "cc-1c-skills"
    _rmtree(bc.VENDOR_DIR / "cc-1c-skills.tmp")  # залишки невдалого встановлення версії 0.4.0
    with tempfile.TemporaryDirectory(dir=bc.VENDOR_DIR, prefix="t", ignore_cleanup_errors=True) as t:
        archive, new = Path(t) / "a.zip", Path(t) / "n"
        _download(f"{bc.CC_SKILLS_REPO}/archive/HEAD.zip", archive)
        _extract(archive, new, CC_KEEP)
        if not (new / "scripts" / "switch.py").exists() or not any((new / ".claude" / "skills").glob("*/SKILL.md")):
            raise ToolError("в архіві cc-1c-skills немає очікуваних файлів. Можливо, змінилася структура репозиторію")
        if (new / "requirements.txt").exists():
            _run([python, "-m", "pip", "install", "-q", "--disable-pip-version-check", "-r", str(new / "requirements.txt")],
                 "не вдалося встановити бібліотеки Python для скілів", 900)
        _swap(new, dst)
    import bas_cc_patch  # власні виправлення, яких ще немає в upstream (спільні картинки в EPF тощо)
    bas_cc_patch.patch_tree(dst)
    return str(dst)


def install_java() -> str:
    try:
        with _open(JAVA_API, 60) as r:
            pkg = json.loads(r.read())[0]["binary"]["package"]
        url, sha = pkg["link"], pkg["checksum"]
    except (OSError, ValueError, LookupError) as e:
        raise ToolError(f"не вдалося отримати дані про Java з api.adoptium.net: {e}") from e
    dst = bc.VENDOR_DIR / "java"
    with tempfile.TemporaryDirectory(dir=bc.VENDOR_DIR, prefix="t", ignore_cleanup_errors=True) as t:
        archive, new = Path(t) / "a.zip", Path(t) / "n"
        _download(url, archive, sha)
        _extract(archive, new)
        if not (new / "bin" / "java.exe").exists():
            raise ToolError("в архіві Java немає bin\\java.exe")
        _run([str(new / "bin" / "java.exe"), "-version"], "завантажена Java не запускається", 60)
        _swap(new, dst)
    return str(dst / "bin" / "java.exe")


def install_bsl_ls() -> str:
    try:
        with _open(bc.BSL_LS_RELEASES, 60) as r:
            asset = next(a for a in json.loads(r.read())["assets"] if a["name"].endswith("-exec.jar"))
    except (OSError, ValueError, LookupError, StopIteration) as e:
        raise ToolError(f"не вдалося знайти BSL Language Server на GitHub: {e}") from e
    out = bc.VENDOR_DIR / "bsl-ls" / Path(asset["name"]).name
    out.parent.mkdir(parents=True, exist_ok=True)
    part = out.with_suffix(".part")
    try:
        _download(asset["browser_download_url"], part, str(asset.get("digest") or "").removeprefix("sha256:"))
        os.replace(part, out)
    finally:
        part.unlink(missing_ok=True)
    return str(out)


def install(action: str, python: str) -> str:
    bc.VENDOR_DIR.mkdir(parents=True, exist_ok=True)
    if action == "install_cc_skills":
        return install_cc_skills(python)
    return {"install_java": install_java, "install_bsl_ls": install_bsl_ls}[action]()
