"""Gemini tool-calling agent for the funding-rate dashboard.

This first phase deliberately reads the existing in-memory rate snapshot. It
does not fetch exchange data or retain chat state between HTTP requests.
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from typing import Any

from google import genai
from google.genai import types


DEFAULT_MODEL = "gemini-3.5-flash-lite"
MAX_TOOL_ROUNDS = 3


@lru_cache(maxsize=1)
def _client() -> genai.Client:
    """Create one reusable SDK client per worker process."""
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        raise RuntimeError("GEMINI_API_KEY 尚未設定")
    return genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=12_000,
            # Keep Gemini 503/429 retries out of Gunicorn's sync request path.
            # Surface the API error so the user can choose to submit again.
            retry_options=types.HttpRetryOptions(attempts=1),
        ),
    )


def _exchange_names(rates: list[dict[str, Any]]) -> list[str]:
    names = {
        key[:-5]
        for row in rates
        for key in row
        if key.endswith("_rate")
    }
    return sorted(names)


def get_funding_rates(rates: list[dict[str, Any]], symbol: str) -> dict[str, Any]:
    """Read the current in-memory funding rates for one symbol."""
    wanted = symbol.strip().upper()
    row = next(
        (item for item in rates if str(item.get("symbol", "")).upper() == wanted),
        None,
    )
    if row is None:
        return {"symbol": wanted, "found": False, "exchanges": []}

    exchanges = []
    for exchange in _exchange_names(rates):
        value = row.get(f"{exchange}_rate")
        if value is not None:
            exchanges.append({
                "exchange": exchange,
                "funding_rate": value,
                "settlement_time": row.get(f"{exchange}_time"),
            })
    return {"symbol": wanted, "found": True, "exchanges": exchanges}


def compare_exchanges(rates: list[dict[str, Any]], symbol: str) -> dict[str, Any]:
    """Compare available rates, preserving the dashboard's rate units."""
    result = get_funding_rates(rates, symbol)
    values = [item["funding_rate"] for item in result["exchanges"]]
    if values:
        result["highest_rate"] = max(values)
        result["lowest_rate"] = min(values)
        result["spread"] = max(values) - min(values)
    else:
        result.update({"highest_rate": None, "lowest_rate": None, "spread": None})
    return result


_TOOLS = [
    {
        "type": "function",
        "name": "get_funding_rates",
        "description": "讀取 Flask 記憶體中指定幣種的最新資金費率與結算時間。",
        "parameters": {
            "type": "object",
            "properties": {"symbol": {"type": "string", "description": "幣種代號，例如 BTC"}},
            "required": ["symbol"],
        },
    },
    {
        "type": "function",
        "name": "compare_exchanges",
        "description": "比較指定幣種各交易所資金費率，並回傳最高、最低及價差。",
        "parameters": {
            "type": "object",
            "properties": {"symbol": {"type": "string", "description": "幣種代號，例如 BTC"}},
            "required": ["symbol"],
        },
    },
    {
        "type": "function",
        "name": "search_arbitrage_knowledge",
        "description": "當需要套利策略、資金費率機制或交易風險等背景知識時，從 Markdown 知識庫檢索相關段落。",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string", "description": "要檢索的知識問題"}},
            "required": ["query"],
        },
    },
]


def run_agent(
    question: str,
    rates: list[dict[str, Any]],
    history: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Run a bounded, manually dispatched Gemini function-calling loop."""
    client = _client()

    def search_knowledge(**args):
        # Import Chroma lazily: ordinary chat and the original dashboard do not
        # initialize the vector database unless Gemini chooses this tool.
        from rag_store import search_arbitrage_knowledge
        return search_arbitrage_knowledge(client=client, **args)

    functions = {
        "get_funding_rates": lambda **args: get_funding_rates(rates, **args),
        "compare_exchanges": lambda **args: compare_exchanges(rates, **args),
        "search_arbitrage_knowledge": search_knowledge,
    }
    model = os.environ.get("GEMINI_MODEL", DEFAULT_MODEL)
    history_text = "\n".join(
        f"{'使用者' if item.get('role') == 'user' else '助理'}：{item.get('text', '')[:1000]}"
        for item in (history or [])[-8:]
        if item.get("role") in {"user", "assistant"} and item.get("text")
    )
    context = f"\n\n先前對話（僅供理解上下文）：\n{history_text}" if history_text else ""
    next_input: Any = (
        "你是資金費率網站的分析助理。涉及目前資金費率時必須呼叫工具取得資料；"
        "詢問套利策略、資金費率機制或交易風險時，應呼叫知識庫搜尋工具取得依據。"
        "只能引用工具回傳的即時數值，不可自行補造；引用知識庫時標示來源文件與章節；"
        "以繁體中文回答，並指出缺少的資料。\n\n"
        f"{context}\n\n使用者問題：{question}"
    )
    previous_id = None
    called_tools: list[dict[str, Any]] = []

    for round_index in range(MAX_TOOL_ROUNDS + 1):
        interaction = client.interactions.create(
            model=model,
            input=next_input,
            tools=_TOOLS,
            previous_interaction_id=previous_id,
        )
        function_calls = [step for step in interaction.steps if step.type == "function_call"]
        if not function_calls:
            return {"answer": interaction.output_text or "模型沒有產生文字回答。", "tool_calls": called_tools}
        if round_index == MAX_TOOL_ROUNDS:
            raise RuntimeError(f"Gemini 工具呼叫超過上限（{MAX_TOOL_ROUNDS} 回合）")

        results = []
        for step in function_calls:
            function = functions.get(step.name)
            if function is None:
                value = {"error": f"未知工具：{step.name}"}
            else:
                try:
                    value = function(**dict(step.arguments or {}))
                except Exception as exc:
                    # A failed optional tool should be visible to Gemini as a
                    # tool result rather than fail the dashboard/chat request.
                    value = {"error": str(exc)}
            called_tools.append({"name": step.name, "arguments": dict(step.arguments or {})})
            results.append({
                "type": "function_result",
                "name": step.name,
                "call_id": step.id,
                "result": [{"type": "text", "text": json.dumps(value, ensure_ascii=False)}],
            })

        previous_id = interaction.id
        next_input = results
