"""Exercise the installed Codex against an isolated local Responses fixture."""

import asyncio
from contextlib import AsyncExitStack
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from websockets.asyncio.client import unix_connect
from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from model_guard.relay import Relay
from model_guard.check import probe
from model_guard.state import State


class ResponsesFixture:
    """A Responses endpoint that discloses `model` through a header and labels the body.

    `model` is the effective-model header (None omits it). `label` is the
    `model` field written into the response body; None writes the model each
    request names, so a fixture only claims another model on purpose.
    """

    def __init__(self, model, reasoning=None, output_text="OK", label=None):
        self.model, self.requests = model, []
        self.reasoning = reasoning or [0]
        self.output_text = output_text
        self.label = label
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.requests.append(request)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                if outer.model:
                    self.send_header("openai-model", outer.model)
                self.end_headers()
                for event in outer.events(request):
                    self.wfile.write(("data: " + json.dumps(event) + "\n\n").encode())
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)

    def events(self, request):
        label = self.label or request.get("model")
        index = len(self.requests) - 1
        tokens = self.reasoning[min(index, len(self.reasoning) - 1)]
        response_id = f"resp_test_{index}"
        item = {"id": "msg_test", "type": "message", "role": "assistant", "content": [{"type": "output_text", "text": self.output_text}]}
        return [
            {"type": "response.created", "response": {"id": response_id, "model": label}},
            {"type": "response.output_item.done", "output_index": 0, "item": item},
            {"type": "response.completed", "response": {"id": response_id, "model": label, "status": "completed", "output": [item], "usage": {"input_tokens": 20, "output_tokens": tokens + 1, "output_tokens_details": {"reasoning_tokens": tokens}, "total_tokens": tokens + 21}}},
        ]

    async def websocket(self, ws):
        try:
            async for raw in ws:
                request = json.loads(raw)
                self.requests.append(request)
                if self.model:
                    await ws.send(json.dumps({"type": "response.metadata", "headers": {"X-OpenAI-Model": [self.model]}}))
                for event in self.events(request):
                    await ws.send(json.dumps(event))
        except ConnectionClosed:
            pass  # Codex can close its upstream socket without a close handshake.

    def __enter__(self):
        self.worker.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join()


# Codex syncs its curated plugin marketplace at startup: git, then two HTTP fallbacks,
# each with a 30 s timeout. These settings make every remote attempt fail at once while
# the loopback fixture stays reachable, so a slow link cannot stall a test.
OFFLINE = {"GIT_ALLOW_PROTOCOL": "file", "HTTPS_PROXY": "http://127.0.0.1:9", "NO_PROXY": "127.0.0.1,localhost"}


def codex_binary():
    return os.environ.get("MODEL_GUARD_CODEX_BIN") or shutil.which("codex")


def native_build():
    """Whether the binary under test discloses routing through `model/routing/updated`."""
    return "+model-guard." in subprocess.check_output([codex_binary(), "--version"], text=True)


