"""Власні виправлення скриптів cc-1c-skills, яких ще немає в upstream.

Накладаються після кожного встановлення чи оновлення скілів (Пульт → «Налаштування» → «Стан системи», створення проєкту) і перед
збиранням обробки. Не через git diff, а вставками за опорними рядками: так виправлення переживає дрібні зміни
upstream. Повторно не накладається; якщо upstream уже вміє те саме — файл не чіпаємо. Якщо опорного рядка немає
(upstream переписав код), файл лишається як був, а статус каже, що виправлення не накладено.

Спільні картинки (2026-12-11): stub-db-create.py робить у тимчасовій базі заглушки для посилальних типів і
загальних модулів, але не для CommonPicture. Форма з <xr:Ref>CommonPicture.Х</xr:Ref> тоді не читається
(«Виключення XDTO … Form.xml») і обробка не збирається навіть без перевірки.

ConfigSrc без перевірки (2026-12-12): epf-build.py передає -ConfigSrc у заглушку лише з -Checks, тож без перевірки
заглушки картинок отримували випадкові UUID замість справжніх.
"""
from __future__ import annotations

from pathlib import Path

STUB_REL = Path(".claude") / "skills" / "epf-build" / "scripts" / "stub-db-create.py"
SKILL_ROOTS = (".claude", ".cursor", ".github", ".opencode", ".agents", ".codex")
MARK = "# BAS-Assistant patch: common pictures"

FUNCS = MARK + '''
def scan_common_pictures(source_dir):
    # Общие картинки конфигурации, на которые ссылаются формы (<xr:Ref>CommonPicture.Имя</xr:Ref>).
    # Без них в заглушке платформа не читает Form.xml («Исключение XDTO»).
    pattern = re.compile(r'CommonPicture\\.([A-Za-z\\u0400-\\u04FF\\d_]+)')
    names = {}
    for dirpath, _, filenames in os.walk(source_dir):
        for fn in filenames:
            if not fn.endswith('.xml'):
                continue
            try:
                with open(os.path.join(dirpath, fn), 'r', encoding='utf-8-sig') as f:
                    content = f.read()
            except Exception:
                continue
            for m in pattern.finditer(content):
                names[m.group(1)] = True
    return list(names)


def common_picture_uuid(config_src, name):
    # UUID из выгрузки целевой конфигурации, если она есть: заглушка совпадает с настоящей картинкой.
    if not config_src:
        return None
    fp = os.path.join(config_src, 'CommonPictures', name + '.xml')
    try:
        with open(fp, 'r', encoding='utf-8-sig') as f:
            m = re.search(r'<CommonPicture\\s+uuid="([0-9a-fA-F-]{36})"', f.read())
        return m.group(1) if m else None
    except Exception:
        return None


def write_common_picture_stubs(cfg_dir, ns_decl, common_pictures, config_src):
    # Пустые общие картинки (без изображения): платформе при загрузке формы нужно лишь имя объекта.
    if not common_pictures:
        return
    out = os.path.join(cfg_dir, 'CommonPictures')
    os.makedirs(out, exist_ok=True)
    for name in common_pictures:
        pic_uuid = common_picture_uuid(config_src, name) or new_uuid()
        pic_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<MetaDataObject {ns_decl}>
\\t<CommonPicture uuid="{pic_uuid}">
\\t\\t<Properties>
\\t\\t\\t<Name>{name}</Name>
\\t\\t\\t<Synonym/>
\\t\\t\\t<Comment/>
\\t\\t\\t<AvailabilityForChoice>false</AvailabilityForChoice>
\\t\\t\\t<AvailabilityForAppearance>false</AvailabilityForAppearance>
\\t\\t</Properties>
\\t</CommonPicture>
</MetaDataObject>
"""
        write_bom(os.path.join(out, name + '.xml'), pic_xml)


'''

