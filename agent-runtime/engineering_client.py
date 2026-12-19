"""В рабочей CRM процессу MCP виден только запрошенный файл текущей беседы."""
import asyncio
import json
import sys
import tempfile
from pathlib import Path

SERVER = Path(__file__).with_name("engineering") / "server.py"
FORMATS = {".dwg":"autocad_dwg", ".dxf":"autocad_dxf", ".ifc":"sapfir_ifc_slabs", ".csv":"lira_result_table", ".xlsx":"lira_result_table"}
TOOL = {"type":"function", "function":{"name":"inspect_engineering_file",
    "description":"Через MCP прочитать геометрию DWG/DXF, плиты IFC или таблицу результатов CSV/XLSX ВИЗОР по ID вложения этой беседы. Для таблицы сначала запроси count=1 без фильтров и extrema_column: вернутся точные columns. Скопируй названия из columns для повторного вызова.",
    "parameters":{"type":"object","properties":{
        "attachment_id":{"type":"integer"}, "offset":{"type":"integer"}, "count":{"type":"integer"},
        "layer":{"type":"string"}, "guid":{"type":"string"}, "extrema_column":{"type":"string"}, "filters":{"type":"object","additionalProperties":{"type":"string"}}},
        "required":["attachment_id"]}}}


async def invoke(root, name, args):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    params = StdioServerParameters(command=sys.executable, args=[str(SERVER)],
                                  env={"ENGINEERING_ROOT":str(root)})
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        result = await session.call_tool(name, args)
    if result.isError:
        raise ValueError(result.content[0].text[:400])
    return result.structuredContent or json.loads(result.content[0].text)


def inspect(args, attachments, download):
    try:
        a = attachments[int(args["attachment_id"])]
        suffix = Path(a["filename"]).suffix.lower()
        name = FORMATS[suffix]
        with tempfile.TemporaryDirectory(prefix="crm-engineering-") as root:
            path = Path(root) / ("attachment" + suffix)
            path.write_bytes(download(a["id"])[0])
            fields = ["offset","count"] + ({".dxf":["layer"], ".ifc":["guid"], ".csv":["filters","extrema_column"], ".xlsx":["filters","extrema_column"]}.get(suffix, []))
            result = asyncio.run(asyncio.wait_for(invoke(root, name, {
                "file":path.name, **{k:args[k] for k in fields if k in args}}), timeout=45))
            return {"ok":True,"filename":a["filename"],"result":result}
    except Exception as exc:
        return {"ok":False,"error":f"Инженерное вложение недоступно: {exc}"}


SOLVE_TOOL = {"type": "function", "function": {
    "name": "run_lira_model",
    "description": "По просьбе пользователя выполнить полный расчёт копии вложения .lir в ВИЗОР и получить экстремумы перемещений по загружениям.",
    "parameters": {"type": "object", "properties": {"attachment_id": {"type": "integer"}},
                   "required": ["attachment_id"]}}}


def solve(args, models, download):
    try:
        model = models[int(args["attachment_id"])]
        if Path(model["filename"]).suffix.lower() != ".lir":
            raise ValueError("Ожидается модель .lir")
        with tempfile.TemporaryDirectory(prefix="crm-lira-") as root:
            (Path(root) / "attachment.lir").write_bytes(download(model["id"])[0])
            result = asyncio.run(asyncio.wait_for(invoke(root, "lira_calculate", {"file": "attachment.lir"}), 315))
        return {"ok": True, "filename": model["filename"], "result": result}
    except Exception as exc:
        return {"ok": False, "error": f"Расчёт ВИЗОР не подтверждён: {exc}"}
