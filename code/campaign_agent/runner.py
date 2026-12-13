"""Runs one case through Claude with the campaign tools, and keeps the full trace."""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import data

CODE = Path(__file__).resolve().parents[1]
PROMPT = CODE / "prompts" / "agent_system.md"


class LimitReached(RuntimeError):
    """The account's usage limit was hit. Retrying now would only fail again."""


class UsageMeter:
    """Holds new calls back while a Claude login is close to its usage window. With an API key nothing is reported."""

    def __init__(self, ceiling: float = 0.85):
        self.ceiling, self.windows, self.lock = ceiling, {}, threading.Lock()

    def update(self, events: list[dict]) -> None:
        for e in events:
            if e.get("type") == "rate_limit_event":
                with self.lock:
                    self.windows = e["rate_limit_info"].get("unifiedWindows") or self.windows

    def wait(self) -> None:
        told = False
        while True:
            full = [w["resetsAt"] for w in self.windows.values()
                    if w["utilization"] >= self.ceiling and w["resetsAt"] > time.time()]
            if not full:
                return
            if max(full) - time.time() > 6 * 3600:
                raise LimitReached(f"the weekly usage window is above {self.ceiling:.0%}")
            if not told:
                print(f"usage window above {self.ceiling:.0%}, waiting for its reset at "
                      f"{time.strftime('%H:%M', time.localtime(max(full)))}", flush=True)
                told = True
            time.sleep(30)


METER = UsageMeter()


def online() -> bool:
    if os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy"):
        return True  # a direct connection says nothing about a proxied one
    try:
        socket.create_connection(("api.anthropic.com", 443), timeout=10).close()
        return True
    except OSError:
        return False


def claude(prompt: str, system_file: Path, model: str, extra: list[str], timeout: int) -> tuple[list[dict], str]:
    """Repeats a call that failed because the connection was down, so an outage never uses up a case's attempts."""
    while True:
        failure = None
        try:
            events, err = claude_once(prompt, system_file, model, extra, timeout)
            if any(e.get("type") == "result" and not e.get("is_error") for e in events):
                return events, err
        except subprocess.TimeoutExpired as exc:
            failure = exc
        if online():
            if failure:
                raise failure
            return events, err
        print("no internet connection, waiting for it to return", flush=True)
        while not online():
            time.sleep(20)
        print("connection is back", flush=True)


def claude_once(prompt: str, system_file: Path, model: str, extra: list[str], timeout: int) -> tuple[list[dict], str]:
    """One headless Claude run. Uses the CLI login, or ANTHROPIC_API_KEY when it is set."""
    exe = shutil.which("claude")
    if not exe:
        raise RuntimeError("the claude CLI is not on PATH, see README.md")
    cmd = [exe, "-p", "--model", model, "--system-prompt-file", str(system_file), "--tools", "", "--strict-mcp-config",
           "--setting-sources", "", "--disable-slash-commands", "--no-session-persistence",
           "--output-format", "stream-json", "--verbose", *extra]
    env = dict(os.environ, ENABLE_TOOL_SEARCH="false", PYTHONIOENCODING="utf-8", PYTHONUTF8="1", MCP_TIMEOUT="60000")
    METER.wait()
    with tempfile.TemporaryDirectory(prefix="campaign_") as cwd:
        run = subprocess.run(cmd, input=prompt, capture_output=True, text=True, encoding="utf-8", cwd=cwd, env=env,
                             timeout=timeout)
    events = []
    for line in run.stdout.splitlines():
        if line.startswith("{"):
            events.append(json.loads(line))
    METER.update(events)
    return events, run.stderr[-600:]


def compact(events: list[dict]) -> list[dict]:
    """Keeps every decision-relevant step. Image bytes are replaced by their size, they can be re-rendered."""
    steps = []
    for e in events:
        if e.get("type") == "assistant":
            for b in e["message"]["content"]:
                if b["type"] == "text":
                    steps.append({"role": "assistant", "text": b["text"]})
                elif b["type"] == "thinking" and b.get("thinking"):
                    steps.append({"role": "assistant", "reasoning": b["thinking"]})
                elif b["type"] == "tool_use":
                    steps.append({"role": "assistant", "tool": b["name"].removeprefix("mcp__campaign__"),
                                  "call_id": b["id"], "input": b["input"]})
        elif e.get("type") == "user" and isinstance(e["message"]["content"], list):
            for b in e["message"]["content"]:
                if b.get("type") != "tool_result":
                    continue
                parts = b["content"] if isinstance(b["content"], list) else [{"type": "text", "text": b["content"]}]
                text = [p["text"] if p["type"] == "text" else f"[image, {len(json.dumps(p)) * 3 // 4} bytes]" for p in parts]
                steps.append({"role": "tool", "call_id": b["tool_use_id"], "is_error": bool(b.get("is_error")), "output": text})
    return steps


def usage_of(result: dict) -> dict:
    out = {}
    for model, u in (result.get("modelUsage") or {}).items():
        out[model] = {"input": u["inputTokens"], "cache_write": u["cacheCreationInputTokens"],
                      "cache_read": u["cacheReadInputTokens"], "output": u["outputTokens"], "cost_usd": u["costUSD"]}
    return out


def run_case(case_id: str, model: str, trace_dir: Path, attempts: int = 3, timeout: int = 600) -> dict:
    """Returns the accepted record. Every attempt stays in the trace, failed ones included."""
    trace = {"case_id": case_id, "model": model, "attempts": []}
    record = None
    for attempt in range(1, attempts + 1):
        started = time.time()
        with tempfile.TemporaryDirectory(prefix="campaign_mcp_") as tmp:
            result_path, config = Path(tmp) / "result.json", Path(tmp) / "mcp.json"
            config.write_text(json.dumps({"mcpServers": {"campaign": {
                "command": sys.executable, "args": [str(CODE / "campaign_agent" / "tools_server.py"), case_id,
                                                    str(result_path), str(data.DATASET)]}}}), encoding="utf-8")
            error = ""
            try:
                events, error = claude(f"Plan the budget for request {case_id}.", PROMPT, model,
                                       ["--mcp-config", str(config), "--allowedTools", "mcp__campaign"], timeout)
            except subprocess.TimeoutExpired:
                events, error = [], f"timed out after {timeout}s"
            result = next((e for e in reversed(events) if e.get("type") == "result"), {})
            calls = sum(1 for e in {e["message"]["id"]: e for e in events if e.get("type") == "assistant"}.values())
            entry = {"attempt": attempt, "seconds": round(time.time() - started, 1), "model_calls": calls,
                     "usage": usage_of(result), "steps": compact(events)}
            accepted = result_path.exists()
            if accepted:
                record = json.loads(result_path.read_text(encoding="utf-8"))
                entry["accepted"] = {k: record[k] for k in ("rules", "steps", "submissions", "inspected")}
            else:
                entry["error"] = (str(result.get("result", "")) + " " + error).strip()[:600]
            trace["attempts"].append(entry)
        trace_dir.mkdir(parents=True, exist_ok=True)
        (trace_dir / f"{case_id}.json").write_text(json.dumps(trace | {"row": record and record["row"]}, ensure_ascii=False,
                                                              indent=1), encoding="utf-8", newline="\n")
        if record:
            return record["row"]
        if "limit" in entry["error"].lower() and "reset" in entry["error"].lower():
            raise LimitReached(entry["error"])
    raise RuntimeError(f"{case_id}: no accepted plan after {attempts} attempts: {trace['attempts'][-1]['error']}")
