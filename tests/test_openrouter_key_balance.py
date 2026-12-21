"""Offline tests for the manually invoked OpenRouter key-limit helper."""
import importlib.util
import io
import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

SCRIPT = (Path(__file__).resolve().parents[1] / ".agents/skills/openrouter-key-balance"
          / "scripts/check_balance.py")
spec = importlib.util.spec_from_file_location("key_limit_test_target", SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
TOKEN = "fixture-only-not-a-real-key"


class BalanceTests(unittest.TestCase):
    def invoke(self, *, status=200, body=b"", failure=None):
        response = MagicMock()
        response.__enter__.return_value = response
        response.status = status
        reader = io.BytesIO(body)
        response.read1.side_effect = reader.read
        conn = MagicMock()
        conn.getresponse.return_value = response
        if failure is not None:
            conn.request.side_effect = failure
        out, err = io.StringIO(), io.StringIO()
        with patch.object(mod.http.client, "HTTPSConnection", return_value=conn) as make, \
                patch.dict(os.environ, {"OPENROUTER_API_KEY": TOKEN}), \
                patch.object(sys, "argv", ["check_balance.py"]), redirect_stdout(out), redirect_stderr(err):
            code = mod.main()
        make.assert_called_once()
        self.assertEqual(make.call_args.args, ("openrouter.ai",))
        self.assertGreater(make.call_args.kwargs["timeout"], 0)
        self.assertTrue(make.call_args.kwargs["context"].check_hostname)
        self.assertEqual(make.call_args.kwargs["context"].verify_mode, mod.ssl.CERT_REQUIRED)
        conn.request.assert_called_once_with("GET", "/api/v1/key", headers={"Authorization": "Bearer " + TOKEN})
        conn.close.assert_called_once()
        self.assertNotIn(TOKEN, out.getvalue() + err.getvalue())
        if status != 200:
            response.read1.assert_not_called()
        return code, out.getvalue(), err.getvalue()

    def test_exact_amounts_and_filtered_single_request(self):
        code, out, err = self.invoke(body=b'{"data":{"limit":5,"limit_remaining":0.0000000000000000174,'
                                          b'"extra":"fixture-only-not-a-real-key","usage":9.2}}')
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out, parse_float=Decimal),
                         {"limit": 5, "limit_remaining": Decimal("0.0000000000000000174")})

    def test_zero_and_no_cap(self):
        for limit, remaining in [(20, 0), (0, 0), (None, None)]:
            obj = {"limit": limit, "limit_remaining": remaining}
            code, out, err = self.invoke(body=json.dumps({"data": obj}).encode())
            self.assertEqual((code, json.loads(out), err), (0, obj, ""))

    def test_missing_and_invalid_key_make_no_request(self):
        for environ, expected in [({}, "missing_key"), ({"OPENROUTER_API_KEY": ""}, "missing_key"),
                                  ({"OPENROUTER_API_KEY": "bad\r\n" + TOKEN}, "invalid_key")]:
            fetch = Mock()
            with self.assertRaisesRegex(mod.BalanceError, "^" + expected + "$"):
                mod.read_balance(environ=environ, fetch=fetch)
            fetch.assert_not_called()

    def test_bad_json_and_invalid_fields(self):
        for payload in [b"{}", b"null", b"[]", b"not-json", b'{"data":{}}',
                        b'{"data":{"limit":true,"limit_remaining":0}}',
                        b'{"data":{"limit":1,"limit_remaining":"0.8"}}',
                        b'{"data":{"limit":1,"limit_remaining":NaN}}',
                        b'{"data":{"limit":Infinity,"limit_remaining":0}}',
                        b'{"data":{"limit":2,"limit_remaining":-1}}',
                        b'{"data":{"limit":2,"limit_remaining":3}}',
                        b'{"data":{"limit":1,"limit_remaining":null}}',
                        b'{"data":{"limit":null,"limit_remaining":0}}',
                        b'{"data":{"limit":1,"limit":2,"limit_remaining":0}}',
                        b'{"data":{"limit":1,"limit_remaining":0,"other":NaN}}',
                        b'{"data":{"limit":2,"limit_remaining":1},"metadata":"\xff"}']:
            with self.subTest(payload=payload), self.assertRaisesRegex(mod.BalanceError, "^invalid_response$"):
                mod.parse_balance(payload)

    def test_body_too_large(self):
        self.assertEqual(self.invoke(body=b"x" * (mod.MAX_BYTES + 1)), (1, "", "response_too_large\n"))

    def test_http_statuses_never_read_or_follow(self):
        for status, error in [(301, "redirect_refused"), (307, "redirect_refused"),
                              (401, "access_denied"), (403, "access_denied"),
                              (429, "rate_limited"), (503, "provider_unavailable")]:
            with self.subTest(status=status):
                self.assertEqual(self.invoke(status=status, body=TOKEN.encode()), (1, "", error + "\n"))

    def test_network_errors_do_not_echo_exceptions(self):
        for exc, error in [(TimeoutError(TOKEN), "timeout"), (OSError(TOKEN), "network_error"),
                           (mod.http.client.HTTPException(TOKEN), "network_error")]:
            self.assertEqual(self.invoke(failure=exc), (1, "", error + "\n"))

    def test_installed_style_entrypoint_missing_key_and_rejected_argument(self):
        env = {k: os.environ[k] for k in ("SystemRoot", "TEMP", "TMP", "PATH") if k in os.environ}
        for args, code, message in [([], 1, "missing_key"), ([TOKEN], 2, "unexpected_arguments")]:
            proc = subprocess.run([sys.executable, "-I", "-B", str(SCRIPT), *args],
                                  env=env, capture_output=True, timeout=10, text=True)
            self.assertEqual((proc.returncode, proc.stdout, proc.stderr.strip()), (code, "", message))


if __name__ == "__main__":
    unittest.main(verbosity=2)
