"""LangGraph ReAct agent for the Polymarket Esports DWH.

Uses langgraph.prebuilt.create_react_agent with:
  - Claude Sonnet 4.6 (claude-sonnet-4-6)
  - System prompt embedding the full schema (see prompts.py)
  - Tools: query_warehouse (mandatory) + polymarket_live (bonus)
"""
from __future__ import annotations

import os
from typing import Any

from langchain_anthropic import ChatAnthropic
from langgraph.prebuilt import create_react_agent

from agent.prompts import SYSTEM_PROMPT
from agent.tools import ALL_TOOLS


def build_agent(model_id: str | None = None) -> Any:
    """Construct the compiled LangGraph agent ready for `.invoke({...})`."""
    model_id = model_id or os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-4-6")
    llm = ChatAnthropic(
        model=model_id,
        temperature=0,
        max_tokens=4096,
    )
    return create_react_agent(
        model=llm,
        tools=ALL_TOOLS,
        prompt=SYSTEM_PROMPT,
    )


# Module-level graph exported for `langgraph dev` (langgraph.json points here)
graph = build_agent()


def ask(question: str, history: list[dict] | None = None) -> dict:
    """Run a single user question through the agent.

    Returns:
        {
          "answer":       final LLM text,
          "tool_calls":   list of {tool, args, result} executed in order,
          "messages":     full message list for follow-up turns,
        }
    """
    agent = build_agent()
    history = history or []
    messages = history + [{"role": "user", "content": question}]
    result = agent.invoke({"messages": messages})
    msgs = result["messages"]

    # Extract tool calls and their results
    tool_calls = []
    for i, m in enumerate(msgs):
        tcs = getattr(m, "tool_calls", None) or []
        for tc in tcs:
            # Find the matching ToolMessage that follows
            tool_result = None
            for after in msgs[i + 1:]:
                if getattr(after, "tool_call_id", None) == tc.get("id"):
                    tool_result = after.content
                    break
            tool_calls.append({
                "tool": tc.get("name"),
                "args": tc.get("args", {}),
                "result": tool_result,
            })

    return {
        "answer": msgs[-1].content,
        "tool_calls": tool_calls,
        "messages": msgs,
    }


if __name__ == "__main__":
    from dotenv import load_dotenv
    load_dotenv(override=True)
    import sys

    # Force UTF-8 stdout on Windows so emoji/Spanish chars don't crash print()
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    q = " ".join(sys.argv[1:]) or "¿Qué mercados son los más activos ahora mismo?"
    print(f"Q: {q}\n")
    out = ask(q)
    print("=== TOOL CALLS ===")
    for i, tc in enumerate(out["tool_calls"], 1):
        print(f"\n[{i}] {tc['tool']}({tc['args']})")
        result_str = str(tc["result"])
        print(f"  -> {result_str[:300]}{'...' if len(result_str) > 300 else ''}")
    print("\n=== ANSWER ===")
    print(out["answer"])
