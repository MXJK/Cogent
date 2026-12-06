"""Controllable local Chat Completions fixture for SDK, workbench, admission, and scheduling experiments."""

import argparse
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from select import select
import socket
from threading import Lock, Semaphore
import time
from uuid import uuid4


def _token_count(text):
    if not text:
        return 1
    ascii_chars = sum(1 for ch in text if ord(ch) < 128)
    non_ascii = len(text) - ascii_chars
    return max(1, (ascii_chars + 3) // 4 + non_ascii)


def _hold_seconds(prompt):
    if not isinstance(prompt, str) or not prompt.startswith("MaaS fixture hold "):
        return 0.0
    try:
        value = float(prompt.removeprefix("MaaS fixture hold ").strip().split()[0])
    except (ValueError, IndexError):
        return 0.0
    return max(0.1, min(30.0, value))


def _bench_spec(prompt):
    if not isinstance(prompt, str) or not prompt.startswith("MaaS bench "):
        return None
    try:
        parsed = json.loads(prompt.removeprefix("MaaS bench ").strip())
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


class _FixtureState:
    def __init__(self, name="fixture-1"):
        self.name = name
        self.lock = Lock()
        self.observations = deque(maxlen=2048)
        self.reset_all()

    def reset_control(self):
        with self.lock:
            self.control = {
                "base_ttft_ms": 0.0,
                "inter_token_ms": 0.0,
                "latency_multiplier": 1.0,
                "worker_slots": 0,
                "fail_mode": "none",  # none | status | drop_before_first | truncate_tool
                "fail_status": 503,
            }
            self.semaphore = None

    def reset_stats(self):
        with self.lock:
            self.stats = {
                "instance_name": self.name,
                "requests_total": 0,
                "completed": 0,
                "failed": 0,
                "cancelled": 0,
                "in_flight_now": 0,
                "peak_in_flight": 0,
                "active_now": 0,
                "peak_active": 0,
                "client_closed": 0,
                "tool_fragments": 0,
            }

    def reset_all(self):
        self.reset_control()
        self.reset_stats()

    def update_control(self, patch):
        with self.lock:
            ctrl = dict(self.control)
            for key in ("base_ttft_ms", "inter_token_ms", "latency_multiplier"):
                if key in patch:
                    ctrl[key] = max(0.0, float(patch[key]))
            if "worker_slots" in patch:
                ctrl["worker_slots"] = max(0, int(patch["worker_slots"]))
            if "fail_mode" in patch:
                mode = str(patch["fail_mode"])
                if mode not in {"none", "status", "drop_before_first", "truncate_tool"}:
                    raise ValueError(f"unsupported fail_mode: {mode}")
                ctrl["fail_mode"] = mode
            if "fail_status" in patch:
                ctrl["fail_status"] = int(patch["fail_status"])
            old_slots = self.control["worker_slots"]
            self.control = ctrl
            if ctrl["worker_slots"] != old_slots:
                self.semaphore = Semaphore(ctrl["worker_slots"]) if ctrl["worker_slots"] > 0 else None
            return dict(self.control)

    def snapshot_control(self):
        with self.lock:
            return dict(self.control), self.semaphore

    def snapshot_stats(self):
        with self.lock:
            return dict(self.stats)

    def enter_request(self):
        with self.lock:
            self.stats["requests_total"] += 1
            self.stats["in_flight_now"] += 1
            if self.stats["in_flight_now"] > self.stats["peak_in_flight"]:
                self.stats["peak_in_flight"] = self.stats["in_flight_now"]

    def leave_request(self, outcome):
        with self.lock:
            self.stats["in_flight_now"] = max(0, self.stats["in_flight_now"] - 1)
            if outcome in {"completed", "failed", "cancelled"}:
                self.stats[outcome] += 1

    def enter_active(self):
        with self.lock:
            self.stats["active_now"] += 1
            if self.stats["active_now"] > self.stats["peak_active"]:
                self.stats["peak_active"] = self.stats["active_now"]

    def leave_active(self):
        with self.lock:
            self.stats["active_now"] = max(0, self.stats["active_now"] - 1)

    def observe(self, headers, event, **details):
        with self.lock:
            if event == "client_closed":
                self.stats["client_closed"] += 1
            elif event == "tool_fragment":
                self.stats["tool_fragments"] += 1
            self.observations.append({
                "instance_name": self.name,
                "run_id": headers.get("X-Cogent-Run-ID"),
                "request_id": headers.get("X-Request-ID"),
                "event": event,
                **details,
            })


class _ReuseThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True
    request_queue_size = 256


class Fixture(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    state = _FixtureState("fixture-1")

    def log_message(self, format, *args):
        # Suppress per-request stderr spam during high-concurrency experiments.
        return

    def _send_json(self, status, payload):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _client_disconnected(self, wait_seconds):
        if wait_seconds <= 0:
            readable, _, _ = select([self.connection], [], [], 0)
            if readable:
                try:
                    data = self.connection.recv(1, socket.MSG_PEEK)
                    return data == b""
                except OSError:
                    return True
            return False
        deadline = time.monotonic() + wait_seconds
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            readable, _, _ = select([self.connection], [], [], min(0.05, remaining))
            if readable:
                try:
                    data = self.connection.recv(1, socket.MSG_PEEK)
                    if data == b"":
                        return True
                except OSError:
                    return True
                # Unexpected bytes while waiting; keep waiting until deadline.
                time.sleep(min(0.01, max(0.0, deadline - time.monotonic())))

    def _acquire_slot(self, sem):
        if sem is None:
            return True
        while True:
            if sem.acquire(timeout=0.05):
                return True
            if self._client_disconnected(0.0):
                return False

    def do_GET(self):
        if self.path == "/healthz":
            self._send_json(200, {"status": "ok", "instance_name": self.state.name})
            return
        if self.path == "/control":
            ctrl, _ = self.state.snapshot_control()
            self._send_json(200, {"instance_name": self.state.name, **ctrl})
            return
        if self.path == "/stats":
            self._send_json(200, self.state.snapshot_stats())
            return
        if self.path.startswith("/observations/"):
            run_id = self.path.removeprefix("/observations/")
            with self.state.lock:
                rows = [row for row in self.state.observations if row["run_id"] == run_id]
            self._send_json(200, rows)
            return
        self.send_error(404)

    def do_PUT(self):
        if self.path != "/control":
            self.send_error(404)
            return
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            updated = self.state.update_control(json.loads(raw))
        except (ValueError, json.JSONDecodeError) as exc:
            self._send_json(400, {"error": str(exc)})
            return
        self._send_json(200, {"instance_name": self.state.name, **updated})

    def do_POST(self):
        if self.path == "/control/reset":
            self.state.reset_all()
            ctrl, _ = self.state.snapshot_control()
            self._send_json(200, {"instance_name": self.state.name, **ctrl})
            return
        if self.path == "/stats/reset":
            self.state.reset_stats()
            self._send_json(200, self.state.snapshot_stats())
            return
        if self.path != "/v1/chat/completions":
            self.send_error(404)
            return

        self.state.enter_request()
        outcome = "failed"
        acquired_sem = None
        active_entered = False
        try:
            length = int(self.headers.get("Content-Length", "0"))
            request = json.loads(self.rfile.read(length))
            ctrl, sem = self.state.snapshot_control()
            messages = request["messages"]
            tools = request.get("tools", [])
            tool = next((t for t in tools if t["function"]["name"] == "Glob"), next(iter(tools), None))
            prompt = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
            workbench = bool(self.headers.get("X-Cogent-Run-ID"))
            include_usage = bool((request.get("stream_options") or {}).get("include_usage"))
            self.state.observe(self.headers, "request", last_role=messages[-1]["role"], include_usage=include_usage)

            if ctrl["fail_mode"] == "status":
                self._send_json(ctrl["fail_status"], {"error": {"code": "injected_upstream_failure", "instance": self.state.name}})
                return

            if ctrl["fail_mode"] == "drop_before_first":
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.flush()
                self.close_connection = True
                return

            if workbench and messages[-1]["role"] == "tool":
                replay = messages[-2].get("tool_calls", [])
                if (len(replay) != 1 or replay[0]["id"] != messages[-1].get("tool_call_id")
                        or not messages[-1].get("content")):
                    self._send_json(400, {"error": "unpaired tool result"})
                    return
                self.state.observe(self.headers, "tool_result", call_id=replay[0]["id"])

            if not self._acquire_slot(sem):
                self.state.observe(self.headers, "client_closed")
                outcome = "cancelled"
                return
            acquired_sem = sem
            self.state.enter_active()
            active_entered = True

            ident = {"id": f"chatcmpl-{uuid4().hex}", "model": request["model"], "created": int(time.time())}
            bench = _bench_spec(prompt)
            if bench is not None and request.get("stream"):
                outcome = self._serve_bench_stream(ident, request, messages, bench, ctrl, include_usage)
                return

            text = f"Fixture: {messages[-1]['content']}"
            use_tool = (
                tool is not None
                and messages[-1]["role"] != "tool"
                and not str(prompt).startswith(("MaaS plain", "MaaS fixture hold "))
            )
            reason = "tool_calls" if use_tool else "stop"
            message = {"role": "assistant", "content": None if use_tool else text}
            arguments = ""
            if use_tool:
                name = tool["function"]["name"]
                arguments = '{"pattern":"*.md","max_results":3}' if name == "Glob" else '{"value":"fixture"}'
                function = {"name": name, "arguments": arguments}
                call = {"id": "call_" + uuid4().hex if workbench else "call_fixture", "type": "function", "function": function}
                message["tool_calls"] = [call]

            prompt_tokens = _token_count(json.dumps(messages, ensure_ascii=False))
            completion_tokens = _token_count(arguments if use_tool else text)
            usage = {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            }
            omit_usage = prompt == "MaaS fixture no-usage"

            if not request.get("stream"):
                hold = _hold_seconds(prompt)
                extra = (ctrl["base_ttft_ms"] / 1000.0) if ctrl["base_ttft_ms"] > 0 else 0.0
                if hold + extra > 0 and self._client_disconnected(hold + extra):
                    self.state.observe(self.headers, "client_closed")
                    outcome = "cancelled"
                    return
                payload = {
                    **ident, "object": "chat.completion",
                    "choices": [{"index": 0, "message": message, "finish_reason": reason}],
                }
                if not omit_usage:
                    payload["usage"] = usage
                self._send_json(200, payload)
                outcome = "completed"
                return

            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

            def chunk(delta, finish=None):
                event = {**ident, "object": "chat.completion.chunk",
                         "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
                self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
                self.wfile.flush()

            try:
                chunk({"role": "assistant"})
                hold = _hold_seconds(prompt)
                if hold > 0:
                    self.state.observe(self.headers, "hold_started", seconds=hold)
                    if self._client_disconnected(hold):
                        self.state.observe(self.headers, "client_closed")
                        outcome = "cancelled"
                        return
                if ctrl["base_ttft_ms"] > 0:
                    if self._client_disconnected(ctrl["base_ttft_ms"] / 1000.0):
                        self.state.observe(self.headers, "client_closed")
                        outcome = "cancelled"
                        return
                if use_tool:
                    split = arguments.index(":") + 1
                    chunk({"tool_calls": [{**call, "index": 0, "function": {**function, "arguments": arguments[:split]}}]})
                    self.state.observe(self.headers, "tool_fragment")
                    if (
                        ctrl["fail_mode"] == "truncate_tool"
                        or (workbench and prompt == "MaaS fixture truncate")
                        or prompt == "MaaS fixture truncate-sdk"
                    ):
                        outcome = "failed"
                        return
                    if (workbench and prompt == "MaaS fixture cancel") or prompt == "MaaS fixture cancel-sdk":
                        # Wait silently after the first parameter fragment. Only socket EOF
                        # proves cancellation travelled all the way to this instance.
                        if self._client_disconnected(30.0):
                            self.state.observe(self.headers, "client_closed")
                            outcome = "cancelled"
                        return
                    chunk({"tool_calls": [{"index": 0, "function": {"arguments": arguments[split:]}}]})
                else:
                    chunk({"content": "Fixture: "})
                    if prompt == "MaaS fixture truncate-sdk":
                        outcome = "failed"
                        return
                    if prompt == "MaaS fixture cancel-sdk":
                        if self._client_disconnected(30.0):
                            self.state.observe(self.headers, "client_closed")
                            outcome = "cancelled"
                        return
                    chunk({"content": str(messages[-1]["content"])})
                chunk({}, reason)
                if include_usage and not omit_usage:
                    usage_event = {**ident, "object": "chat.completion.chunk", "choices": [], "usage": usage}
                    self.wfile.write(f"data: {json.dumps(usage_event)}\n\n".encode())
                    self.wfile.flush()
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()
                outcome = "completed"
            except (BrokenPipeError, ConnectionResetError, OSError):
                self.state.observe(self.headers, "client_closed")
                outcome = "cancelled"
        finally:
            if active_entered:
                self.state.leave_active()
            if acquired_sem is not None:
                acquired_sem.release()
            self.state.leave_request(outcome)

    def _serve_bench_stream(self, ident, request, messages, bench, ctrl, include_usage):
        ttft_ms = float(bench.get("ttft_ms", 15.0)) * ctrl["latency_multiplier"] + ctrl["base_ttft_ms"]
        chunks = max(1, min(64, int(bench.get("chunks", 3))))
        chunk_ms = float(bench.get("chunk_ms", 8.0)) * ctrl["latency_multiplier"] + ctrl["inter_token_ms"]

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True

        def send_chunk(delta, finish=None):
            event = {**ident, "object": "chat.completion.chunk",
                     "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            self.wfile.write(f"data: {json.dumps(event)}\n\n".encode())
            self.wfile.flush()

        try:
            send_chunk({"role": "assistant"})
            if ttft_ms > 0 and self._client_disconnected(ttft_ms / 1000.0):
                self.state.observe(self.headers, "client_closed")
                return "cancelled"

            parts = []
            for idx in range(chunks):
                if idx > 0 and chunk_ms > 0 and self._client_disconnected(chunk_ms / 1000.0):
                    self.state.observe(self.headers, "client_closed")
                    return "cancelled"
                piece = f"t{idx} "
                parts.append(piece)
                send_chunk({"content": piece})

            send_chunk({}, "stop")
            if include_usage:
                prompt_tokens = _token_count(json.dumps(messages, ensure_ascii=False))
                completion_tokens = _token_count("".join(parts))
                usage_event = {
                    **ident,
                    "object": "chat.completion.chunk",
                    "choices": [],
                    "usage": {
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                        "total_tokens": prompt_tokens + completion_tokens,
                    },
                }
                self.wfile.write(f"data: {json.dumps(usage_event)}\n\n".encode())
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
            return "completed"
        except (BrokenPipeError, ConnectionResetError, OSError):
            self.state.observe(self.headers, "client_closed")
            return "cancelled"


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8081)
    parser.add_argument("--name", default="fixture-1")
    args = parser.parse_args()
    Fixture.state = _FixtureState(args.name)
    _ReuseThreadingHTTPServer((args.host, args.port), Fixture).serve_forever()
