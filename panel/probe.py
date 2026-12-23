"""Перевірка підключення до бази для Пульта (запускається окремим процесом).

stdin: JSON з описом бази (type, path | server+ref, user, password, v8path).
stdout: JSON {"ok": true, ...відомості про конфігурацію} або {"ok": false, "error": "..."}.
Окремий процес — щоб COM-зʼєднання з 1С не жило у вікні Пульта й гарантовано закривалось.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "bridge"))


def main() -> dict:
    db = json.loads(sys.stdin.buffer.read().decode("utf-8"))
    db.setdefault("id", "probe")
    import pythoncom
    pythoncom.CoInitialize()
    import bas_bridge as bb

    c = bb._connect(db)
    md = c.Метаданные
    info = {"ok": True, "config": md.Имя, "synonym": md.Синоним, "version": md.Версия,
            "platform": c.NewObject("СистемнаяИнформация").ВерсияПриложения}
    for prop, key in (("РежимСовместимости", "compatibility"), ("ОсновнойРежимЗапуска", "run_mode")):
        try:
            info[key] = c.String(getattr(md, prop))
        except Exception:  # noqa: BLE001
            info[key] = ""
    mode = info["run_mode"].lower()
    if db.get("disable_jobs"):  # свіжа копія: завдання (обміни, пошта) вимикаємо в самій базі
        info["jobs_disabled"] = bb.disable_jobs(c)
    info["full_rights"] = bb.full_rights(c)
    info["forms"] = "звичайні" if ("обычн" in mode or "ordinary" in mode or "звичайн" in mode) else "керовані"
    return info


if __name__ == "__main__":
    try:
        out = main()
    except Exception as e:  # noqa: BLE001
        out = {"ok": False, "error": str(e)}
    sys.stdout.buffer.write(json.dumps(out, ensure_ascii=False).encode("utf-8"))
    sys.stdout.flush()
