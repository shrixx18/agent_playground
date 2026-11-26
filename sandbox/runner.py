"""Sandbox entrypoint: runs one deep-agent job and emits JSON-line events on stdout."""
import argparse
import json
import os
import sys
import traceback
from pathlib import Path

from deepagents import create_deep_agent
from deepagents.backends import FilesystemBackend
from langchain.chat_models import init_chat_model
from langgraph.checkpoint.memory import InMemorySaver

import prompts
from tools import extract_pdf_markdown

WORKSPACE = Path("/workspace")
MAX_LEN = 500
MAX_NUDGES = 2
NUDGE = ("You have not written /output.md yet. Do it now: call write_file with path /output.md "
         "and the COMPLETE final document as content.")


def emit(type_: str, **data) -> None:
    print(json.dumps({"type": type_, **data}, default=str), flush=True)


def short(value, n: int = MAX_LEN) -> str:
    s = value if isinstance(value, str) else json.dumps(value, default=str)
    return s if len(s) <= n else s[:n] + f"... [+{len(s) - n} chars]"


def text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(p.get("text", "") if isinstance(p, dict) else str(p) for p in content)
    return str(content)


def report_update(update: dict, who: str) -> None:
    for node, state in update.items():
        if not isinstance(state, dict):
            continue
        todos = state.get("todos")
        if isinstance(todos, list):
            emit("todo", agent=who, todos=[{"content": t.get("content"), "status": t.get("status")} for t in todos])
        messages = state.get("messages")
        if hasattr(messages, "value"):  # LangGraph Overwrite wrapper
            messages = messages.value
        if not isinstance(messages, list):
            continue
        for m in messages:
            kind = getattr(m, "type", None)
            if kind == "ai":
                for tc in getattr(m, "tool_calls", None) or []:
                    emit("tool_call", agent=who, name=tc["name"], args=short(tc["args"]))
                txt = text_of(m.content).strip()
                if txt:
                    emit("message", agent=who, text=short(txt))
            elif kind == "tool":
                emit("tool_result", agent=who, name=getattr(m, "name", ""), text=short(text_of(m.content)))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["convert", "modify"], required=True)
    args = parser.parse_args()

    model = os.environ.get("GEMINI_MODEL")
    if not model or not os.environ.get("GOOGLE_API_KEY"):
        emit("error", message="GEMINI_MODEL and GOOGLE_API_KEY must be set")
        return 2

    if args.mode == "convert":
        system_prompt, tools = prompts.CONVERT, [extract_pdf_markdown]
        task = "Convert /input.pdf to Markdown and write /output.md."
    else:
        system_prompt, tools = prompts.MODIFY, []
        task = "Apply the instruction in /instruction.txt to /input.md and write /output.md."

    agent = create_deep_agent(
        # Retries with backoff ride out transient 429/503 "high demand" errors.
        model=init_chat_model(f"google_genai:{model}", max_retries=6, timeout=120),
        tools=tools,
        system_prompt=system_prompt,
        backend=FilesystemBackend(root_dir=str(WORKSPACE), virtual_mode=True),
        checkpointer=InMemorySaver(),  # keeps conversation state so a nudge can resume it
    )
    emit("agent", message=f"deep agent started (mode={args.mode}, model={model})")

    out = WORKSPACE / "output.md"
    config = {"recursion_limit": 150, "configurable": {"thread_id": "job"}}
    message = task
    for attempt in range(1 + MAX_NUDGES):
        try:
            # subgraphs=True also surfaces the work of sub-agents spawned via the `task` tool.
            for namespace, update in agent.stream(
                {"messages": [{"role": "user", "content": message}]},
                stream_mode="updates",
                config=config,
                subgraphs=True,
            ):
                report_update(update, "main" if not namespace else "subagent")
        except Exception as e:
            emit("error", message=f"{type(e).__name__}: {e}", trace=short(traceback.format_exc(), 2000))
            return 1
        if out.is_file() and out.read_text(encoding="utf-8").strip():
            emit("done", chars=out.stat().st_size, nudges=attempt)
            return 0
        # Some models end their turn early; resume the same thread and ask them to finish.
        emit("nudge", attempt=attempt + 1, message="agent stopped without writing /output.md; asking it to finish")
        message = NUDGE

    emit("error", message=f"agent did not write /output.md after {MAX_NUDGES} nudges")
    return 1


if __name__ == "__main__":
    sys.exit(main())
