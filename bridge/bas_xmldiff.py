"""Порівняння двох XML-файлів вивантаження 1С за змістом.

Платформа, вивантажуючи файл назад, міняє порядок властивостей, префікси просторів імен, пропуски й порожні
елементи. Змісту це не змінює, тож звірка після завантаження не має вважати таке розбіжністю."""
import io
import re
import xml.etree.ElementTree as ET

QNAME = re.compile(r"^([A-Za-z_][\w.\-]*):([\w.\-]+)$")
IDENTITY = {"name", "id", "uuid"}  # елементи форми, реквізити тощо: їхній порядок має значення
UNORDERED_LISTS = {  # (тег батька, тег елемента): склад без порядку
    ("ExchangePlanContent", "Item"), ("Source", "Type"),
    ("outputParameters", "item"), ("appearance", "item"),  # СКД: параметри з іменами
}
# (батько або "", тег, значення): значення за замовчуванням, яких платформа не вивантажує
DEFAULTS = {("", "viewMode", "QuickAccess"),  # СКД
            ("AutoCommandBar", "Autofill", "true")}  # командна панель форми; у таблиць Autofill має інший зміст


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _text(s: str | None, has_children: bool) -> str:
    s = (s or "").replace("\r\n", "\n")
    if not s.strip() and (has_children or "\n" in s or not s):
        return ""
    return "\n".join(ln.rstrip() for ln in s.split("\n"))


def parse(data: bytes) -> tuple:
    """Вузол: (тег, атрибути, текст, діти) у канонічному вигляді. Префікси у значеннях розкрито в URI."""
    ns: list[tuple[str, str]] = []
    stack: list[list] = []
    pending = 0
    root = None

    def value(s: str) -> str:
        m = QNAME.match(s)
        if m:
            uri = next((u for p, u in reversed(ns) if p == m.group(1)), None)
            if uri:
                return f"{{{uri}}}{m.group(2)}"
        return s

    for event, x in ET.iterparse(io.BytesIO(data), events=("start-ns", "start", "end")):
        if event == "start-ns":
            ns.append(x)
            pending += 1
        elif event == "start":
            attrs = tuple(sorted((k, value(v)) for k, v in x.attrib.items() if (_local(k), v) != ("formatted", "false")))
            stack.append([attrs, [], pending, _local(x.tag)])
            pending = 0
        else:
            attrs, kids, declared, tag = stack.pop()
            text = value(_text(x.text, bool(kids)))
            kids = _order(tag, kids)
            node = (x.tag, attrs, text, tuple(kids))
            if declared:
                del ns[-declared:]
            x.clear()
            if stack:
                default = ("", tag, text) in DEFAULTS or (stack[-1][3], tag, text) in DEFAULTS
                if (attrs or text or kids) and not default:  # <Comment/> і відсутній Comment — те саме
                    stack[-1][1].append(node)
            else:
                root = node
    return root


def _order(parent: str, kids: list[tuple]) -> list[tuple]:
    if any(k in IDENTITY for n in kids for k, _v in n[1]):
        return kids
    if kids and all((parent, _local(n[0])) in UNORDERED_LISTS for n in kids):
        return sorted(kids, key=repr)
    return sorted(kids, key=lambda n: n[0])  # стійке: однакові теги лишаються у своєму порядку


def _show(n: tuple) -> str:
    text = n[2] or " ".join(f'{_local(k)}="{_local(v)}"' for k, v in n[1])
    return f"<{_local(n[0])}>" + (f" {text[:80]}" if text else "")


def differences(a: tuple, b: tuple, limit: int = 3) -> list[str]:
    """Перші відмінності з шляхом до елемента. a — файл, b — база."""
    out: list[str] = []

    def walk(x: tuple, y: tuple, path: str) -> None:
        if len(out) >= limit or x == y:
            return
        if x[1] != y[1] or x[2] != y[2]:
            out.append(f"{path}: у файлі {_show(x)}, у базі {_show(y)}")
            return
        i = j = 0
        xs, ys = x[3], y[3]
        seen: dict[str, int] = {}
        while (i < len(xs) or j < len(ys)) and len(out) < limit:
            p = xs[i] if i < len(xs) else None
            q = ys[j] if j < len(ys) else None
            if p is not None and p == q:
                seen[p[0]] = seen.get(p[0], 0) + 1
                i, j = i + 1, j + 1
            elif p is not None and (q is None or q in xs[i + 1:]):
                out.append(f"{path}: лише у файлі {_show(p)}")
                i += 1
            elif q is not None and (p is None or p in ys[j + 1:]):
                out.append(f"{path}: лише в базі {_show(q)}")
                j += 1
            elif p[0] == q[0]:
                seen[p[0]] = seen.get(p[0], 0) + 1
                walk(p, q, f"{path}/{_local(p[0])}[{seen[p[0]]}]")
                i, j = i + 1, j + 1
            elif p[0] in [n[0] for n in ys[j + 1:]]:
                out.append(f"{path}: лише в базі {_show(q)}")
                j += 1
            else:
                out.append(f"{path}: лише у файлі {_show(p)}")
                i += 1

    if a[0] != b[0]:
        return [f"різні кореневі елементи: {_local(a[0])} / {_local(b[0])}"]
    walk(a, b, _local(a[0]))
    return out
