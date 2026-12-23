"""BAS Асистент — тест-ранер YaXUnit (mcp-onec-test-runner) під базу з реєстру асистента.

Бібліотека (для Мосту й Пульта) і водночас обгортка запуску тест-ранера:

    python -E bas_testrunner.py [--base <id>] -- <java.exe> <аргументи java ...>

Обгортка під час старту:
  * визначає базу: --base або «активна база тест-ранера» з налаштувань асистента;
  * оновлює <config_dir>/yaxunit-runner-<id>.yml (без пароля; попередня версія — у backups);
  * передає процесу Java SPRING_CONFIG_IMPORT і пароль через змінну середовища BAS_TESTRUNNER_PASSWORD
    (у YAML — лише посилання ${BAS_TESTRUNNER_PASSWORD:}).
Тож пароль не лежить ні в YAML, ні в .mcp.json, а перемикання бази — це налаштування + перезапуск сесії агента.
"""
from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import bas_config as bc  # noqa: E402

SERVER = "yaxunit-runner"
PWD_ENV = "BAS_TESTRUNNER_PASSWORD"
WRAPPER = Path(__file__).resolve()
NEED = "load"  # тест-ранер уміє збирати проєкт (завантажувати конфігурацію в базу), тому потрібен рівень load


def settings(cfg: dict, path: Path) -> dict:
    tr = cfg.get("testrunner") or {}
    return {"config_dir": tr.get("config_dir") or str(bc.data_dir(cfg, path) / "yaxunit"), "active": tr.get("active", "")}


def config_file(cfg: dict, path: Path, bid: str) -> Path:
    return Path(settings(cfg, path)["config_dir"]) / f"yaxunit-runner-{bid}.yml"


def check(cfg: dict, reg: dict, bid: str) -> dict:
    """Опис бази, якщо її можна віддати тест-ранеру; інакше BridgeError-подібна помилка (ValueError)."""
    if bid not in cfg["bases"]:
        raise ValueError(f"бази «{bid}» немає в асистенті")
    v = bc.base_view(cfg, reg, bid, with_secrets=True)
    if not v.get("copy"):
        raise ValueError(f"база «{bid}» не підтверджена як копія")
    if not v["in_registry"]:
        raise ValueError(f"бази «{bid}» немає в реєстрі підключень")
    lvl = v["config_access"] if v["config_access"] in bc.CONFIG_ACCESS else "none"
    if bc.CONFIG_ACCESS.index(lvl) < bc.CONFIG_ACCESS.index(NEED):
        raise ValueError(f"для бази «{bid}» рівень роботи з конфігурацією «{lvl}»; тест-ранер уміє завантажувати "
                         f"конфігурацію в базу (build_project), тому потрібен «{NEED}». Підвищити може людина: "
                         f"settings_base(\"{bid}\", fields={{\"config_access\": \"{NEED}\"}}) → підтвердження в Пульті.")
    if not v["project_dir"]:
        raise ValueError(f"для бази «{bid}» не задано робочу папку проєкту (там src\\cf): "
                         f"settings_base(\"{bid}\", fields={{\"project_dir\": \"...\"}})")
    if v["type"] == "server" and not v["server_allowed"]:
        raise ValueError(f"сервер бази «{bid}» не в списку дозволених")
    return v


def _q(s: str) -> str:
    return json.dumps(str(s), ensure_ascii=False)  # рядок у подвійних лапках — валідний YAML


def yaml_text(v: dict, reg: dict) -> str:
    v8 = v.get("v8path") or bc.default_v8path(reg)
    ver = Path(v8).parent.name if v8 else ""
    if v["type"] == "server":
        conn = f'Srvr="{v["server"]}";Ref="{v["ref"]}";'
    else:
        conn = f"File='{v['path']}';"
    lines = [
        f"# Конфіг mcp-onec-test-runner для бази «{v['name']}» ({v['id']}).",
        "# Створено BAS Асистентом. Змінюйте налаштування бази в Пульті або з чату: цей файл буде перезаписано.",
        f"# Пароль сюди не пишеться: тест-ранер отримує його від Мосту через змінну середовища {PWD_ENV}.",
        "",
        "app:",
        f"  id: {_q(v['id'])}",
        "  format: DESIGNER",
        f"  base-path: {_q(v['project_dir'])}",
        "  source-set:",
        '    - path: "src/cf"',
        "      name: main",
        '      type: "CONFIGURATION"',
        '      purpose: [ "MAIN" ]',
        "  connection:",
        f"    connection-string: {_q(conn)}",
        f"    user: {_q(v.get('user') or '')}",
        f'    password: "${{{PWD_ENV}:}}"',
    ]
    if ver:
        lines.append(f"  platform-version: {_q(ver)}")
    lines += ["  tools:", "    builder: DESIGNER", ""]
    return "\n".join(lines)


