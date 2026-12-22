"""Лише НОВІ зауваження BSL Language Server: змінені модулі до й після правки, одним запуском."""
import json
import os
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

LEVELS = {"Error": 0, "Warning": 1, "Information": 2, "Hint": 3}


def git_bytes(repo: Path, *args: str) -> bytes | None:
    """Вивід git без перекодування; None — команда не вдалася."""
    r = subprocess.run(["git", "-c", "core.fsmonitor=false", "-c", "core.quotepath=off", "-C", str(repo), *args],
                       stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=180,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return r.stdout if r.returncode == 0 else None


def changed_modules(src: Path, ref: str) -> list[str]:
    """Модулі, змінені відносно коміту, і нові файли, яких у git ще немає."""
    a = git_bytes(src, "diff", "--name-only", "-z", "--relative", "--no-renames", "--diff-filter=d", ref, "--", ".")
    n = git_bytes(src, "ls-files", "--others", "--exclude-standard", "-z", "--", ".")
    if a is None:
        raise ValueError(f"git не знає «{ref}» у {src}")
    names = (a + (n or b"")).decode("utf-8").split("\0")
    return sorted({x for x in names if x.lower().endswith(".bsl")})


def analyze(java: str, jar: str, files: dict[str, bytes], work: Path, timeout: int) -> dict[str, list[dict]]:
    """Зауваження по файлах. Каталог тимчасовий: лінтер не читає всю конфігурацію, тож це секунди."""
    if not files:
        return {}
    names = {}
    for i, (rel, data) in enumerate(files.items()):
        p = work / f"m{i}" / Path(rel).name  # короткі шляхи: повний шлях модуля буває довший за межу Windows
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
        names[os.path.normcase(os.path.realpath(p))] = rel
    out = work / "_out"
    out.mkdir(exist_ok=True)
    r = subprocess.run([java, "-jar", jar, "--analyze", "--srcDir", str(work), "--workspaceDir", str(work),
                        "--reporter", "json", "--outputDir", str(out), "--silent"],
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, cwd=str(work),
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    rep = out / "bsl-json.json"
    if not rep.exists():
        raise ValueError("BSL LS не дав звіту: " + (r.stderr or r.stdout).decode("utf-8", "replace")[-500:])
    from urllib.parse import unquote, urlparse
    res: dict[str, list[dict]] = {}
    for f in json.loads(rep.read_text(encoding="utf-8")).get("fileinfos", []):
        path = str(f.get("path", ""))
        if path.startswith("file:"):
            path = unquote(urlparse(path).path).lstrip("/")
        path = path if Path(path).is_absolute() else str(work / path)
        rel = names.get(os.path.normcase(os.path.realpath(path)))
        if rel is None:
            raise ValueError(f"BSL LS: невідомий файл у звіті: {path}")
        res[rel] = f.get("diagnostics", [])
    return res


def _keyed(data: bytes, diags: list[dict]) -> list[tuple[tuple, dict]]:
    lines = data.decode("utf-8-sig", "replace").splitlines()
    out = []
    for d in diags:
        n = d["range"]["start"]["line"]
        code = d.get("code")
        code = str(code.get("stringValue") or code.get("left") or code) if isinstance(code, dict) else str(code)
        text = lines[n].strip() if n < len(lines) else ""
        # номер рядка не входить у ключ: вставка вище зсуває всі давні зауваження
        out.append(((code, text), {"line": n + 1, "severity": d.get("severity", ""), "code": code,
                                   "message": str(d.get("message", ""))[:300], "text": text[:160]}))
    return out


def new_remarks(java: str, jar: str, before: dict[str, bytes | None], after: dict[str, bytes], timeout: int = 600) -> dict:
    """before[rel] = None — файл новий. Повертає нові зауваження й лічильники."""
    after = {k: v for k, v in after.items() if before.get(k) != v}
    with tempfile.TemporaryDirectory(prefix="bas-bsl-", ignore_cleanup_errors=True) as tmp:
        a, z = Path(tmp) / "a", Path(tmp) / "z"
        a.mkdir(), z.mkdir()
        old = analyze(java, jar, {k: before[k] for k in after if before.get(k) is not None}, a, timeout)
        new = analyze(java, jar, after, z, timeout)
    found, total, fixed = [], 0, 0
    for rel, data in after.items():
        known = Counter(k for k, _ in _keyed(before.get(rel) or b"", old.get(rel, [])))
        for key, d in _keyed(data, new.get(rel, [])):
            total += 1
            if known[key] > 0:
                known[key] -= 1
            else:
                found.append({"file": rel, **d})
        fixed += sum(known.values())
    found.sort(key=lambda d: (LEVELS.get(d["severity"], 9), d["file"], d["line"]))
    return {"files": len(after), "new": found, "total": total, "gone": fixed,
            "parse_errors": [d for d in found if d["code"] == "ParseError"]}