# (опорний рядок, що вставити, де: "before" | "after" | "replace")
EDITS = [
    ("def write_common_module_stubs(", FUNCS, "before"),
    ("    common_modules = scan_common_modules(args.SourceDir, args.ConfigSrc)\n",
     "    common_pictures = scan_common_pictures(args.SourceDir)\n", "after"),
    ("need_cfg = has_ref_types or embed_requested or len(common_modules) > 0\n",
     "need_cfg = has_ref_types or embed_requested or len(common_modules) > 0 or len(common_pictures) > 0\n", "replace"),
    ("        for cm_name in common_modules:\n            child_xml += ",
     "        for cp_name in common_pictures:\n            child_xml += '\\n\\t\\t\\t<CommonPicture>%s</CommonPicture>' % cp_name\n",
     "before"),
    ("        write_common_module_stubs(cfg_dir, ns_decl, common_modules)\n",
     "        write_common_picture_stubs(cfg_dir, ns_decl, common_pictures, args.ConfigSrc)\n", "after"),
]


BUILD_REL = Path(".claude") / "skills" / "epf-build" / "scripts" / "epf-build.py"
BUILD_MARK = "# BAS-Assistant patch: ConfigSrc without checks"
# epf-build.py передає -ConfigSrc у заглушку лише з перевіркою (-Checks): без неї спільні картинки в заглушці
# отримують випадкові UUID замість справжніх. Явно заданий -ConfigSrc тепер передається завжди.
BUILD_EDITS = [
    ("    check_config_src = resolve_config_src(args) if check_list else None\n",
     "    check_config_src = resolve_config_src(args) if (check_list or args.ConfigSrc) else None  " + BUILD_MARK + "\n",
     "replace"),
    ("        if embed and check_config_src:\n", "        if check_config_src:\n", "replace"),
]


def _apply(text: str, edits: list) -> tuple[str, str]:
    new = text.replace("\r\n", "\n")
    for anchor, add, where in edits:
        if new.count(anchor) != 1:
            return text, f"error: змінився код скрипта (немає опорного рядка «{anchor.strip()[:60]}»)"
        if where == "before":
            new = new.replace(anchor, add + anchor)
        elif where == "after":
            new = new.replace(anchor, anchor + add)
        else:
            new = new.replace(anchor, add)
    return (new.replace("\n", "\r\n") if "\r\n" in text else new), "applied"


def patch_build_text(text: str) -> tuple[str, str]:
    if BUILD_MARK in text:
        return text, "already"
    if "if (check_list or args.ConfigSrc)" in text or "if check_config_src:\n" in text.replace("\r\n", "\n"):
        return text, "upstream"
    return _apply(text, BUILD_EDITS)


def patch_text(text: str) -> tuple[str, str]:
    """stub-db-create.py → (новий текст, статус): applied | already | upstream | error: …"""
    if MARK in text or "def scan_common_pictures" in text:
        return text, "already"
    if "CommonPictures" in text and "CommonPicture" in text.split("def main", 1)[-1]:
        return text, "upstream"
    return _apply(text, EDITS)


PATCHERS = {"stub-db-create.py": patch_text, "epf-build.py": patch_build_text}


def patch_file(f: Path) -> str:
    try:
        text = f.read_text(encoding="utf-8")
    except OSError as e:
        return f"error: {e}"
    new, status = PATCHERS[f.name](text)
    if status == "applied":
        try:
            f.write_text(new, encoding="utf-8", newline="")
        except OSError as e:
            return f"error: {e}"
    return status


def patch_tree(root: Path) -> dict[str, str]:
    """Усі копії скриптів epf-build у корені скілів (cc-1c-skills) або проєкту (.claude/.cursor/… skills)."""
    out = {}
    for d in SKILL_ROOTS:
        for name in PATCHERS:
            f = root / d / "skills" / "epf-build" / "scripts" / name
            if f.is_file():
                out[str(f.relative_to(root))] = patch_file(f)
    return out


def status(cc: str | Path) -> str:
    """Для «Стану системи»: накладено чи ні (без змін файлів)."""
    words = {"already": "накладено", "upstream": "не потрібне (є в cc-1c-skills)", "applied": "НЕ накладено"}
    res = []
    for name, fn in PATCHERS.items():
        f = Path(cc) / STUB_REL.parent / name
        if not f.is_file():
            return f"немає {name}"
        st = fn(f.read_text(encoding="utf-8", errors="replace"))[1]
        res.append(words.get(st, st))
    return res[0] if len(set(res)) == 1 else "; ".join(f"{n}: {s}" for n, s in zip(PATCHERS, res))
