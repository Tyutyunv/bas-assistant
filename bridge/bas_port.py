"""Перенесення доробок між копіями: зміни між двома комітами → свіже вивантаження (триточкове злиття).

base — файл до доробки (from), theirs — після неї (to), ours — свіже вивантаження нової копії."""
import re
import shutil
import subprocess
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

import bas_xmldiff
from bas_bsl import git_bytes

SKIP = re.compile(r"(^|/)(ConfigDumpInfo\.xml|ParentConfigurations\.bin)$", re.I)
PART = re.compile(r"^(.+/Ext/[^/]+?)(?:\.xml|\.bin|/.+)$", re.I)
CHILDREN = re.compile(r"<ChildObjects>(.*?)</ChildObjects>", re.S)
CHILD = re.compile(r"<(\w+)>([^<]+)</\1>")


def changes(src: Path, frm: str, to: str) -> list[tuple[str, str]]:
    """(стан A|M|D, шлях відносно вивантаження) між двома комітами."""
    raw = git_bytes(src, "diff", "--name-status", "-z", "--relative", "--no-renames", frm, to, "--", ".")
    if raw is None:
        raise ValueError(f"git не знає комітів «{frm}» / «{to}» у {src}")
    x = raw.decode("utf-8").split("\0")
    return [(s[0], f) for s, f in zip(x[::2], x[1::2]) if f and not SKIP.search(f)]


def _text(data: bytes) -> str | None:
    try:
        s = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    return None if "\0" in s else s.replace("\r\n", "\n")


def _bytes(text: str, like: bytes) -> bytes:
    """BOM і переводи рядків — як у зразка."""
    if b"\r\n" in like:
        text = text.replace("\n", "\r\n")
    return (b"\xef\xbb\xbf" if like.startswith(b"\xef\xbb\xbf") else b"") + text.encode("utf-8")


