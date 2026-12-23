"""BAS Асистент — внесення даних готовими полями (enter_data): довідники й документи, без коду 1С.

Для робочих баз це єдиний спосіб щось записати. Агент передає, ЩО внести, а не ЯК: обʼєкти створює сам Міст через
COM, тож у робочу базу не потрапляє ні чужий код, ні обробка-виконавець.

  * лише створення й зміна елементів довідників і документів; видалення, регістрів, констант, прав немає;
  * довідники, що зберігають код, доступ чи налаштування обмінів, закриті завжди (FORBIDDEN);
  * кожне значення після присвоєння звіряється: 1С мовчки обрізає рядки й очищає значення чужого типу;
  * запис іде звичайним шляхом (без режиму завантаження), тому перевірки самої конфігурації діють;
  * пакет — одна транзакція: або все, або нічого;
  * для скасування зберігається попередній стан; змінене кимось після нас не скасовується.
"""
from __future__ import annotations

import datetime as dt
import difflib
import json
import re
import uuid
from typing import Any

MAX_ITEMS = 200
MAX_ROWS = 3000
SHOWN_VALUE = 1000
KINDS = {"Справочник": "Справочники", "Документ": "Документы"}
KIND_ALIASES = {"catalog": "Справочник", "document": "Документ", "довідник": "Справочник", "справочник": "Справочник",
                "документ": "Документ"}
# Довідники, через які можна видати права, підкласти код або змінити обмін: вносити в них дані через чат не можна.
FORBIDDEN = re.compile(
    r"^(.*Пользовател.*|.*ГруппыДоступа.*|.*ПрофилиГруппДоступа.*|.*КлючиДоступа.*|.*ВидыДоступа.*|"
    r".*ДополнительныеОтчеты.*|.*ВнешниеОбработки.*|.*ВнешниеПечатныеФормы.*|.*ПравилаОбмена.*|.*ПравилаДляОбмена.*|"
    r".*НастройкиОбмен.*|.*СценарииОбмен.*|.*УчетныеЗаписиЭлектронн.*|.*ИдентификаторыОбъектовМетаданных.*|"
    r".*СертификатыКлючей.*|.*СертификатыЭ.*|.*ПроизвольныеЗапросы.*|.*Алгоритм.*|.*Скрипт.*)$", re.I)
FORBIDDEN_FIELDS = {"ссылка", "пометкаудаления", "проведен", "предопределенный", "версияданных",
                    "имяпредопределенныхданных", "этогруппа"}
