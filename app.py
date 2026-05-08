"""Streamlit chatbot for the Polymarket Esports AI Agent.

Run with:
  uv run streamlit run app.py
"""
from __future__ import annotations

import json

import streamlit as st
from dotenv import load_dotenv

load_dotenv(override=True)

from agent.graph import build_agent  # noqa: E402

# ────────────────────────────────────────────────────────────────────
# Page setup
# ────────────────────────────────────────────────────────────────────
st.set_page_config(
    page_title="Polymarket Esports Agent",
    page_icon="🎮",
    layout="wide",
)

st.title("🎮 Polymarket Esports — AI Agent")
st.caption("Pregunta en lenguaje natural sobre mercados activos de CS2 y League of Legends.")

# ────────────────────────────────────────────────────────────────────
# State init
# ────────────────────────────────────────────────────────────────────
if "agent" not in st.session_state:
    with st.spinner("Inicializando agente..."):
        st.session_state.agent = build_agent()
if "messages" not in st.session_state:
    st.session_state.messages = []  # list of {role, content, tool_calls?}

# ────────────────────────────────────────────────────────────────────
# Sidebar — sample questions
# ────────────────────────────────────────────────────────────────────
SAMPLES = [
    "¿Qué mercados han tenido mayor volumen esta semana?",
    "¿Qué mercado cambió más de probabilidad en las últimas 24 horas?",
    "¿Qué mercados son los más activos actualmente?",
    "¿Qué partidos de CS2 están live ahora mismo?",
    "¿Cuál es el torneo de LoL con más volumen?",
    "¿Qué partidos de LCK hay esta semana?",
    "Compara las odds de T1 vs Gen.G con su histórico H2H",
    "¿Es buena apuesta Hanwha Life Esports? Mira standings y mercados",
]

with st.sidebar:
    st.header("💡 Ejemplos")
    for q in SAMPLES:
        if st.button(q, use_container_width=True, key=f"sample_{hash(q)}"):
            st.session_state._pending = q
            st.rerun()

    st.divider()
    if st.button("🗑️ Limpiar conversación", use_container_width=True):
        st.session_state.messages = []
        st.rerun()

    st.divider()
    st.caption("**Modelo:** Claude Sonnet 4.6")
    st.caption("**Tools:** query_warehouse, polymarket_live, lolesports_info")

# ────────────────────────────────────────────────────────────────────
# Render history
# ────────────────────────────────────────────────────────────────────
for msg in st.session_state.messages:
    with st.chat_message(msg["role"]):
        if msg.get("tool_calls"):
            with st.expander(f"🔧 Tool calls ({len(msg['tool_calls'])})", expanded=False):
                for i, tc in enumerate(msg["tool_calls"], 1):
                    st.markdown(f"**[{i}] `{tc['tool']}`**")
                    if tc["tool"] == "query_warehouse" and "sql" in tc["args"]:
                        st.code(tc["args"]["sql"], language="sql")
                    else:
                        st.json(tc["args"])
                    if tc.get("result"):
                        try:
                            parsed = json.loads(tc["result"]) if isinstance(tc["result"], str) else tc["result"]
                            if isinstance(parsed, dict) and "rows" in parsed:
                                st.caption(f"→ {parsed.get('row_count', 0)} rows")
                            elif isinstance(parsed, dict) and "error" in parsed:
                                st.error(parsed["error"])
                        except Exception:
                            pass
        st.markdown(msg["content"])

# ────────────────────────────────────────────────────────────────────
# Input handling
# ────────────────────────────────────────────────────────────────────
prompt = st.chat_input("Pregunta sobre los mercados...")
if "_pending" in st.session_state:
    prompt = st.session_state.pop("_pending")

if prompt:
    # Append + render user message
    st.session_state.messages.append({"role": "user", "content": prompt})
    with st.chat_message("user"):
        st.markdown(prompt)

    # Build conversation history (only role/content for the LLM)
    history = [{"role": m["role"], "content": m["content"]} for m in st.session_state.messages]

    with st.chat_message("assistant"):
        with st.spinner("Consultando el data warehouse..."):
            result = st.session_state.agent.invoke({"messages": history})
            msgs = result["messages"]

            # Extract tool calls
            tool_calls = []
            for i, m in enumerate(msgs):
                for tc in (getattr(m, "tool_calls", None) or []):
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

            answer = msgs[-1].content

            # Show tool calls in collapsible section
            if tool_calls:
                with st.expander(f"🔧 Tool calls ({len(tool_calls)})", expanded=False):
                    for i, tc in enumerate(tool_calls, 1):
                        st.markdown(f"**[{i}] `{tc['tool']}`**")
                        if tc["tool"] == "query_warehouse" and "sql" in tc["args"]:
                            st.code(tc["args"]["sql"], language="sql")
                        else:
                            st.json(tc["args"])
                        if tc.get("result"):
                            try:
                                parsed = json.loads(tc["result"]) if isinstance(tc["result"], str) else tc["result"]
                                if isinstance(parsed, dict) and "rows" in parsed:
                                    st.caption(f"→ {parsed.get('row_count', 0)} rows")
                                elif isinstance(parsed, dict) and "error" in parsed:
                                    st.error(parsed["error"])
                            except Exception:
                                pass

            st.markdown(answer)

    # Persist in history
    st.session_state.messages.append({
        "role": "assistant",
        "content": answer,
        "tool_calls": tool_calls,
    })