def _merge(ours: str, base: str, theirs: str) -> tuple[str, int]:
    with tempfile.TemporaryDirectory(prefix="bas-port-") as tmp:
        p = [Path(tmp) / n for n in ("fresh", "before", "after")]
        for f, s in zip(p, (ours, base, theirs)):
            f.write_bytes(s.encode("utf-8"))
        r = subprocess.run(["git", "merge-file", "-L", "свіжа копія", "-L", "до доробки", "-L", "доробка", *map(str, p)],
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=120,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode < 0 or r.returncode > 127:
            raise ValueError("git merge-file: " + r.stderr.decode("utf-8", "replace")[:300])
        return p[0].read_bytes().decode("utf-8"), r.returncode


def _merge_root(ours: str, base: str, theirs: str) -> tuple[str, int]:
    """Configuration.xml: склад обʼєктів зливаємо як список, решту — як текст. Інакше будь-які два обʼєкти,
    додані поруч, дають хибний конфлікт."""
    lists = [CHILDREN.search(s) for s in (ours, base, theirs)]
    if not all(lists):
        return _merge(ours, base, theirs)
    have, was, want = ([m.groups() for m in CHILD.finditer(x.group(1))] for x in lists)
    result = [x for x in have if x not in set(was) - set(want)]  # вилучене доробкою
    order = list(dict.fromkeys(k for k, _ in want))
    for kind, name in want:
        if (kind, name) in was or (kind, name) in result:
            continue
        same = [i for i, x in enumerate(result) if x[0] == kind]
        if same:
            at = same[-1] + 1
        else:  # видів ще немає: порядок видів фіксований, беремо його з доробки
            later = set(order[order.index(kind) + 1:])
            at = next((i for i, x in enumerate(result) if x[0] in later), len(result))
        result.insert(at, (kind, name))
    mark = "<ChildObjects/>"
    text, bad = _merge(*(CHILDREN.sub(mark, s, count=1) for s in (ours, base, theirs)))
    body = "\n" + "".join(f"\t\t\t<{k}>{n}</{k}>\n" for k, n in result) + "\t\t"
    return text.replace(mark, f"<ChildObjects>{body}</ChildObjects>", 1), bad


def _same_xml(a: bytes, b: bytes) -> bool:
    try:
        return bas_xmldiff.parse(a) == bas_xmldiff.parse(b)
    except ET.ParseError:
        return False


def merge_file(rel: str, base: bytes | None, theirs: bytes, ours: bytes | None) -> tuple[str, bytes | None, str]:
    """(taken | merged | already | conflict | missing, вміст, пояснення)."""
    if ours is None:
        return ("taken", theirs, "новий") if base is None else ("missing", theirs, "у свіжому вивантаженні файлу немає")
    if ours == theirs:
        return "already", None, ""
    t_ours, t_theirs = _text(ours), _text(theirs)
    t_base = None if base is None else _text(base)
    xml = rel.lower().endswith(".xml")
    if t_ours is not None and t_ours == t_theirs or xml and _same_xml(ours, theirs):
        return "already", None, ""
    if base is not None and (ours == base or t_base is not None and t_base == t_ours or xml and _same_xml(ours, base)):
        return "taken", theirs, ""
    if base is None:
        return "conflict", theirs, "файл є і в доробці, і в свіжій копії, а вміст різний"
    if None in (t_ours, t_theirs, t_base):
        return "conflict", theirs, "двійковий файл змінено з обох боків"
    text, bad = (_merge_root if rel.lower() == "configuration.xml" else _merge)(t_ours, t_base, t_theirs)
    if bad:
        return "conflict", _bytes(text, ours), f"місць: {bad}"
    data = _bytes(text, ours)
    if xml:
        try:
            ET.fromstring(data)
        except ET.ParseError as e:
            return "conflict", data, f"після злиття XML пошкоджено: {e}"
    return "merged", data, ""


def _companions(fresh: Path, rel: str) -> list[Path]:
    """Що платформа бере разом із файлом: без цих файлів часткове завантаження затерло б їх у базі порожнім."""
    out: list[Path] = []
    m = PART.match(rel)
    if m:
        whole = fresh / m.group(1)
        out += [Path(str(whole) + x) for x in (".xml", ".bin")]
        out += whole.rglob("*") if whole.is_dir() else []
    elif rel.lower() == "configuration.xml":
        out += (fresh / "Ext").rglob("*")
    elif rel.lower().endswith(".xml"):
        ext = fresh / rel[:-4] / "Ext"
        out += ext.rglob("*") if ext.is_dir() else []
    return [p for p in out if p.is_file()]


def port(src: Path, frm: str, to: str, fresh: Path, out: Path, items: list[tuple[str, str]]) -> dict:
    res: dict = {"files": [], "taken": [], "merged": [], "already": [], "conflicts": [], "missing_in_fresh": [],
                 "deleted_in_source": [f for s, f in items if s == "D"]}
    ready: dict[str, bytes] = {}
    for state, rel in items:
        if state == "D":
            continue
        base = None if state == "A" else git_bytes(src, "show", f"{frm}:./{rel}")
        theirs = git_bytes(src, "show", f"{to}:./{rel}")
        if theirs is None:
            raise ValueError(f"не прочитано {rel} з {to}")
        f = fresh / rel
        kind, data, why = merge_file(rel, base, theirs, f.read_bytes() if f.is_file() else None)
        if kind in ("taken", "merged"):
            ready[rel] = data
            res[kind].append(rel)
        elif kind == "already":
            res["already"].append(rel)
        else:
            p = out / "_conflicts" / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
            res["conflicts" if kind == "conflict" else "missing_in_fresh"].append(f"{rel}: {why}")
    for rel in ready:
        for p in _companions(fresh, rel):
            to_file = out / p.relative_to(fresh)
            to_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, to_file)
    for rel, data in ready.items():
        p = out / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    # файли кореня (Ext/…) вантажаться лише разом із Configuration.xml
    if any(r.lower().startswith("ext/") for r in ready) and "Configuration.xml" not in ready \
            and (fresh / "Configuration.xml").is_file():
        for p in [fresh / "Configuration.xml", *_companions(fresh, "Configuration.xml")]:
            t = out / p.relative_to(fresh)
            t.parent.mkdir(parents=True, exist_ok=True)
            if not t.exists():
                shutil.copyfile(p, t)
        ready["Configuration.xml"] = b""
    res["files"] = sorted(ready)
    return res
