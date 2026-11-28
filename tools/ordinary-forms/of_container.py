"""Звичайні форми 1С: розпакування й пакування Form.bin з XML-вивантаження.

У вивантаженні (DumpConfigToFiles) звичайна форма лежить як
<Об'єкт>/Forms/<Форма>/Ext/Form.bin — контейнер 1С (формат v8) з двома записами:
  form   — опис форми у дужковому форматі {…} (елементи, розміщення, реквізити);
  module — текст модуля форми (BSL, UTF-8 з BOM).

Команди:
  unpack <Form.bin> <out_dir>      → out_dir/form.txt, out_dir/Module.bsl, out_dir/manifest.json
  pack   <in_dir> <Form.bin>       ← збирає контейнер з form.txt / Module.bsl / manifest.json
  info   <Form.bin>                — записи, розміри, кількість процедур у модулі
  insert <каталог> --block <файл.bsl> [--call-in <Процедура> --call "<оператор>"]
                                   — вставити доробку в розпакований Module.bsl:
                                     блок процедур — перед операторами основної програми,
                                     рядок виклику — в кінець вказаної процедури (напр. ПриОткрытии).
                                     Перший і останній рядки блоку — маркери. Повторний запуск
                                     нічого не дублює: якщо блок уже є, він замінюється між
                                     маркерами (нова версія доробки), виклик не дублюється.
                                     Тож доробку можна накотити знову після оновлення типової.
  selftest <src_dir>               — для кожного Form.bin: unpack → pack → unpack, порівняти записи.
                                      Вихідні файли не змінює, працює в пам'яті.

Записи зберігаються байт-у-байт (без перекодування). Pack будує канонічну розкладку:
кожен документ в одному блоці; заголовок контейнера й атрибути записів (час створення
і зміни) беруться з manifest.json. Файл після pack не обов'язково побайтово збігається
з оригіналом (платформа розкладає блоки інакше), але вміст записів — так.
"""
from __future__ import annotations

import json
import re
import struct
import sys
from pathlib import Path

END = 0x7FFFFFFF
MIN_BLOCK = 0x200
ENTRY_FILES = {"form": "form.txt", "module": "Module.bsl"}


class ContainerError(Exception):
    pass


# ---------- читання ----------

def _block_header(data: bytes, pos: int) -> tuple[int, int, int]:
    hdr = data[pos:pos + 31]
    if len(hdr) < 31 or hdr[:2] != b"\r\n" or hdr[29:31] != b"\r\n":
        raise ContainerError(f"немає заголовка блоку на позиції {pos}")
    return int(hdr[2:10], 16), int(hdr[11:19], 16), int(hdr[20:28], 16)


def _read_doc(data: bytes, pos: int) -> bytes:
    doc_size, _, _ = _block_header(data, pos)
    out = bytearray()
    remaining = doc_size
    seen = set()
    while True:
        if pos in seen:
            raise ContainerError("цикл у ланцюжку блоків")
        seen.add(pos)
        _, blk_size, nxt = _block_header(data, pos)
        take = min(blk_size, remaining)
        out += data[pos + 31:pos + 31 + take]
        remaining -= take
        if nxt == END or remaining <= 0:
            break
        pos = nxt
    if remaining > 0:
        raise ContainerError("документ обірвано")
    return bytes(out)


def read_container(data: bytes) -> dict:
    if len(data) < 16 or data[:4] != b"\xff\xff\xff\x7f":
        raise ContainerError("це не контейнер 1С (немає сигнатури FFFFFF7F)")
    header = data[:16]
    toc = _read_doc(data, 16)
    entries = []
    for i in range(0, len(toc) - 11, 12):
        hdr_addr, body_addr, tail = struct.unpack("<III", toc[i:i + 12])
        if hdr_addr == END:
            break
        attrs = _read_doc(data, hdr_addr)
        name = attrs[20:].decode("utf-16-le", "replace").split("\x00")[0]
        body = _read_doc(data, body_addr)
        entries.append({"name": name, "attrs": attrs, "body": body, "toc_tail": tail})
    return {"header": header, "entries": entries}


# ---------- запис ----------

def _block(doc: bytes, block_size: int | None = None) -> bytes:
    size = max(len(doc), MIN_BLOCK) if block_size is None else block_size
    head = b"\r\n%08x %08x %08x \r\n" % (len(doc), size, END)
    return head + doc + b"\x00" * (size - len(doc))


