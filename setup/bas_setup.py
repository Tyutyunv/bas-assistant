"""BAS Асистент — налаштування після встановлення (викликає install.ps1).

python bas_setup.py init --data-dir D:\\BAS-Assistant [--connect auto|none|claude-desktop,cursor,...]
                         [--project D:\\Claude] [--no-shortcut] [--no-panel]

Що робить:
  1. каталог даних + config.json (наявні налаштування не перезаписує — це оновлення);
  2. location.json, щоб Пульт і Міст знаходили налаштування без змінних середовища;
  3. підключає Міст до встановлених агентів (Claude Desktop, Cursor, OpenCode, VS Code, Windsurf, Gemini, Codex);
  4. ярлики «BAS Асистент — Пульт» на робочому столі й у меню «Пуск»;
  5. відкриває Пульт.
Наприкінці друкує один рядок JSON з підсумком — його читає AI-агент, що запускав встановлення.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "bridge"))
import bas_config as bc  # noqa: E402

BRIDGE = ROOT / "bridge" / "bas_bridge.py"
PANEL = ROOT / "panel" / "panel.py"


def python_exe() -> Path:
    exe = Path(sys.executable)
    return exe.with_name("python.exe") if exe.name.lower() == "pythonw.exe" else exe


def pythonw_exe() -> Path:
    w = python_exe().with_name("pythonw.exe")
    return w if w.exists() else python_exe()


def desktop_dir() -> Path:
    """Робочий стіл із налаштувань Windows (може бути перенесений, напр. в OneDrive)."""
    try:
        import win32com.client
        return Path(win32com.client.Dispatch("WScript.Shell").SpecialFolders("Desktop"))
    except Exception:  # noqa: BLE001
        return Path(os.environ.get("USERPROFILE", "")) / "Desktop"


def shortcut(target: Path, args: str, lnk: Path, workdir: Path, desc: str) -> None:
    import win32com.client
    sh = win32com.client.Dispatch("WScript.Shell")
    s = sh.CreateShortcut(str(lnk))
    s.TargetPath, s.Arguments, s.WorkingDirectory, s.Description = str(target), args, str(workdir), desc
    s.Save()


def init(a) -> dict:
    data = Path(a.data_dir).expanduser().resolve()
    data.mkdir(parents=True, exist_ok=True)
    cfg_path = data / "config.json"
    existing = bc.follow_moved(bc.config_path())
    upgraded = False
    if cfg_path.exists():
        cfg, _ = bc.load(cfg_path)
        upgraded = True
    elif existing.exists() and existing.resolve() != cfg_path.resolve() and not a.fresh:
        # уже є налаштування в іншому місці — переносимо в новий каталог даних (без втрат)
        cfg, _ = bc.load(existing)
        cfg["data_dir"] = str(data)
        upgraded = True
    else:
        cfg = bc.new_config(data)
    cfg.setdefault("data_dir", str(data))
    if a.project and a.project not in cfg["agents"]["projects"]:
        cfg["agents"]["projects"].append(a.project)
    bc.write_json(cfg_path, cfg, data / "backups")
    if not Path(cfg.get("registry") or data / "bases.json").exists():
        bc.write_json(Path(cfg.get("registry") or data / "bases.json"), {"databases": []})
    if existing.exists() and existing.resolve() != cfg_path.resolve() and upgraded and not a.fresh:
        bc.write_json(existing, {"moved_to": str(cfg_path), "note": "Налаштування BAS Асистента перенесено"}, data / "backups")
    bc.write_json(bc.LOCATION_FILE, {"config": str(cfg_path)})
    os.environ["BAS_ASSISTANT_CONFIG"] = str(cfg_path)

    spec = bc.server_spec(str(python_exe()), BRIDGE, cfg_path)
    connected, skipped = [], []
    want = None if a.connect == "auto" else set() if a.connect == "none" else set(a.connect.split(","))
    for t in bc.agent_targets(cfg):
        base_id = t["id"].split(":")[0]
        already = False
        try:
            already = bc.agent_entry(t) is not None
        except Exception:  # noqa: BLE001
            pass
        # auto — усі встановлені агенти (і перепідключення вже підключених при оновленні); інакше — лише перелічені
        if (t["installed"] or already) if want is None else base_id in want:
            try:
                bc.agent_connect(t, spec, data / "backups")
                connected.append(t["app"] + (f" ({t['project']})" if t.get("project") else ""))
            except Exception as e:  # noqa: BLE001
                skipped.append(f"{t['app']}: {e}")

    shortcuts = []
    if not a.no_shortcut:
        for folder in (desktop_dir(),
                       Path(os.environ.get("APPDATA", "")) / "Microsoft" / "Windows" / "Start Menu" / "Programs"):
            if folder.exists():
                lnk = folder / "BAS Асистент — Пульт.lnk"
                try:
                    shortcut(pythonw_exe(), f'"{PANEL}" "--config={cfg_path}"', lnk, ROOT, "BAS Асистент — налаштування, журнал, запити")
                    shortcuts.append(str(lnk))
                except Exception as e:  # noqa: BLE001
                    skipped.append(f"ярлик {folder}: {e}")

    if not a.no_panel:
        env = {**os.environ, "BAS_ASSISTANT_CONFIG": str(cfg_path)}
        subprocess.Popen([str(pythonw_exe()), str(PANEL), "--page=" + ("bases" if cfg["bases"] else "agents")],
                         env=env, close_fds=True, creationflags=0x00000008 | 0x00000200)
    bc.append_journal({"tool": "install", "data_dir": str(data), "upgraded": upgraded, "agents": connected})
    return {"ok": True, "install_dir": str(ROOT), "data_dir": str(data), "config": str(cfg_path), "upgraded": upgraded,
            "agents_connected": connected, "skipped": skipped, "shortcuts": shortcuts,
            "platform_1c": bc.default_v8path(bc.load_registry(cfg, cfg_path)) or "не знайдено",
            "next": "Перезапустіть програму агента (Claude / Cursor / OpenCode), потім напишіть: «Додай базу <шлях до копії>»."}


def main() -> None:
    p = argparse.ArgumentParser(description="BAS Асистент — налаштування після встановлення")
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init")
    i.add_argument("--data-dir", default=str(bc.APP_DIR))
    i.add_argument("--connect", default="auto", help="auto | none | список id через кому")
    i.add_argument("--project", default="", help="папка проєкту Claude Code (.mcp.json)")
    i.add_argument("--fresh", action="store_true", help="не переносити наявні налаштування")
    i.add_argument("--no-shortcut", action="store_true")
    i.add_argument("--no-panel", action="store_true")
    a = p.parse_args()
    try:
        res = init(a)
    except Exception as e:  # noqa: BLE001
        res = {"ok": False, "error": str(e)}
    sys.stdout.buffer.write(("BAS_SETUP_RESULT " + json.dumps(res, ensure_ascii=False) + "\n").encode("utf-8"))
    sys.exit(0 if res.get("ok") else 1)


if __name__ == "__main__":
    main()