def write_config(cfg: dict, path: Path, reg: dict, bid: str) -> dict:
    """Записати yaxunit-runner-<id>.yml (лише цієї бази); попередню версію — у backups. Повертає {file, changed}."""
    v = check(cfg, reg, bid)
    f = config_file(cfg, path, bid)
    text = yaml_text(v, reg)
    old = f.read_text(encoding="utf-8-sig") if f.exists() else None
    if old == text:
        return {"file": str(f), "changed": False}
    f.parent.mkdir(parents=True, exist_ok=True)
    if old is not None:
        bdir = bc.data_dir(cfg, path) / "backups"
        bdir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(f, bdir / f"{f.name}.{dt.datetime.now():%Y%m%d-%H%M%S}.bak")
        bc._trim_backups(bdir, f.name)
    tmp = f.with_name(f.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, f)
    return {"file": str(f), "changed": True}


def mcp_files(cfg: dict, reg: dict) -> dict[Path, str]:
    """.mcp.json проєктів Claude Code, де може бути тест-ранер: файл → база (порожньо — «активна»)."""
    res: dict[Path, str] = {}
    for p in (cfg.get("agents") or {}).get("projects", []):
        res[Path(p) / ".mcp.json"] = ""
    for bid in cfg["bases"]:
        pd = bc.base_view(cfg, reg, bid).get("project_dir")
        if pd:
            res.setdefault(Path(pd) / ".mcp.json", bid)
    return res


def is_wrapped(entry: dict) -> bool:
    return any(Path(str(a)).name == WRAPPER.name for a in entry.get("args", []))


def wire(cfg: dict, path: Path, reg: dict, python: str) -> list[dict]:
    """Перевести наявні записи yaxunit-runner у .mcp.json на запуск через обгортку. Інші сервери не чіпаємо."""
    out = []
    restore(cfg, path)
    for f, bid in mcp_files(cfg, reg).items():
        data = bc.read_json(f, None) if f.exists() else None
        entry = ((data or {}).get("mcpServers") or {}).get(SERVER)
        if not entry:
            continue
        if is_wrapped(entry):
            out.append({"file": str(f), "state": "already"})
            continue
        env = {k: v for k, v in (entry.get("env") or {}).items() if k != "SPRING_CONFIG_IMPORT"}
        env["BAS_ASSISTANT_CONFIG"] = str(path)
        env["PYTHONIOENCODING"] = "utf-8"
        new = {k: v for k, v in entry.items() if k not in ("command", "args", "env")}
        new.update(command=python,
                   args=["-E", str(WRAPPER), *(["--base", bid] if bid else []), "--", entry["command"], *entry.get("args", [])],
                   env=env)
        data["mcpServers"][SERVER] = new
        bc.write_json(f, data, bc.data_dir(cfg, path) / "backups")
        out.append({"file": str(f), "state": "wired", "base": bid or "(активна)"})
    return out


def unwire(cfg: dict, path: Path, reg: dict) -> list[dict]:
    """Прибрати yaxunit-runner з .mcp.json відомих проєктів: він не стартуватиме з кожною сесією. Сам запис лежить у
    налаштуваннях асистента (stash) і повертається через restore()."""
    out, stash = [], cfg.setdefault("testrunner", {}).setdefault("stash", {})
    for f in mcp_files(cfg, reg):
        data = bc.read_json(f, None) if f.exists() else None
        entry = ((data or {}).get("mcpServers") or {}).get(SERVER)
        if entry:
            stash[str(f)] = entry
            del data["mcpServers"][SERVER]
            bc.write_json(f, data, bc.data_dir(cfg, path) / "backups")
            out.append({"file": str(f), "state": "removed"})
    return out