def write_container(header: bytes, entries: list[dict]) -> bytes:
    toc_len = 12 * len(entries)
    toc_block = max(toc_len, MIN_BLOCK)
    pos = 16 + 31 + toc_block
    parts, toc = [], bytearray()
    for e in entries:
        hdr_addr = pos
        hdr_part = _block(e["attrs"], len(e["attrs"]))
        pos += len(hdr_part)
        body_addr = pos
        body_part = _block(e["body"])
        pos += len(body_part)
        parts += [hdr_part, body_part]
        toc += struct.pack("<III", hdr_addr, body_addr, e.get("toc_tail", END))
    # заголовок: перше вільне місце = кінець списку (вільних блоків немає), решту беремо з оригіналу
    head = b"\xff\xff\xff\x7f" + header[4:16]
    return head + _block(bytes(toc), toc_block) + b"".join(parts)


# ---------- команди ----------

def unpack(src: Path, out_dir: Path) -> dict:
    c = read_container(src.read_bytes())
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = {"format": "1c-ordinary-form/1", "source": str(src), "header": c["header"].hex(), "entries": []}
    for e in c["entries"]:
        fname = ENTRY_FILES.get(e["name"], f"entry-{e['name']}.bin")
        (out_dir / fname).write_bytes(e["body"])
        manifest["entries"].append({"name": e["name"], "file": fname, "attrs": e["attrs"].hex(), "toc_tail": e["toc_tail"]})
    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def pack(in_dir: Path, dst: Path) -> None:
    manifest = json.loads((in_dir / "manifest.json").read_text(encoding="utf-8"))
    entries = [{"name": m["name"], "attrs": bytes.fromhex(m["attrs"]), "toc_tail": m["toc_tail"],
                "body": (in_dir / m["file"]).read_bytes()} for m in manifest["entries"]]
    data = write_container(bytes.fromhex(manifest["header"]), entries)
    if [(e["name"], e["body"]) for e in read_container(data)["entries"]] != [(e["name"], e["body"]) for e in entries]:
        raise ContainerError("перевірка після пакування не пройшла")
    dst.write_bytes(data)


PROC_RE = re.compile(rb"^\s*(\xd0\x9f\xd1\x80\xd0\xbe\xd1\x86\xd0\xb5\xd0\xb4\xd1\x83\xd1\x80\xd0\xb0|"
                     rb"\xd0\xa4\xd1\x83\xd0\xbd\xd0\xba\xd1\x86\xd0\xb8\xd1\x8f|Procedure|Function)\s",
                     re.IGNORECASE | re.MULTILINE)  # «Процедура» / «Функция» в UTF-8


def info(src: Path) -> dict:
    c = read_container(src.read_bytes())
    res = {"file": str(src), "entries": []}
    for e in c["entries"]:
        item = {"name": e["name"], "bytes": len(e["body"])}
        if e["name"] == "module":
            item["routines"] = len(PROC_RE.findall(e["body"]))
        res["entries"].append(item)
    return res


END_RE = re.compile(r"^\s*(КонецПроцедуры|КонецФункции|EndProcedure|EndFunction)\b", re.IGNORECASE)


def _module_lines(raw: bytes) -> tuple[list[str], str, bool]:
    bom = raw.startswith(b"\xef\xbb\xbf")
    text = raw.decode("utf-8-sig")
    eol = "\r\n" if "\r\n" in text else "\n"
    return text.split(eol), eol, bom


