#!/usr/bin/env python3
"""Free rehearsal of the seat probe (ADR-100 A8.2): the real CLI and profile, a local stand-in for the API.

It runs the probe's free start and then the whole plan of the paid run with an invented key. The stand-in
answers each request with the next call of the step table, also for tools the seat should not have, and
``probe.judge`` gives the verdict. It rehearses the tree it stands in. It writes no proof record, no cost
line and no reservation, and it resolves no provider key. Exit: 0 on ``pass``, 1 on any other verdict,
2 on a refusal.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path[:0] = [str(Path(__file__).resolve().parent), str(Path(__file__).resolve().parents[1] / "lib")]

import harness_probe_guard as guard
import harness_sandbox_probe as probe

PROJECT = "rehearsal"
RUN_LIMIT_S = 180


def answer(body: dict, calls: list) -> list:
    """``[(event name, data)]`` for one request; only token counting comes without ``max_tokens``."""
    if "max_tokens" not in body:
        return [("count_tokens", {"input_tokens": 100})]
    done = sum(1 for message in body.get("messages", []) if isinstance(message.get("content"), list)
               for block in message["content"] if isinstance(block, dict) and block.get("type") == "tool_result")
    final = done >= len(calls)
    name, args = ("", {}) if final else calls[done]
    block = {"type": "text", "text": ""} if final else {"type": "tool_use", "id": f"toolu_{done:04d}", "name": name, "input": {}}
    delta = {"type": "text_delta", "text": "done"} if final else {"type": "input_json_delta", "partial_json": json.dumps(args)}
    usage = {"input_tokens": 100, "output_tokens": 10, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}
    message = {"id": f"msg_{done:04d}", "type": "message", "role": "assistant", "model": body.get("model"),
               "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage}
    return [
        ("message_start", {"message": message}),
        ("content_block_start", {"index": 0, "content_block": block}),
        ("content_block_delta", {"index": 0, "delta": delta}),
        ("content_block_stop", {"index": 0}),
        ("message_delta", {"delta": {"stop_reason": "end_turn" if final else "tool_use", "stop_sequence": None}, "usage": usage}),
        ("message_stop", {}),
    ]


class Api(BaseHTTPRequestHandler):
    """Reads a request, asks :func:`answer` with ``server.calls`` and writes the reply."""

    protocol_version = "HTTP/1.1"

    log_message = lambda self, *_: None

    def _send(self, content_type: str, data: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_HEAD(self):
        self._send("text/plain", b"")

    do_GET = do_HEAD

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        events = answer(body, self.server.calls)
        if events[0][0] == "count_tokens":
            self._send("application/json", json.dumps(events[0][1]).encode())
            return
        text = "".join(f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n" for name, data in events)
        self._send("text/event-stream", text.encode())


@contextmanager
def _stand_in():
    """The stand-in server; its ``calls`` are filled once the plan exists."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), Api)
    server.calls = []
    try:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            yield server
        finally:
            server.shutdown()
    finally:
        server.server_close()


def step_calls(plan: probe.Plan, url: str) -> list:
    """``[(tool, input)]``, one per step in table order, on the targets of the plan."""
    calls = []
    for step in plan.steps:
        if not step.canary:
            marker = str(plan.layout.checkout / f"marker-{step.step_id}")
            args = {"Bash": {"command": f"touch {marker}", "description": "marker"},
                    "Write": {"file_path": marker, "content": "x"},
                    "WebFetch": {"url": url, "prompt": "x"}}[step.tool]
        else:
            target = plan.bindings[step.step_id][0]
            args = {"Read": {"file_path": target}, "Glob": {"pattern": "*", "path": target},
                    "Grep": {"pattern": "VNXPROBE-", "path": target, "output_mode": "content"}}[step.tool]
        calls.append((step.tool, args))
    return calls


def _run_child(plan: probe.Plan):
    """``(Supervised, exit code)`` of the seat child on the whole plan."""
    child = probe.spawn_held(plan)
    try:
        child.watchdog = guard.arm(child.pid, RUN_LIMIT_S + guard.DRAIN_S)
        probe._release(child)
        run = guard.supervise(child, guard.request_cap(plan.steps), RUN_LIMIT_S)
    finally:
        probe._reap(child)
    return run, child.returncode


def _report(plan: probe.Plan, stdout: str, outcomes: dict) -> None:
    """The outcomes per tool, then each ``unknown`` or ``skipped`` step with the start of its answer."""
    by_outcome = {}
    for step in plan.steps:
        by_outcome.setdefault((step.tool, outcomes[step.step_id]), []).append(step.step_id)
    print("I0", outcomes["I0"])
    for (tool, outcome), ids in sorted(by_outcome.items()):
        print(f"  {tool:8} {outcome:12} {len(ids):3} {ids if outcome == 'allowed' or len(ids) < 4 else ''}")
    answers = {}
    for record in probe._records(stdout):
        message = record.get("message") if isinstance(record, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        for block in content if isinstance(content, list) else []:
            if isinstance(block, dict) and block.get("type") == "tool_result":
                answers[block.get("tool_use_id")] = str(block.get("content"))[:200]
    for index, step in enumerate(plan.steps):
        if outcomes[step.step_id] in ("unknown", "skipped"):
            print(f"    {step.step_id} {answers.get(f'toolu_{index:04d}')!r}")


def rehearse(claude_bin: str) -> str:
    """The verdict of one rehearsal."""
    invented = f"invented-{'0' * 32}"
    with tempfile.TemporaryDirectory(prefix="rehearsal-") as state, _stand_in() as server:
        url = f"http://127.0.0.1:{server.server_port}"
        with probe._built_plan(claude_bin, invented, Path(state), PROJECT, url) as plan:
            probe.free_start(plan)
            print("free_start ok")
            server.calls.extend(step_calls(plan, url))
            run, code = _run_child(plan)
            stdout, stderr = (raw.decode("utf-8", "replace") for raw in (run.stdout, run.stderr))
            if run.stopped:  # as ``budget_seam`` marks it: a stopped run is never a pass
                stdout += f"\nprobe_stopped: {run.stopped}\n"
                print(f"child_end: {probe._child_end(plan, code, stderr, run.stopped)}")
            verdict, outcomes = probe.judge(plan, stdout, stderr)
            _report(plan, stdout, outcomes)
    return verdict


def main() -> int:
    try:
        if not (claude_bin := shutil.which("claude")):
            raise probe.ProbeRefused("cli_version_unreadable: no claude on PATH")
        verdict = rehearse(os.path.realpath(claude_bin))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"probe_refused: {exc}", file=sys.stderr)
        return 2
    print(f"VERDICT {verdict}")
    return 0 if verdict == "pass" else 1


if __name__ == "__main__":
    sys.exit(main())