ITEM_KEYS = {"create", "update", "as", "group", "fields", "tables", "add_rows", "fill_from", "post"}
ISO = re.compile(r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2})?)?$")
NAME = re.compile(r"^[A-Za-zА-Яа-яЁёІіЇїЄєҐґ_]\w*$")
UUID = re.compile(r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$")
TIMED = re.compile(r"\d\d:\d\d:\d\d")
AUTO_ROWS = 50                      # стільки рядків, заповнених конфігурацією, показуємо людині
LOOKUP = ("uuid", "code", "name", "number", "by")
EXAMPLE = ('[{"create": "Справочник.Контрагенты", "as": "к1", "fields": {"Наименование": "ТОВ Приклад"}}, '
           '{"create": "Документ.СчетНаОплатуПокупателю", "fields": {"Контрагент": {"$new": "к1"}}, '
           '"tables": {"Товары": [{"Номенклатура": {"$ref": "Справочник.Номенклатура", "code": "000001"}, "Количество": 2}]}}, '
           '{"update": {"$ref": "Справочник.Номенклатура", "code": "000001"}, "fields": {"Артикул": "А-1"}}]')


class EntryError(Exception):
    pass


# ───────────────────────────── перевірка пакета (без бази) ─────────────────────────────

def _full_name(name: Any, where: str) -> str:
    kind, _, obj = str(name or "").partition(".")
    kind = KIND_ALIASES.get(kind.lower(), kind)
    if kind not in KINDS or not NAME.match(obj):
        raise EntryError(f"{where}: потрібно «Справочник.Імʼя» або «Документ.Імʼя», а не «{name}». Регістри, константи "
                         "й інші обʼєкти так не змінюються")
    if FORBIDDEN.match(obj):
        raise EntryError(f"{where}: «{kind}.{obj}» зберігає права, код або налаштування обміну, тому через асистента "
                         "його не змінюють. Це робить людина в 1С")
    return f"{kind}.{obj}"


def allowed_by_list(full: str, allow: str) -> bool:
    """allow — список, який задала людина: «Документ.СчетНаОплату, Справочник.*». Порожньо — усі."""
    masks = [m.strip() for m in re.split(r"[,;\n]+", allow or "") if m.strip()]
    if not masks:
        return True
    for m in masks:
        k, _, o = m.partition(".")
        m = f"{KIND_ALIASES.get(k.lower(), k)}.{o}" if o else m
        if re.fullmatch(re.escape(m).replace(r"\*", ".*"), full, re.I):
            return True
    return False


def _check_value(v: Any, where: str, aliases: set[str]) -> None:
    if v is None or isinstance(v, (bool, int, float, str)):
        return
    if isinstance(v, dict):
        if set(v) == {"$new"}:
            if v["$new"] not in aliases:
                raise EntryError(f"{where}: у пакеті немає раніше створеного обʼєкта з \"as\": \"{v['$new']}\"")
            return
        if "$ref" in v:
            keys = [k for k in v if k != "$ref"]
            if set(keys) == {"number", "date"}:  # номери документів щороку повторюються
                if not ISO.match(str(v["date"])):
                    raise EntryError(f"{where}: date — день документа, наприклад 2026-01-31")
                keys = ["number"]
            if len(keys) > 1 or any(k not in LOOKUP for k in keys):
                raise EntryError(f"{where}: посилання — {{\"$ref\": \"Справочник.Х\", \"uuid\"|\"code\"|\"name\"|\"number\"|\"by\": …}}")
            if keys == ["by"]:
                if not (isinstance(v["by"], dict) and v["by"] and all(NAME.match(str(k)) for k in v["by"])):
                    raise EntryError(f"{where}: by — {{\"КодПоЕДРПОУ\": \"12345678\"}}")
                for k, x in v["by"].items():
                    _check_value(x, f"{where}.by.{k}", aliases)
            elif keys == ["uuid"]:
                if not UUID.match(str(v["uuid"])):
                    raise EntryError(f"{where}: неправильний uuid")
            elif keys and not isinstance(v[keys[0]], (str, int)):
                raise EntryError(f"{where}: {keys[0]} — рядок")
            if not re.match(r"^\w+\.\w+(\.\w+)?$" if not keys else r"^\w+\.\w+$", str(v["$ref"])):
                raise EntryError(f"{where}: неправильна назва в $ref")
            return
    raise EntryError(f"{where}: значення — рядок, число, true/false, дата ISO, null, {{\"$ref\": …}} або {{\"$new\": \"…\"}}")


def _check_fields(fields: Any, where: str, aliases: set[str]) -> dict:
    if not isinstance(fields, dict):
        raise EntryError(f"{where}: потрібен обʼєкт {{Реквізит: значення}}")
    for k, v in fields.items():
        if not NAME.match(str(k)) or str(k).lower() in FORBIDDEN_FIELDS:
            raise EntryError(f"{where}: реквізит «{k}» так не змінюється")
        _check_value(v, f"{where}.{k}", aliases)
    return dict(fields)


def _check_tables(tables: Any, where: str, aliases: set[str]) -> dict:
    if not isinstance(tables, dict):
        raise EntryError(f"{where}: потрібен обʼєкт {{ТабличнаЧастина: [рядки]}}")
    out = {}
    for name, rows in tables.items():
        if not NAME.match(str(name)) or not isinstance(rows, list):
            raise EntryError(f"{where}.{name}: потрібен список рядків [{{Реквізит: значення}}]")
        out[name] = [_check_fields(r, f"{where}.{name}[{i + 1}]", aliases) for i, r in enumerate(rows)]
    return out


def check_items(items: Any, allow: str = "", may_post: bool = True) -> list[dict]:
    """Пакет від агента → перевірений список. Кожному новому обʼєкту одразу дається uuid: він той самий у
    попередньому перегляді й під час запису, тож обʼєкти пакета можуть посилатися один на одного."""
    if not isinstance(items, list) or not items:
        raise EntryError("items: потрібен список, наприклад " + EXAMPLE)
    if len(items) > MAX_ITEMS:
        raise EntryError(f"у пакеті {len(items)} обʼєктів, найбільше {MAX_ITEMS}. Розділіть на кілька пакетів")
    out, aliases, seen, rows = [], set(), set(), 0
    now = dt.datetime.now().isoformat(timespec="seconds")
    for n, it in enumerate(items, 1):
        where = f"items[{n}]"
        if not isinstance(it, dict) or ("create" in it) == ("update" in it):
            raise EntryError(f"{where}: потрібне або create, або update. Приклад: {EXAMPLE}")
        extra = set(it) - ITEM_KEYS
        if extra:
            raise EntryError(f"{where}: невідомі ключі {', '.join(sorted(extra))}. Можна: {', '.join(sorted(ITEM_KEYS))}")
        r: dict = {"n": n, "post": it.get("post")}
        if "create" in it:
            r.update(op="create", object=_full_name(it["create"], where), uuid=str(uuid.uuid4()), group=bool(it.get("group")))
            if it.get("add_rows"):
                raise EntryError(f"{where}: для нового обʼєкта рядки передавайте в tables")
        else:
            ref = it["update"]
            if not isinstance(ref, dict) or "$ref" not in ref or len(set(ref) - {"date"}) != 2:
                raise EntryError(f"{where}: update — {{\"$ref\": \"Справочник.Х\", \"code\": \"…\"}}")
            _check_value(ref, where, aliases)
            r.update(op="update", object=_full_name(ref["$ref"], where), ref=ref, group=False)
            if it.get("fill_from") is not None or it.get("as") or it.get("group"):
                raise EntryError(f"{where}: fill_from, as і group — лише для create")
            key = json.dumps(ref, ensure_ascii=False, sort_keys=True)
            if key in seen:
                raise EntryError(f"{where}: цей обʼєкт уже змінюється в пакеті. Зберіть усі його зміни в один елемент")
            seen.add(key)
        if not allowed_by_list(r["object"], allow):
            raise EntryError(f"{where}: «{r['object']}» немає серед обʼєктів, які людина дозволила вносити ({allow})")
        doc = r["object"].startswith("Документ.")
        if r["group"] and doc:
            raise EntryError(f"{where}: група буває лише в довідника")
        if r["post"] is not None and not isinstance(r["post"], bool):
            raise EntryError(f"{where}: post — true або false")
        if r["post"] and not doc:
            raise EntryError(f"{where}: проводити можна лише документ")
        if r["post"] and not may_post:
            raise EntryError(f"{where}: проводити документи через асистента в цій базі не дозволено. Приберіть post: документ "
                             "запишеться непроведеним, а проведе його людина в 1С")
        r["fields"] = _check_fields(it.get("fields") or {}, f"{where}.fields", aliases)
        r["tables"] = _check_tables(it.get("tables") or {}, f"{where}.tables", aliases)
        r["add_rows"] = _check_tables(it.get("add_rows") or {}, f"{where}.add_rows", aliases)
        if {k.lower() for k in r["tables"]} & {k.lower() for k in r["add_rows"]}:
            raise EntryError(f"{where}: одну табличну частину або замінюють (tables), або доповнюють (add_rows)")
        if it.get("fill_from") is not None:
            if not isinstance(it["fill_from"], dict):
                raise EntryError(f"{where}: fill_from — посилання на документ-підставу")
            _check_value(it["fill_from"], f"{where}.fill_from", aliases)
        r["fill_from"] = it.get("fill_from")
        # дату нового документа фіксуємо зараз: людина схвалює саме її
        r["date"] = now if doc and r["op"] == "create" and "дата" not in {k.lower() for k in r["fields"]} else ""
        if r["op"] == "update" and not (r["fields"] or r["tables"] or r["add_rows"] or r["post"] is not None):
            raise EntryError(f"{where}: немає чого змінювати")
        rows += sum(len(x) for x in [*r["tables"].values(), *r["add_rows"].values()])
        r["as"] = str(it.get("as") or "")
        if r["as"]:
            if r["as"] in aliases:
                raise EntryError(f"{where}: \"as\": \"{r['as']}\" уже є в пакеті")
            aliases.add(r["as"])
        out.append(r)
    if rows > MAX_ROWS:
        raise EntryError(f"у табличних частинах {rows} рядків, найбільше {MAX_ROWS}. Розділіть на кілька пакетів")
    return out


# ───────────────────────────── робота з базою (у COM-потоці) ─────────────────────────────

def _near(name: str, names: list[str]) -> list[str]:
    """Схожі імена. Українські й російські літери вважаємо однаковими: «Клієнт» і «Клиент», «Опис» і «Описание»."""
    flat = lambda x: x.lower().translate(str.maketrans("іїєґё", "ииегe"))  # noqa: E731
    by = {flat(n): n for n in names}
    close = difflib.get_close_matches(flat(name), list(by), 5, 0.6)
    return [by[k] for k in dict.fromkeys(close + [k for k in by if flat(name)[:4] in k])][:8]


def com_text(e: Exception) -> str:
    """Текст помилки 1С із винятку COM без кодів і кортежів."""
    info = getattr(e, "excepinfo", None)
    if info and len(info) > 2 and info[2]:
        return str(info[2]).strip()
    return str(e).strip()


def _messages(c) -> list[str]:
    try:
        a = c.ПолучитьСообщенияПользователю(True)
        return [str(a.Получить(i).Текст).strip() for i in range(int(a.Количество()))]
    except Exception:  # noqa: BLE001
        return []


def _key(c, v) -> str:
    return str(c.ЗначениеВСтрокуВнутр(v))


def _rollback(c) -> None:
    try:
        while c.ТранзакцияАктивна():
            c.ОтменитьТранзакцию()
    except Exception:  # noqa: BLE001
        pass


def plain(v):
    if isinstance(v, str) and ISO.match(v):
        return dt.datetime.fromisoformat(v.replace(" ", "T")).replace(tzinfo=dt.timezone.utc)
    return v


class Writer:
    """Пакет у памʼяті зʼєднання: build() створює обʼєкти й перевіряє значення, write() записує.
    expect: версії змінюваних обʼєктів, які бачила людина ({номер: версія})."""

    def __init__(self, c, items: list[dict], ref_fn, expect: dict | None = None):
        self.c, self.items, self.ref_fn, self.expect = c, items, ref_fn, expect or {}
        self.new: dict[str, Any] = {}
        self.labels: dict[str, str] = {}   # uuid нового обʼєкта → як назвати його людині
        self.objs: list[dict] = []
        self.basic: dict[str, Any] = {}

    # ── пошук посилань ──
    def lookup(self, v: dict, where: str):
        if "$new" in v:
            return self.new[v["$new"]]
        full = v["$ref"]
        if len(v) == 1:
            return self.ref_fn(self.c, v)  # предвизначене значення чи значення переліку
        how = next(k for k in v if k not in ("$ref", "date"))
        kind, _, obj = full.partition(".")
        kind = KIND_ALIASES.get(kind.lower(), kind)
        said = json.dumps(v, ensure_ascii=False)
        if how == "uuid":
            cond, vals = "Т.Ссылка = &З0", [self.ref_fn(self.c, {"$ref": f"{kind}.{obj}", "uuid": v["uuid"]})]
        else:
            by = v["by"] if how == "by" else {{"code": "Код", "name": "Наименование", "number": "Номер"}[how]: v[how]}
            cond = " И ".join(f"Т.{k} = &З{i}" for i, k in enumerate(by))
            vals = [self.lookup(x, where) if isinstance(x, dict) else x if how != "by" else plain(x) for x in by.values()]
            if v.get("date"):
                cond += " И Т.Дата МЕЖДУ НАЧАЛОПЕРИОДА(&З1, ДЕНЬ) И КОНЕЦПЕРИОДА(&З1, ДЕНЬ)"
                vals.append(plain(v["date"]))
        z = self.c.NewObject("Запрос")
        z.Текст = f"ВЫБРАТЬ ПЕРВЫЕ 6 Т.Ссылка КАК Ссылка, Т.ПометкаУдаления КАК Помечен ИЗ {kind}.{obj} КАК Т ГДЕ {cond}"
        try:
            for i, x in enumerate(vals):
                z.УстановитьПараметр(f"З{i}", x)
            sel = z.Выполнить().Выбрать()
        except Exception as e:  # noqa: BLE001
            raise EntryError(f"{where}: не вдалося знайти {said}: {com_text(e)[:400]}") from None
        found = []
        while sel.Следующий():
            found.append((sel.Ссылка, bool(sel.Помечен)))
        live = [x for x, dead in found if not dead] or [x for x, _ in found]
        if not live:
            raise EntryError(f"{where}: немає {said}. Нове створіть окремим елементом пакета (create з \"as\") і вкажіть "
                             "{\"$new\": \"…\"}")
        if len(live) > 1:
            some = "; ".join(f"{self.c.String(x)} (uuid {self.c.String(x.УникальныйИдентификатор())})" for x in live[:5])
            raise EntryError(f"{where}: {said} знайдено кілька разів: {some}. Уточніть через " + ("date або uuid" if how == "number" else "uuid"))
        return live[0]

    # ── типи реквізитів ──
    def _types(self, tip) -> dict:
        c = self.c
        if not self.basic:  # функції Тип() через COM немає
            self.basic = {k: c.NewObject("ОписаниеТипов", n).Типы().Получить(0) for k, n in (("string", "Строка"), ("date", "Дата"))}
        out = {**{k: bool(tip.СодержитТип(t)) for k, t in self.basic.items()}, "refs": []}
        arr = tip.Типы()
        for i in range(int(arr.Количество())):
            try:
                m = c.Метаданные.НайтиПоТипу(arr.Получить(i))
                if m is not None:
                    out["refs"].append(str(m.ПолноеИмя()))
            except Exception:  # noqa: BLE001
                continue
        return out

    def _attrs(self, md, common: bool) -> dict[str, tuple[str, Any]]:
        """Імʼя реквізиту в нижньому регістрі → (імʼя, опис типів): стандартні, власні й загальні."""
        out: dict[str, tuple[str, Any]] = {}

        def take(coll) -> None:
            for i in range(int(coll.Количество())):
                a = coll.Получить(i)
                out.setdefault(str(a.Имя).lower(), (str(a.Имя), a.Тип))
        take(md.Реквизиты)
        try:
            for a in md.СтандартныеРеквизиты:
                out.setdefault(str(a.Имя).lower(), (str(a.Имя), a.Тип))
        except Exception:  # noqa: BLE001
            pass
        if common:
            try:
                take(self.c.Метаданные.ОбщиеРеквизиты)
            except Exception:  # noqa: BLE001 — режим сумісності 8.2.13 і старіші
                pass
        return out

    def convert(self, v, tip, where: str):
        c = self.c
        if v is None:
            return tip.ПривестиЗначение()
        if isinstance(v, dict):
            return self.lookup(v, where)
        if not isinstance(v, str):
            return v
        t = self._types(tip)
        if t["date"] and ISO.match(v):
            return plain(v)
        if t["string"]:
            return v
        if len(t["refs"]) == 1:  # рядок для реквізиту одного типу: значення переліку або елемент за назвою
            kind, _, obj = t["refs"][0].partition(".")
            if kind == "Перечисление":
                vals = c.Метаданные.Перечисления.Найти(obj).ЗначенияПеречисления
                names = [(str(x.Имя), str(x.Синоним)) for x in (vals.Получить(i) for i in range(int(vals.Количество())))]
                hit = next((n for n, s in names if v.lower() in (n.lower(), s.lower())), None)
                if not hit:
                    raise EntryError(f"{where}: немає значення «{v}» у переліку {obj}. Є: {', '.join(n for n, _ in names[:20])}")
                return getattr(getattr(c.Перечисления, obj), hit)
            if kind == "Справочник":
                return self.lookup({"$ref": t["refs"][0], "name": v}, where)
        raise EntryError(f"{where}: «{v[:60]}» не підходить за типом. Очікується "
                         + (", ".join(t["refs"][:6]) or str(c.String(tip))) + (": передайте {\"$ref\": …}" if t["refs"] else ""))

    def set_fields(self, target, attrs: dict, fields: dict, where: str) -> list[tuple[str, str, str]]:
        """Записати значення й перевірити, що 1С прийняла саме їх. → [(реквізит, було, стало)]"""
        done = []
        for name, v in fields.items():
            a = attrs.get(name.lower())
            if not a:
                near = _near(name, [n for n, _ in attrs.values()])
                raise EntryError(f"{where}: немає реквізиту «{name}»" + (f". Схожі: {', '.join(near)}" if near else ""))
            real, tip = a
            val = self.convert(v, tip, f"{where}.{real}")
            old = self.show(getattr(target, real))
            try:
                setattr(target, real, val)
                back = getattr(target, real)
            except Exception as e:  # noqa: BLE001
                raise EntryError(f"{where}.{real}: 1С не прийняла значення: {com_text(e)[:300]}") from None
            self._same(val, back, tip, f"{where}.{real}")
            done.append((real, old, self.show(back)))
        return done

    def _same(self, val, back, tip, where: str) -> None:
        if isinstance(val, bool):
            if isinstance(back, bool) and back == val:
                return
        elif isinstance(val, (int, float)):
            if not isinstance(back, bool):
                try:
                    if abs(float(back) - float(val)) < 1e-9:
                        return
                except (TypeError, ValueError):
                    pass
                else:
                    raise EntryError(f"{where}: число {val} не вміщається, 1С записала б {back} ({self.c.String(tip)})")
        elif isinstance(val, str):
            if isinstance(back, str):
                if back.rstrip() == val.rstrip():
                    return
                if back.strip() and val.startswith(back.rstrip()):
                    raise EntryError(f"{where}: рядок із {len(val)} символів не вміщається, 1С обрізала б його до {len(back)}")
        elif isinstance(val, dt.datetime):
            if hasattr(back, "year"):
                b = back.replace(tzinfo=dt.timezone.utc)
                if b == val or (b.date() == val.date() and not (b.hour or b.minute or b.second)):
                    return
        elif _key(self.c, val) == _key(self.c, back):
            return
        raise EntryError(f"{where}: значення не підходить за типом, 1С залишила б «{self.show(back)}». "
                         f"Тип реквізиту: {self.c.String(tip)}")

    def show(self, v) -> str:
        if v is None:
            return ""
        if isinstance(v, bool):
            return "Так" if v else "Ні"
        if isinstance(v, (int, float)):
            return str(int(v)) if float(v).is_integer() else repr(round(float(v), 6))
        if hasattr(v, "isoformat"):
            v = v.replace(tzinfo=None)
            if v.year == 1:
                return ""
            return f"{v:%d.%m.%Y}" + (f" {v:%H:%M:%S}" if (v.hour or v.minute or v.second) else "")
        if not isinstance(v, str):
            try:
                u = str(self.c.String(v.УникальныйИдентификатор())).lower()
                if u in self.labels:
                    return self.labels[u]
            except Exception:  # noqa: BLE001 — не посилання
                pass
            v = str(self.c.String(v))
        v = v.strip()
        return v if len(v) <= SHOWN_VALUE else v[:SHOWN_VALUE] + f"… (ще {len(v) - SHOWN_VALUE} символів)"

    # ── складання ──
    def _create(self, it: dict, manager, kind: str, where: str, warn: list[str]):
        obj = (manager.СоздатьДокумент() if kind == "Документ" else
               manager.СоздатьГруппу() if it["group"] else manager.СоздатьЭлемент())
        ref = manager.ПолучитьСсылку(self.c.NewObject("УникальныйИдентификатор", it["uuid"]))
        obj.УстановитьСсылкуНового(ref)
        if it["group"]:
            return obj, ref
        based = self.lookup(it["fill_from"], f"{where}.fill_from") if it["fill_from"] is not None else None
        try:  # як під час створення вручну: значення за замовчуванням з конфігурації
            obj.Заполнить(based if based is not None else self.c.NewObject("Структура"))
        except Exception as e:  # noqa: BLE001
            if based is not None:
                raise EntryError(f"{where}: не вдалося заповнити на підставі: {com_text(e)[:400]}") from None
            warn.append(f"значення за замовчуванням не заповнились: {com_text(e)[:200]}")
        if it["date"]:
            obj.Дата = plain(it["date"])
        return obj, ref

    def _tables(self, it: dict, md, obj, where: str) -> list[dict]:
        out = []
        for mode, src in (("replace", it["tables"]), ("add", it["add_rows"])):
            for tname, rows in src.items():
                tmd = md.ТабличныеЧасти.Найти(tname)
                if tmd is None:
                    have = [str(md.ТабличныеЧасти.Получить(i).Имя) for i in range(int(md.ТабличныеЧасти.Количество()))]
                    raise EntryError(f"{where}: немає табличної частини «{tname}». Є: {', '.join(have) or 'жодної'}")
                tc, attrs, shown = getattr(obj, str(tmd.Имя)), self._attrs(tmd, False), []
                attrs.pop("номерстроки", None)
                had = int(tc.Количество())
                if mode == "replace":
                    tc.Очистить()
                for i, r in enumerate(rows, 1):
                    row = tc.Добавить()
                    shown.append([(k, new) for k, _, new in self.set_fields(row, attrs, r, f"{where}.{tname}[{i}]")])
                out.append({"name": str(tmd.Имя), "mode": mode, "had": had, "rows": shown})
        return out

    def _auto_tables(self, it: dict, md, obj) -> list[dict]:
        """Рядки, які конфігурація заповнила сама (наприклад, на підставі): людина має бачити й їх."""
        given = {t.lower() for t in (*it["tables"], *it["add_rows"])}
        out = []
        for i in range(int(md.ТабличныеЧасти.Количество())):
            tmd = md.ТабличныеЧасти.Получить(i)
            name = str(tmd.Имя)
            tc = getattr(obj, name)
            n = int(tc.Количество())
            if name.lower() in given or not n:
                continue
            attrs = [real for real, _ in self._attrs(tmd, False).values() if real != "НомерСтроки"]
            rows = []
            for j in range(min(n, AUTO_ROWS)):
                row = tc.Получить(j)
                vals = ((a, getattr(row, a)) for a in attrs)
                rows.append([(a, self.show(v)) for a, v in vals if not isinstance(v, bool) and v not in ("", 0, None) and self.show(v)])
            out.append({"name": name, "count": n, "rows": rows})
        return out

    def build(self) -> list[dict]:
        c = self.c
        for it in self.items:
            where = f"items[{it['n']}]"
            kind, _, name = it["object"].partition(".")
            md = getattr(c.Метаданные, KINDS[kind]).Найти(name)
            if md is None:
                raise EntryError(f"{where}: у конфігурації немає «{it['object']}». Точну назву дає list_metadata")
            manager = getattr(getattr(c, KINDS[kind]), str(md.Имя))
            title, attrs, version, posted, warn, auto = str(md.Синоним or name), self._attrs(md, True), "", False, [], []
            auto_tables = []
            if it["op"] == "create":
                obj, ref = self._create(it, manager, kind, where, warn)
            else:
                ref = self.lookup(it["ref"], where)
                obj = ref.ПолучитьОбъект()
                if obj is None:
                    raise EntryError(f"{where}: обʼєкт не знайдено")
                version = str(obj.ВерсияДанных)
                if self.expect.get(it["n"], version) != version:
                    raise EntryError(f"«{self.show(ref)}» змінили після перегляду, тому нічого не записано. Повторіть enter_data")
                posted = kind == "Документ" and bool(obj.Проведен)
                if posted and it["post"] is None:
                    raise EntryError(f"{where}: документ «{self.show(ref)}» проведено. Щоб змінити його, вкажіть \"post\": true "
                                     "(перепровести), якщо це дозволено в цій базі")
                if posted and it["post"] is False:
                    raise EntryError(f"{where}: скасовувати проведення через асистента не можна, це робить людина в 1С")
            changed = self.set_fields(obj, attrs, it["fields"], where)
            tables = self._tables(it, md, obj, where)
            if it["op"] == "create":
                given = {k.lower() for k in it["fields"]}
                for key, (real, _tip) in attrs.items():
                    if key in given or key in FORBIDDEN_FIELDS or key in ("номер", "код"):
                        continue
                    try:
                        val = getattr(obj, real)
                        if not isinstance(val, bool) and c.ЗначениеЗаполнено(val):
                            auto.append((real, self.show(val)))
                    except Exception:  # noqa: BLE001
                        continue
                if not it["group"]:
                    auto_tables = self._auto_tables(it, md, obj)
                label = next((new for k, _, new in changed if k == "Наименование"), "") or title
                self.labels[it["uuid"].lower()] = f"{label} [новий, №{it['n']} у пакеті]"
                if it["as"]:
                    self.new[it["as"]] = ref
                if kind == "Справочник" and not it["group"]:
                    warn += self._twins(it["object"], obj)
            try:
                _messages(c)
                if not obj.ПроверитьЗаполнение():
                    warn.append("перевірка заповнення: " + ("; ".join(_messages(c)) or "є незаповнені обовʼязкові реквізити"))
            except Exception as e:  # noqa: BLE001
                warn.append(f"перевірку заповнення не виконано: {com_text(e)[:200]}")
            self.objs.append({"item": it, "obj": obj, "ref": ref, "kind": kind, "title": title, "version": version,
                              "posted": posted, "changed": changed, "tables": tables, "auto": auto, "auto_tables": auto_tables, "warn": warn})
        return self.objs

    def _twins(self, full: str, obj) -> list[str]:
        """Елемент із такою самою назвою вже є: найчастіша помилка під час внесення."""
        try:
            name = str(obj.Наименование).strip()
            if not name:
                return []
            z = self.c.NewObject("Запрос")
            z.Текст = f"ВЫБРАТЬ ПЕРВЫЕ 3 Т.Код КАК Код ИЗ {full} КАК Т ГДЕ Т.Наименование = &Н И НЕ Т.ПометкаУдаления"
            z.УстановитьПараметр("Н", name)
            sel, codes = z.Выполнить().Выбрать(), []
            while sel.Следующий():
                codes.append(str(sel.Код).strip())
            return [f"елемент з назвою «{name}» уже є (код {', '.join(codes)})"] if codes else []
        except Exception:  # noqa: BLE001 — у довідника може не бути коду чи назви
            return []

    def versions(self) -> dict:
        return {o["item"]["n"]: o["version"] for o in self.objs if o["version"]}

    # ── картка для людини ──
    def card(self, full: bool = True) -> str:
        """full=False — лише те, що задав агент: саме це звіряється між переглядом і записом."""
        out = []
        for o in self.objs:
            it = o["item"]
            if it["op"] == "create":
                what = f"Новий документ «{o['title']}»" if o["kind"] == "Документ" else (
                    f"Нова група в довіднику «{o['title']}»" if it["group"] else f"Новий елемент довідника «{o['title']}»")
            else:
                what = f"Зміна: «{o['title']}», {self.show(o['ref'])}"
            if o["kind"] == "Документ":
                what += ", буде проведено" if it["post"] else ", без проведення"
            out.append(f"{it['n']}. {what}")
            if it["date"]:
                out.append(f"   Дата: {self.show(plain(it['date']))}")
            for k, old, new in o["changed"]:
                out.append(f"   {k}: " + (f"{old or '(порожньо)'} → " if it["op"] == "update" else "") + (new or "(порожньо)"))
            for t in o["tables"]:
                head = "" if it["op"] == "create" else (
                    f" (усі рядки замінюються, було {t['had']})" if t["mode"] == "replace" else f" (додаються до {t['had']})")
                out.append(f"   {t['name']}, рядків {len(t['rows'])}{head}:")
                for i, r in enumerate(t["rows"], 1):
                    out.append(f"     {i}) " + "; ".join(f"{k}: {v or '(порожньо)'}" for k, v in r))
            if full:
                auto = [(k, v) for k, v in o["auto"] if not (it["date"] and k == "Дата")]
                if auto:
                    out.append("   заповнює сама конфігурація: " + "; ".join(f"{k}: {v}" for k, v in auto[:30])
                               + (f"; ще {len(auto) - 30}" if len(auto) > 30 else ""))
                for t in o["auto_tables"]:
                    out.append(f"   {t['name']}, рядків {t['count']} (заповнює сама конфігурація):")
                    out += [f"     {i}) " + "; ".join(f"{k}: {v}" for k, v in r[:12]) for i, r in enumerate(t["rows"], 1)]
                    if t["count"] > len(t["rows"]):
                        out.append(f"     … ще {t['count'] - len(t['rows'])}")
                out += [f"   ⚠ {w}" for w in o["warn"]]
        return "\n".join(out)

    def signature(self) -> str:
        """Усе, що людина бачила й що має лишитися таким самим до запису. Значення з часом доби пропускаємо: вони
        залежать від хвилини заповнення."""
        auto = [[[k, v] for k, v in o["auto"] if not TIMED.search(v)] for o in self.objs]
        return json.dumps([self.card(False), auto, [o["auto_tables"] for o in self.objs]], ensure_ascii=False)

    # ── запис ──
    def write(self, dry: bool, tag: str = "") -> dict:
        """Усі обʼєкти однією транзакцією. dry — відкотити (лише копії)."""
        c = self.c
        locked = []
        now = None
        try:
            for o in self.objs:
                if o["item"]["op"] != "update":
                    continue
                try:
                    o["obj"].Заблокировать()
                    locked.append(o["obj"])
                except Exception as e:  # noqa: BLE001
                    raise EntryError(f"«{self.show(o['ref'])}» зараз редагує інший користувач, нічого не записано: "
                                     f"{com_text(e)[:200]}") from None
                o["before"] = _xml(c, o["ref"].ПолучитьОбъект())
            _messages(c)
            c.НачатьТранзакцию()
            for o in self.objs:
                now = o
                if o["kind"] == "Документ":
                    mode = c.РежимЗаписиДокумента
                    o["obj"].Записать(mode.Проведение if o["item"]["post"] else mode.Запись)
                else:
                    o["obj"].Записать()
            now = None
            if dry:
                return self._result(False)  # відкочує finally
            c.ЗафиксироватьТранзакцию()
        except EntryError:
            raise
        except Exception as e:  # noqa: BLE001
            said = _messages(c)
            where = f"№{now['item']['n']} ({now['title']}): " if now else ""
            raise EntryError(f"нічого не записано. {where}{com_text(e)[:1500]}"
                             + (" | " + "; ".join(said)[:1500] if said else "")) from None
        finally:
            _rollback(c)  # після успішної фіксації активної транзакції немає
            for x in locked:
                try:
                    x.Разблокировать()
                except Exception:  # noqa: BLE001
                    pass
        res = self._result(True)
        if tag:
            _log(c, tag)
        return res

    def _result(self, committed: bool) -> dict:
        """Після фіксації дані вже в базі, тому тут ніщо не повинно виглядати як відмова: чого не дізналися, того немає."""
        rows = []
        for o in self.objs:
            r = {"n": o["item"]["n"], "op": o["item"]["op"], "object": o["item"]["object"]}
            if committed:
                r.update(_version="", _was=self.expect.get(o["item"]["n"], ""), _before=o.get("before", ""), _posted=o["posted"])
            try:
                r["uuid"] = str(self.c.String(o["ref"].УникальныйИдентификатор()))
                r["title"] = str(self.c.String(o["obj"])).strip()
                if o["kind"] == "Документ":
                    r["number"], r["posted"] = str(o["obj"].Номер).strip(), bool(o["obj"].Проведен)
                if committed:
                    r["_version"] = _version(self.c, o["item"]["object"], o["ref"])
                if o["kind"] != "Документ":
                    r["code"] = str(o["obj"].Код).strip()
            except Exception:  # noqa: BLE001 — наприклад, довідник без коду
                pass
            rows.append(r)
        said = _messages(self.c)
        return {"written": rows, **({"messages": said[:30]} if said else {})}


def _log(c, text: str) -> None:
    """Слід у журналі реєстрації самої бази: видно, що дані вніс асистент."""
    try:
        c.ЗаписьЖурналаРегистрации("BAS Асистент.Внесення даних", c.УровеньЖурналаРегистрации.Информация, None, None, text)
    except Exception:  # noqa: BLE001
        pass


def _xml(c, obj) -> str:
    w = c.NewObject("ЗаписьXML")
    w.УстановитьСтроку()
    c.СериализаторXDTO.ЗаписатьXML(w, obj)
    return str(w.Закрыть())


def _version(c, full: str, ref) -> str:
    z = c.NewObject("Запрос")
    z.Текст = f"ВЫБРАТЬ Т.ВерсияДанных КАК Версия ИЗ {full} КАК Т ГДЕ Т.Ссылка = &С"
    z.УстановитьПараметр("С", ref)
    sel = z.Выполнить().Выбрать()
    return str(sel.Версия) if sel.Следующий() else ""


# ───────────────────────────── скасування пакета ─────────────────────────────

def undo_card(done: dict) -> str:
    out = [f"Скасувати внесене {done['ts'].replace('T', ' о ')} (пакет {done['id']}):"]
    for r in reversed(done["written"]):
        out.append(f"{r['n']}. {r['title']}: " + (
            "позначити на видалення" + (" (проведення теж скасується)" if r.get("posted") else "") if r["op"] == "create"
            else "повернути попередній вміст" + (" і перепровести" if r.get("_posted") else "")))
    return "\n".join(out)


def undo(c, done: dict, ref_fn, tag: str = "") -> dict:
    """Нове — позначити на видалення, змінене — повернути. Якщо хтось уже змінив обʼєкт після нас, не чіпаємо нічого."""
    objs = []
    for r in reversed(done["written"]):
        ref = ref_fn(c, {"$ref": r["object"], "uuid": r["uuid"]})
        v = _version(c, r["object"], ref)
        if not v or v != r["_version"]:
            raise EntryError(f"«{r['title']}» " + ("змінили" if v else "видалили") + " після внесення, тому нічого не скасовано. "
                             "Виправте це в 1С вручну")
        objs.append((r, ref))
    _messages(c)
    now = None
    try:
        c.НачатьТранзакцию()
        for r, ref in objs:
            now = r
            if r["op"] == "create":
                ref.ПолучитьОбъект().УстановитьПометкуУдаления(True)
                continue
            rd = c.NewObject("ЧтениеXML")
            rd.УстановитьСтроку(r["_before"])
            obj = c.СериализаторXDTO.ПрочитатьXML(rd)
            if r["object"].startswith("Документ."):
                obj.Записать(c.РежимЗаписиДокумента.Проведение if r.get("_posted") else c.РежимЗаписиДокумента.Запись)
            else:
                obj.Записать()
        now = None
        c.ЗафиксироватьТранзакцию()
    except Exception as e:  # noqa: BLE001
        said = _messages(c)
        raise EntryError(f"нічого не скасовано. {now['title'] + ': ' if now else ''}{com_text(e)[:1500]}"
                         + (" | " + "; ".join(said)[:1000] if said else "")) from None
    finally:
        _rollback(c)
    if tag:
        _log(c, tag)
    back = []  # повернутий обʼєкт — той самий, що й до пакета, лише з новою версією: попередній пакет теж можна скасувати
    for r, ref in objs:
        if r["op"] == "update" and r.get("_was"):
            try:
                back.append({"uuid": r["uuid"], "was": r["_was"], "now": _version(c, r["object"], ref)})
            except Exception:  # noqa: BLE001
                pass
    return {"undone": [{"title": r["title"], "action": "позначено на видалення" if r["op"] == "create" else "повернуто"}
                       for r, _ in objs], "_back": back}
