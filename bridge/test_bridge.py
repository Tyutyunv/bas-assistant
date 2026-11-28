"""Наскрізна перевірка «Моста» через справжній MCP-клієнт (stdio), як його викликає Claude.
Лише читання. Запуск: python -E test_bridge.py [base ...]"""
import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

sys.stdout.reconfigure(encoding="utf-8")
HERE = Path(__file__).parent


def show(title, res):
    data = json.loads(res.content[0].text) if res.content else res.structuredContent
    s = json.dumps(data, ensure_ascii=False)
    print(f"── {title}: {s[:700]}{'…' if len(s) > 700 else ''}")
    return data


async def main(bases):
    params = StdioServerParameters(command=sys.executable, args=["-E", str(HERE / "bas_bridge.py")],
                                   env=dict(os.environ))  # BAS_ASSISTANT_CONFIG — з середовища або location.json
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = await s.list_tools()
            print("tools:", [t.name for t in tools.tools])
            show("list_bases", await s.call_tool("list_bases", {}))
            show("guard (non-copy)", await s.call_tool("base_info", {"base": "production"}))
            for b in bases:
                show(f"{b} base_info", await s.call_tool("base_info", {"base": b}))
                show(f"{b} list_metadata", await s.call_tool("list_metadata", {"base": b, "kind": "Документы", "mask": "Реализац"}))
                d = show(f"{b} describe", await s.call_tool("describe_object", {"base": b, "full_name": "Документ.РеализацияТоваровУслуг"}))
                print("   forms:", d.get("forms"))
                show(f"{b} query", await s.call_tool("run_query", {"base": b, "limit": 3, "params": {"Д": "2026-01-01"},
                     "text": "ВЫБРАТЬ Р.Ссылка, Р.Дата, Р.Контрагент, Р.СуммаДокумента ИЗ Документ.РеализацияТоваровУслуг КАК Р "
                             "ГДЕ Р.Дата >= &Д УПОРЯДОЧИТЬ ПО Р.Дата"}))
                show(f"{b} batch (ПОМЕСТИТЬ)", await s.call_tool("run_query", {"base": b, "text": "ВЫБРАТЬ 1 КАК А ПОМЕСТИТЬ ВТ; ВЫБРАТЬ ВТ.А + 1 КАК Б ИЗ ВТ КАК ВТ"}))


asyncio.run(main(sys.argv[1:] or ["demo-upp"]))
