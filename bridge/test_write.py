"""Перевірка запису даних «Мостом» на ОДНОРАЗОВІЙ тимчасовій базі (не на копіях користувача).
Використовує окремий конфіг і реєстр у scratchpad. Запуск: python -E test_write.py <каталог-тесту>"""
import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

sys.stdout.reconfigure(encoding="utf-8")
HERE = Path(__file__).parent
T = Path(sys.argv[1])
(T / "registry.json").write_text(json.dumps({"databases": [{
    "id": "tmp", "name": "Тимчасова УПП", "type": "file", "path": str(T / "ib"), "user": "",
    "v8path": r"C:\Program Files\BAF\8.3.23.2301\bin"}]}, ensure_ascii=False), encoding="utf-8")
(T / "config.json").write_text(json.dumps({"registry": str(T / "registry.json"),
    "bases": {"tmp": {"copy": True, "access": "data"}, "ro": {"copy": True}}}, ensure_ascii=False), encoding="utf-8")


def show(title, res):
    data = json.loads(res.content[0].text)
    print(f"── {title}: {json.dumps(data, ensure_ascii=False)[:600]}")
    return data


CREATE = """
Валюта = Справочники.Валюты.СоздатьЭлемент();
Валюта.Код = "999";
Валюта.Наименование = "TST";
Валюта.НаименованиеПолное = "Тестова валюта BAS Асистента";
Валюта.Записать();
Сообщить("Створено: " + Валюта.Наименование);
Результат = Справочники.Валюты.НайтиПоКоду("999").Наименование;
"""
COUNT = 'ВЫБРАТЬ КОЛИЧЕСТВО(*) КАК К ИЗ Справочник.Валюты КАК Т ГДЕ Т.Код = "999"'


async def main():
    params = StdioServerParameters(command=sys.executable, args=["-E", str(HERE / "bas_bridge.py")],
                                   env={**os.environ, "BAS_ASSISTANT_CONFIG": str(T / "config.json"),
                                        "BAS_ASSISTANT_HOME": str(T / "BAS-Assistant")})
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            print("tools:", [t.name for t in (await s.list_tools()).tools])
            show("count before", await s.call_tool("run_query", {"base": "tmp", "text": COUNT}))
            show("guard: forbidden", await s.call_tool("preview_code", {"base": "tmp", "code": 'УдалитьФайлы("C:\\\\x")'}))
            show("guard: obfuscation", await s.call_tool("preview_code", {"base": "tmp", "code": 'Выполнить("Сообщить(1)")'}))
            show("guard: no data access", await s.call_tool("apply_code", {"base": "tmp", "change_id": "deadbeef0000"}))
            p = show("preview", await s.call_tool("preview_code", {"base": "tmp", "code": CREATE}))
            show("count after preview (must be 0)", await s.call_tool("run_query", {"base": "tmp", "text": COUNT}))
            show("preview with error", await s.call_tool("preview_code", {"base": "tmp", "code": 'А = 1 / 0;'}))
            show("apply", await s.call_tool("apply_code", {"base": "tmp", "change_id": p["change_id"]}))
            show("count after apply (must be 1)", await s.call_tool("run_query", {"base": "tmp", "text": COUNT}))
            show("apply again (must fail)", await s.call_tool("apply_code", {"base": "tmp", "change_id": p["change_id"]}))
            show("disconnect", await s.call_tool("disconnect", {"base": "tmp"}))
    print("audit lines:", sum(1 for _ in open(T / "BAS-Assistant" / "audit.jsonl", encoding="utf-8")))


asyncio.run(main())