@unittest.skipUnless(os.environ.get("MODEL_GUARD_INTEGRATION") == "1", "set MODEL_GUARD_INTEGRATION=1 to exercise the installed Codex")
class OfficialCodexTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, observed, websocket=False, probe_mode=False, reasoning=None, hidden_title=False, label="gpt-6-astra"):
        binary = codex_binary()
        with tempfile.TemporaryDirectory(prefix="mg-test-") as temp, ResponsesFixture(observed, reasoning, label=label) as api:
            base = Path(temp)
            codex_home = base / "codex"
            codex_home.mkdir()
            port = api.server.server_port
            stack = AsyncExitStack()
            if websocket:
                server = await stack.enter_async_context(serve(api.websocket, "127.0.0.1", 0))
                port = server.sockets[0].getsockname()[1]
            options = [
                "model='gpt-6-astra'", "model_provider='fixture'",
                "model_providers.fixture.name='Fixture'",
                f"model_providers.fixture.base_url='http://127.0.0.1:{port}/v1'",
                "model_providers.fixture.wire_api='responses'",
                "model_providers.fixture.requires_openai_auth=false",
                "model_providers.fixture.supports_websockets=" + str(websocket).lower(),
                "model_reasoning_effort='high'", "check_for_update_on_startup=false",
            ]
            cmd = [binary]
            for option in options:
                cmd += ["-c", option]
            cmd += ["app-server", "--stdio"]
            state = State()
            relay = Relay(cmd, state, temp)
            clean_env = {k: v for k, v in os.environ.items() if not k.startswith(("OPENAI_", "CODEX_"))}
            clean_env["CODEX_HOME"] = str(codex_home)
            clean_env.update(OFFLINE)
            expected_code = 3 if observed is None else 2 if observed == "gpt-4o" else 0
            if observed is None and label == "gpt-4o":
                expected_code = 5
            with patch.dict(os.environ, clean_env, clear=True):
                if probe_mode:
                    try:
                        result = await probe(binary, model="gpt-6-astra", cwd=temp, options=cmd[1:-2])
                        self.assertEqual(result["exit_code"], expected_code, str(result))
                        self.assertEqual(result["scope"], "separate_probe")
                        self.assertEqual(result["server_reported"], observed)
                        self.assertEqual(result["body_label"], label)
                        self.assertNotIn("account", result)
                    finally:
                        await stack.aclose()
                    return
                await relay.start()
            try:
                async with relay.serve(base / "rpc.sock"), unix_connect(str(base / "rpc.sock"), max_size=128 << 20) as ws:
                    await ws.send(json.dumps({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "codex-tui", "version": "0.153.4"}, "capabilities": {"experimentalApi": True}}}))
                    await self.receive(ws, lambda msg: msg.get("id") == 1)
                    await ws.send(json.dumps({"method": "initialized"}))
                    await ws.send(json.dumps({"id": 2, "method": "thread/start", "params": {"model": "gpt-6-astra", "modelProvider": "fixture", "cwd": temp, "ephemeral": True, "approvalPolicy": "never", "sandbox": "read-only"}}))
                    response = await self.receive(ws, lambda msg: msg.get("id") == 2)
                    self.assertNotIn("error", response, str(response.get("error")))
                    tid = response["result"]["thread"]["id"]
                    for index in range(len(reasoning or [0])):
                        await ws.send(json.dumps({"id": 3 + index, "method": "turn/start", "params": {"threadId": tid, "input": [{"type": "text", "text": "Reply OK."}]}}))
                        await self.receive(ws, lambda msg: msg.get("method") == "turn/completed")
                    await asyncio.sleep(0.2)
                    snapshot = state.snapshot()
                    self.assertEqual(api.requests[-1]["model"], "gpt-6-astra")
                    if hidden_title:
                        await ws.send(json.dumps({"id": 100, "method": "thread/start", "params": {
                            "model": "gpt-5.6-luna", "modelProvider": "fixture", "cwd": temp,
                            "ephemeral": True, "threadSource": "system", "approvalPolicy": "never",
                            "sandbox": "read-only", "config": {"model_reasoning_effort": "low"}}}))
                        title = await self.receive(ws, lambda msg: msg.get("id") == 100)
                        self.assertNotIn("error", title)
                        hidden_id = title["result"]["thread"]["id"]
                        await ws.send(json.dumps({"id": 101, "method": "turn/start", "params": {
                            "threadId": hidden_id, "effort": "low", "input": [{"type": "text", "text": "Reply OK."}]}}))
                        await self.receive(ws, lambda msg: msg.get("method") == "turn/completed" and msg.get("params", {}).get("threadId") == hidden_id)
                        await asyncio.sleep(.2)
                        self.assertEqual(api.requests[-1]["model"], "gpt-5.6-luna")
                        self.assertEqual(state.snapshot()["thread"], snapshot["thread"])
                        self.assertEqual(state.selected, tid)
                    self.assertEqual(snapshot["thread"]["observed"], observed, str(snapshot))
                    self.assertEqual(snapshot["thread"]["mismatch"], observed if observed == "gpt-4o" else None)
                    self.assertEqual(snapshot["thread"]["body_label"], label)
                    self.assertEqual(snapshot["thread"]["label_mismatch"], label if label == "gpt-4o" else None)
                    if reasoning:
                        signal = snapshot["thread"]["reasoning"]
                        self.assertEqual(signal["samples"], len(reasoning))
                        self.assertEqual(signal["exact_516"], reasoning.count(516))
                        self.assertEqual(signal["last_tokens"], reasoning[-1])
                        self.assertEqual(signal["alert"], "suspect")
            finally:
                await relay.close()
                await stack.aclose()

    async def receive(self, ws, predicate):
        async with asyncio.timeout(40):
            async for raw in ws:
                msg = json.loads(raw)
                if predicate(msg):
                    return msg
        self.fail("Expected Codex response was not received")

    async def test_header_confirms_model(self):
        await self.exercise("gpt-6-astra")

    async def test_hidden_luna_title_does_not_replace_main_astra_thread(self):
        await self.exercise("gpt-6-astra", hidden_title=True)

    async def test_header_routes_to_gpt4o(self):
        await self.exercise("gpt-4o")

    async def test_consistent_body_label_without_header_is_unverified(self):
        await self.exercise(None, label="gpt-6-astra-2026-09-01")

    async def test_body_label_of_another_family_without_header_is_a_label_mismatch(self):
        if not native_build():
            self.skipTest("a stock executable does not disclose the body label")
        await self.exercise(None, label="gpt-4o")

    async def test_header_outranks_a_body_label_in_either_direction(self):
        if not native_build():
            self.skipTest("a stock executable does not disclose the body label")
        await self.exercise("gpt-6-astra", label="gpt-4o")
        await self.exercise("gpt-4o", websocket=True, label="gpt-6-astra")

    async def test_websocket_metadata_confirms_model(self):
        await self.exercise("gpt-6-astra", websocket=True)

    async def test_websocket_metadata_reports_reroute(self):
        await self.exercise("gpt-4o", websocket=True)

    async def test_websocket_without_metadata_is_unverified(self):
        await self.exercise(None, websocket=True)

    async def test_standalone_probe_checks_a_reported_match(self):
        await self.exercise("gpt-6-astra", probe_mode=True)

    async def test_standalone_probe_detects_gpt4o(self):
        await self.exercise("gpt-4o", websocket=True, probe_mode=True)

    async def test_standalone_probe_cannot_pass_without_evidence(self):
        await self.exercise(None, probe_mode=True)

    async def test_standalone_probe_reports_a_body_label_mismatch(self):
        if not native_build():
            self.skipTest("a stock executable does not disclose the body label")
        await self.exercise(None, websocket=True, probe_mode=True, label="gpt-4o")

    async def test_sse_reasoning_signal_without_model_disclosure(self):
        await self.exercise(None, reasoning=[516, 0, 516, 2000, 516])

    async def test_websocket_reasoning_signal_with_matching_model(self):
        await self.exercise("gpt-6-astra", websocket=True, reasoning=[516, 0, 516, 2000, 516])


if __name__ == "__main__":
    unittest.main()