def restore(cfg: dict, path: Path) -> None:
    """Повернути записи, прибрані unwire()."""
    stash = (cfg.get("testrunner") or {}).pop("stash", None) or {}
    for name, entry in stash.items():
        f = Path(name)
        data = bc.read_json(f, None) if f.exists() else None
        if data is not None and SERVER not in data.setdefault("mcpServers", {}):
            data["mcpServers"][SERVER] = entry
            bc.write_json(f, data, bc.data_dir(cfg, path) / "backups")


def status(cfg: dict, path: Path, reg: dict) -> dict:
    s = settings(cfg, path)
    files = []
    for f, bid in mcp_files(cfg, reg).items():
        entry = ((bc.read_json(f, None) or {}).get("mcpServers") or {}).get(SERVER) if f.exists() else None
        if entry:
            wrapped = is_wrapped(entry)
            files.append({"file": str(f), "via_assistant": wrapped, "base": (bid or s["active"]) if wrapped else None,
                          "spring_config_import": None if wrapped else (entry.get("env") or {}).get("SPRING_CONFIG_IMPORT")})
    return {"active": s["active"], "config_dir": s["config_dir"],
            "active_config": str(config_file(cfg, path, s["active"])) if s["active"] else "",
            "configs": {b: str(config_file(cfg, path, b)) for b in cfg["bases"] if config_file(cfg, path, b).exists()},
            "mcp_json": files}


# ───────────────────────────── обгортка запуску ─────────────────────────────

def platform_env(cfg: dict, path: Path, v8bin: str) -> dict:
    """Тест-ранер шукає платформу лише в «<ProgramFiles>\\1cv8\\<версія>\\bin» (і LOCALAPPDATA\\Programs\\1cv8_x64).
    BAF та інші збірки стоять деінде (C:\\Program Files\\BAF) — тоді в каталозі даних асистента робимо посилання
    (junction) «1cv8» на корінь платформи й лише для процесу тест-ранера ставимо ProgramFiles(x86) на цей каталог."""
    if not v8bin:
        return {}
    root = Path(v8bin).parent.parent  # ...\BAF\8.3.23.2301\bin → ...\BAF
    if root.name.lower() == "1cv8" or not root.exists():
        return {}
    shim = bc.data_dir(cfg, path) / "platform-shim"
    link = shim / "1cv8"
    try:
        if link.exists() and Path(os.path.realpath(link)) != Path(os.path.realpath(root)):
            os.rmdir(link)  # прибирає лише посилання, не вміст
        if not link.exists():
            shim.mkdir(parents=True, exist_ok=True)
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(root)], capture_output=True, check=True,
                           stdin=subprocess.DEVNULL, timeout=60)  # stdin — канал MCP: не віддавати дочірнім
    except Exception as e:  # noqa: BLE001
        print(f"BAS Асистент: не вдалося створити посилання на платформу {root}: {e}", file=sys.stderr)
        return {}
    return {"PROGRAMFILES(X86)": str(shim)}


def main(argv: list[str]) -> int:
    if "--" not in argv:
        print("використання: bas_testrunner.py [--base <id>] -- <java.exe> <аргументи>", file=sys.stderr)
        return 2
    i = argv.index("--")
    opts, cmd = argv[:i], argv[i + 1:]
    base = opts[opts.index("--base") + 1] if "--base" in opts else ""
    env = dict(os.environ)
    try:
        cfg, path = bc.load(bc.config_path())
        reg = bc.load_registry(cfg, path)
        base = base or settings(cfg, path)["active"]
        if not base:
            raise ValueError("не вибрано базу для тест-ранера: settings_project_files(base, testrunner=true) у BAS Асистенті")
        write_config(cfg, path, reg, base)
        pwd = next((d.get("password", "") for d in reg["databases"] if d["id"] == base), "")
        env["SPRING_CONFIG_IMPORT"] = str(config_file(cfg, path, base))
        env[PWD_ENV] = pwd or ""
        v = bc.base_view(cfg, reg, base)
        env.update(platform_env(cfg, path, v.get("v8path") or bc.default_v8path(reg)))
        bc.append_journal({"tool": "testrunner_start", "base": base})
    except Exception as e:  # noqa: BLE001
        print(f"BAS Асистент: тест-ранер не налаштовано: {e}", file=sys.stderr)
        env.pop("SPRING_CONFIG_IMPORT", None)
    return subprocess.call(cmd, env=env)  # stdin/stdout успадковуються — MCP-протокол іде напряму до Java


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
