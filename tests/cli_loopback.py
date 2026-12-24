"""Opt-in real Codex CLI test. Only a loopback Responses fixture, no real key."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http.client import HTTPConnection
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from threading import Thread
from unittest.mock import patch
import unittest

from test_runtime import o, p, REPORT, SECRET

MODEL = "z-ai/glm-5.3-flash"
ENDPOINT = "crusoe/fp4"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        if self.path == f"/api/v1/models/{MODEL}/endpoints":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"data": {"id": MODEL, "endpoints": [
                dict(tag=ENDPOINT, status=0, provider_name="Crusoe", quantization="fp4",
                     supported_parameters=["tools", "reasoning"])]}}).encode())
            return
        if self.path != "/api/v1/models":
            self.send_error(404)
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps({"data": [dict(id=MODEL, supported_parameters=["tools"],
                                                   context_length=64000,
                                                   reasoning={"supported_efforts": ["high"]})]}).encode())

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        body = json.loads(raw)
        self.server.requests.append((body, self.headers.get("Authorization") == "Bearer " + SECRET))
        if self.path != "/api/v1/responses" or SECRET.encode() in raw:
            self.send_error(400)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.end_headers()

        def event(kind, **kwargs):
            payload = json.dumps(dict(type=kind, **kwargs))
            self.wfile.write(f"event: {kind}\ndata: {payload}\n\n".encode())

        event("response.created", response={"id": "resp_mock"})
        if len(self.server.requests) == 1:
            command = ("if ($env:OPENROUTER_API_KEY) { throw 'leaked' }\n"
                       "Set-Content -LiteralPath 'demo.c' -Value 'int main(void){return 0;}'\n"
                       "Write-Output 'fixture-ok'" if os.name == "nt" else
                       "test -z \"$OPENROUTER_API_KEY\" && echo 'int main(void){return 0;}' > demo.c && echo fixture-ok")
            if os.environ.get("TEST_PIO_ROOT"):
                command = ("python -B -c \"print(2+2)\"\nif ($LASTEXITCODE) {throw 'python'}\n"
                           "pio run -e ch -s -j 6\nif ($LASTEXITCODE) {throw 'build'}\n"
                           "if (!(Test-Path .pio/build/ch/firmware.bin)) {throw 'missing firmware'}\n" + command)
            if self.server.pytest:
                python = sys.executable.replace("'", "''")
                command += ("\n$env:QT_QPA_PLATFORM = 'offscreen'\n"
                            f"& '{python}' -B -m pytest -q -p no:cacheprovider test_demo.py")
                if self.server.pytest == "empty":
                    command += " -k missing\nexit $LASTEXITCODE"
            item = dict(type="function_call", id="fc_mock", call_id="call_mock", name="exec_command",
                        arguments=json.dumps({"cmd": command, "yield_time_ms": 30000}))
        else:
            report = dict(REPORT, build="skipped", tests="passed" if self.server.pytest else "skipped")
            item = dict(type="message", role="assistant", id="msg_mock",
                        content=[dict(type="output_text", text=json.dumps(report))])
        event("response.output_item.done", output_index=0, item=item)
        response = dict(id="resp_mock", status="completed", usage=dict(input_tokens=42, output_tokens=7, total_tokens=49))
        if self.headers.get("X-OpenRouter-Metadata") == "enabled":
            response["openrouter_metadata"] = {"endpoints": {"available": [
                {"provider": "Crusoe", "selected": True}]}}
        event("response.completed", response=response)


class Loopback(unittest.TestCase):
    def test_worker(self):
        self.worker(False)

    def test_pinned_worker(self):
        self.worker(True)

    def test_resumed_worker_uses_new_endpoint(self):
        self.worker(True, resume=True)

    @unittest.skipUnless(os.name == "nt" and importlib.util.find_spec("pytest") and not os.getenv("TEST_PIO_ROOT"),
                         "requires Windows with pytest and no PlatformIO fixture")
    def test_windows_pytest(self):
        for case in ("pass", "empty"):
            with self.subTest(case=case):
                self.worker(False, pytest=case)

    def worker(self, pinned, pytest=False, resume=False):
        with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            server.requests = []
            server.pytest = pytest
            Thread(target=server.serve_forever, daemon=True).start()
            root = Path(tmp).resolve()
            try:
                with patch.object(p, "API", f"http://127.0.0.1:{server.server_port}/api/v1"), \
                        patch.object(p, "upstream", side_effect=lambda t: HTTPConnection(
                            "127.0.0.1", server.server_port, timeout=t)), \
                        patch.object(p, "_key_observation", return_value=(
                            type("KB", (), {"limit": None, "limit_remaining": None,
                                            "effective_budget_remaining": None})(), None)), \
                        patch.object(p, "_credits_observation", return_value=(
                            type("AC", (), {"total_credits": p.Decimal("100"), "total_usage": p.Decimal("0"),
                                            "balance": p.Decimal("100")})(), None, True)), \
                        patch.object(os, "environ", dict(os.environ) | {p.KEY: SECRET, "NO_PROXY": "127.0.0.1"}):
                    route = f"endpoint={ENDPOINT}" if pinned and not resume else ""
                    run = o.handle(root, "init", data={
                        "command": f"$orchestrator provider=openrouter model={MODEL} {route} effort=high -- Create demo.c",
                        "scope": ["demo.c"]})["id"]
                    if resume:
                        status = o.handle(root, "resume", run, {"endpoint": ENDPOINT, "iterations": 4})
                        self.assertEqual(status["endpoint"], ENDPOINT)
                        self.assertEqual(server.requests, [])
                    tools = []
                    if pytest:
                        (root / "test_demo.py").write_text("def test_demo(): assert 1 + 1 == 2\n")
                    if os.environ.get("TEST_PIO_ROOT"):
                        self.assertEqual(os.name, "nt")
                        tools.append(Path(os.environ["TEST_PIO_ROOT"]).resolve())
                        (root / "platformio.ini").write_text(
                            "[env:ch]\nplatform = ch32v\nboard = genericCH32V003F4P6\nframework = arduino\n")
                        (root / "src").mkdir()
                        (root / "src/main.cpp").write_text(
                            "#include <Arduino.h>\nvoid setup(){}\nvoid loop(){delay(10);}\n")
                    result = o.handle(root, "run", run, timeout=90, tools=tools)
                    self.assertEqual(result["metrics"]["sandbox_probe"],
                                     "passed" if os.name == "nt" else "not_applicable")
                    progress = json.loads((root / ".codex-orchestrator" / "runs" / run / "1/progress.json").read_bytes())
                    self.assertEqual(progress["phase"], "finished")
                    self.assertEqual(progress["status"], result["status"])
                    self.assertTrue(progress["last_cli_event_at"])
                    self.assertTrue(progress["cli_started"])
                    self.assertNotIn(SECRET, str(progress))
                    if pinned:
                        self.assertTrue(progress["provider_request_started"])
                        self.assertEqual(progress["requests_started"], 2)
                        self.assertEqual(progress["responses_completed"], 2)
                        self.assertEqual(progress["responses_interrupted"], 0)
                        self.assertEqual(progress["provider_confirmations"], 2)
                        self.assertEqual(progress["routed_ok"], 2)
                        self.assertTrue(progress["last_response_at"])
                    self.assertFalse((root / "demo.c").exists())
                    self.assertEqual(len(server.requests), 2)
                    if pinned:
                        self.assertEqual(result["metrics"]["routed_requests"], 2)
                        self.assertEqual(result["metrics"]["confirmed_provider"], "Crusoe")
                    for body, auth in server.requests:
                        if pinned:
                            self.assertEqual(body["provider"], dict(only=[ENDPOINT], order=[ENDPOINT],
                                                                   allow_fallbacks=False))
                        else:
                            self.assertNotIn("provider", body)
                        self.assertTrue(auth)
                        self.assertEqual(body["model"], MODEL)
                        self.assertEqual(body["reasoning"]["effort"], "high")
                        self.assertFalse(body.get("store"))
                        self.assertFalse(body.get("previous_response_id"))
                        self.assertNotIn(SECRET, json.dumps(body))
                    outputs = [i["output"] for i in body["input"] if i.get("type") == "function_call_output"]
                    self.assertIn("fixture-ok", str(outputs))
                    if pytest == "empty":
                        self.assertIn("1 deselected", str(outputs))
                        self.assertEqual(result["metrics"]["check_results"], [
                            dict(command_index=1, kind="test", tool="pytest", exit_code=5, status="failed")])
                        self.assertEqual(result["status"], "blocked")
                        self.assertEqual(result["report"]["check_diagnostics"], {"tests": ["nonzero_exit"]})
                        return
                    if pytest:
                        self.assertIn("1 passed", str(outputs))
                        self.assertEqual(result["metrics"]["check_results"], [
                            dict(command_index=1, kind="test", tool="pytest", exit_code=0, status="passed")])
                        self.assertEqual(result["status"], "review")
                    self.assertEqual(result["changes"]["paths"], ["demo.c"])
                    o.handle(root, "accept", run)
                    self.assertIn(b"main", (root / "demo.c").read_bytes())
            finally:
                server.shutdown()


if __name__ == "__main__":
    unittest.main()