def insert(in_dir: Path, block_file: Path, call_in: str | None = None, call: str | None = None) -> list[str]:
    """Вставляє блок процедур і (необовʼязково) рядок виклику. Повертає список виконаних дій."""
    mod_path = in_dir / "Module.bsl"
    lines, eol, bom = _module_lines(mod_path.read_bytes())
    block_text = block_file.read_bytes().decode("utf-8-sig").replace("\r\n", "\n")
    block = block_text.strip("\n").split("\n")
    first = next(l.strip() for l in block if l.strip())
    done = []

    # 1) виклик у кінці процедури call_in (до блоку, бо блок зсуне рядки)
    if call_in and call:
        if any(l.strip() == call.strip() for l in lines):
            done.append(f"виклик уже є: {call.strip()}")
        else:
            start = next((i for i, l in enumerate(lines)
                          if re.match(rf"^\s*(Процедура|Procedure)\s+{re.escape(call_in)}\s*\(", l, re.IGNORECASE)), None)
            if start is None:
                raise ContainerError(f"процедуру {call_in} не знайдено")
            end = next(i for i in range(start + 1, len(lines)) if END_RE.match(lines[i]))
            lines.insert(end, "\t" + call.strip())
            done.append(f"виклик додано в {call_in} (рядок {end + 1})")

    # 2) блок перед операторами основної програми; якщо вже є — замінити між маркерами (перший і останній рядок блоку)
    last = next(l.strip() for l in reversed(block) if l.strip())
    starts = [i for i, l in enumerate(lines) if l.strip() == first]
    if starts:
        s = starts[0]
        e = next((i for i in range(s + 1, len(lines)) if lines[i].strip() == last), None)
        if e is None:
            raise ContainerError(f"знайдено початок блоку, але немає кінцевого маркера: {last}")
        if [l.rstrip() for l in lines[s:e + 1]] == [l.rstrip() for l in block]:
            done.append(f"блок уже є і не змінився: {first}")
        else:
            lines[s:e + 1] = block
            done.append(f"блок оновлено (рядки {s + 1}–{e + 1})")
    else:
        ends = [i for i, l in enumerate(lines) if END_RE.match(l)]
        if ends:
            pos = ends[-1] + 1
            # коментарі, що йдуть одразу за КонецПроцедуры (маркери типу //КонецИзменений), лишаємо при ній
            while pos < len(lines) and lines[pos].lstrip().startswith("//") and not lines[pos].lstrip().startswith("////"):
                pos += 1
        else:
            pos = 0
        tail = [] if pos < len(lines) and not lines[pos].strip() else [""]
        lines[pos:pos] = [""] + block + tail
        done.append(f"блок додано перед рядком {pos + 1}")

    out = eol.join(lines).encode("utf-8")
    mod_path.write_bytes((b"\xef\xbb\xbf" if bom else b"") + out)
    return done


def selftest(src_dir: Path) -> int:
    files = sorted(src_dir.rglob("Form.bin"))
    ok = bad = with_code = 0
    module_bytes = 0
    failures = []
    for f in files:
        try:
            c1 = read_container(f.read_bytes())
            c2 = read_container(write_container(c1["header"], c1["entries"]))
            same = [(e["name"], e["attrs"], e["body"]) for e in c1["entries"]] == \
                   [(e["name"], e["attrs"], e["body"]) for e in c2["entries"]]
            if not same:
                raise ContainerError("записи після pack відрізняються")
            mod = next((e["body"] for e in c1["entries"] if e["name"] == "module"), b"")
            if mod.strip(b"\xef\xbb\xbf \r\n\t"):
                with_code += 1
                module_bytes += len(mod)
            ok += 1
        except Exception as ex:  # noqa: BLE001 — збираємо всі збої для звіту
            bad += 1
            failures.append(f"{f}: {ex}")
    print(json.dumps({"forms": len(files), "roundtrip_ok": ok, "failed": bad,
                      "forms_with_code": with_code, "module_text_mb": round(module_bytes / 1e6, 1)},
                     ensure_ascii=False))
    for line in failures[:20]:
        print("FAIL", line)
    return 0 if bad == 0 else 1


def main(argv: list[str]) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    if len(argv) < 2:
        print(__doc__)
        return 2
    cmd, args = argv[1], argv[2:]
    if cmd == "unpack" and len(args) == 2:
        m = unpack(Path(args[0]), Path(args[1]))
        print(json.dumps([e["file"] for e in m["entries"]], ensure_ascii=False))
    elif cmd == "pack" and len(args) == 2:
        pack(Path(args[0]), Path(args[1]))
        print("ok")
    elif cmd == "info" and len(args) == 1:
        print(json.dumps(info(Path(args[0])), ensure_ascii=False, indent=2))
    elif cmd == "insert" and len(args) >= 3 and args[1] == "--block":
        opts = dict(zip(args[3::2], args[4::2]))
        for line in insert(Path(args[0]), Path(args[2]), opts.get("--call-in"), opts.get("--call")):
            print(line)
    elif cmd == "selftest" and len(args) == 1:
        return selftest(Path(args[0]))
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
