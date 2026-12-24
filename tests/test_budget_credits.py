"""Offline tests for account credits, effective_budget, limit_source, and management-key isolation."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import http.client
import importlib.util
from io import BytesIO
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

HERE = Path(__file__).resolve()
ROOT = HERE.parents[1]
SCRIPTS = ROOT / ".agents/skills/orchestrator/scripts"
BALANCE_SCRIPT = ROOT / ".agents/skills/openrouter-key-balance/scripts/check_balance.py"
sys.path.insert(0, str(SCRIPTS))

import orchestrator as o
import planbundle
import provider as p
import workspace as ws

spec = importlib.util.spec_from_file_location("credits_balance_target", BALANCE_SCRIPT)
cb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cb)

API_KEY = "test-api-key-sentinel-1111"
MGMT_KEY = "test-mgmt-key-sentinel-9999"
MODEL = "fixture/model"
CFG = dict(reserve_usd="1.00", poll_seconds=60, grace_seconds=0)


def key_obs(limit="10", remaining="5", effective=None, error=None):
    if error is not None:
        return None, error
    return SimpleNamespace(
        limit=Decimal(limit) if limit is not None else None,
        limit_remaining=Decimal(remaining) if remaining is not None else None,
        effective_budget_remaining=Decimal(effective) if effective is not None else None,
    ), None


def credits_obs(balance="10", error=None, used_mgmt=True):
    if error is not None:
        return None, error, used_mgmt
    bal = Decimal(balance)
    return SimpleNamespace(total_credits=bal + Decimal("2"), total_usage=Decimal("2"), balance=bal), None, used_mgmt


def mock_http_response(status=200, body=b"", headers=None):
    headers = {k.lower(): v for k, v in (headers or {}).items()}
    conn = Mock()
    resp = Mock()
    resp.status = status
    resp.getheader.side_effect = lambda name, default=None: headers.get(name.lower(), default)
    reader = BytesIO(body)
    resp.read.side_effect = lambda n=-1: reader.read(n)
    resp.read1.side_effect = lambda n=-1: reader.read(n)
    resp.readline.side_effect = reader.readline
    resp.__enter__ = Mock(return_value=resp)
    resp.__exit__ = Mock(return_value=False)
    conn.getresponse.return_value = resp
    conn.sock = None
    return conn


def local_post(server, env, body=None):
    with p.closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as client:
        client.request("POST", "/v1/responses", json.dumps(body or {"model": MODEL}),
                       {"Authorization": "Bearer " + env[p.KEY]})
        resp = client.getresponse()
        return resp.status, resp.read(), dict(resp.getheaders())


def completed_sse():
    return b'data: {"type":"response.completed","response":{}}\n'


def report_events():
    report = {"status": "done", "done": [1], "summary": "ok", "build": "skipped", "tests": "skipped"}
    return "\n".join([
        json.dumps({"type": "item.completed", "item": {"id": "m1", "type": "agent_message",
                                                       "text": json.dumps(report)}}),
        json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}),
    ]).encode() + b"\n"


class CheckBalanceCreditsParsing(unittest.TestCase):
    def test_parse_key_budget_reads_effective_budget(self):
        body = json.dumps({
            "data": {
                "limit": 100,
                "limit_remaining": 40,
                "effective_budget": {"scope": "member", "remaining_usd": -0.25},
            }
        }).encode()
        result = cb.parse_key_budget(body)
        self.assertEqual(result.limit, Decimal("100"))
        self.assertEqual(result.limit_remaining, Decimal("40"))
        self.assertEqual(result.effective_budget_remaining, Decimal("-0.25"))

        body_null = json.dumps({"data": {"limit": None, "limit_remaining": None, "effective_budget": None}}).encode()
        self.assertIsNone(cb.parse_key_budget(body_null).effective_budget_remaining)

        body_null_rem = json.dumps({
            "data": {"limit": None, "limit_remaining": None, "effective_budget": {"remaining_usd": None}}
        }).encode()
        self.assertIsNone(cb.parse_key_budget(body_null_rem).effective_budget_remaining)

        body_absent = json.dumps({"data": {"limit": 10, "limit_remaining": 5}}).encode()
        self.assertIsNone(cb.parse_key_budget(body_absent).effective_budget_remaining)

        for bad in (
            b'{"data":{"limit":10,"limit_remaining":5,"effective_budget":"bad"}}',
            b'{"data":{"limit":10,"limit_remaining":5,"effective_budget":{}}}',
            b'{"data":{"limit":10,"limit_remaining":5,"effective_budget":{"remaining_usd":true}}}',
            b'{"data":{"limit":10,"limit_remaining":5,"effective_budget":{"remaining_usd":NaN}}}',
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(cb.BalanceError, "^invalid_response$"):
                cb.parse_key_budget(bad)

    def test_parse_credits_exact_and_negative(self):
        pos = cb.parse_credits(b'{"data":{"total_credits":10.5,"total_usage":3.25}}')
        self.assertEqual(pos.balance, Decimal("7.25"))
        neg = cb.parse_credits(b'{"data":{"total_credits":5,"total_usage":6.125}}')
        self.assertEqual(neg.balance, Decimal("-1.125"))
        for bad in (
            b"{}",
            b'{"data":{"total_credits":10}}',
            b'{"data":{"total_credits":true,"total_usage":1}}',
            b'{"data":{"total_credits":10,"total_usage":"1"}}',
            b'{"data":{"total_credits":10,"total_usage":-1}}',
            b'{"data":{"total_credits":NaN,"total_usage":0}}',
            b'{"data":{"total_credits":10,"total_credits":1,"total_usage":0}}',
        ):
            with self.subTest(bad=bad), self.assertRaisesRegex(cb.BalanceError, "^invalid_response$"):
                cb.parse_credits(bad)

    def test_credits_uses_management_key_or_falls_back_to_api_key(self):
        seen = []

        def fake_fetch(key, path=None, timeout=None):
            seen.append((key, path))
            if path == "/api/v1/credits":
                return b'{"data":{"total_credits":20,"total_usage":5}}'
            return b'{"data":{"limit":10,"limit_remaining":8}}'

        res, used_mgmt = cb.read_credits(
            environ={"OPENROUTER_API_KEY": API_KEY, "OPENROUTER_MANAGEMENT_KEY": MGMT_KEY},
            fetch=fake_fetch,
        )
        self.assertTrue(used_mgmt)
        self.assertEqual(res.balance, Decimal("15"))
        self.assertEqual(seen, [(MGMT_KEY, "/api/v1/credits")])

        seen.clear()
        res2, used_mgmt2 = cb.read_credits(
            environ={"OPENROUTER_API_KEY": API_KEY},
            fetch=fake_fetch,
        )
        self.assertFalse(used_mgmt2)
        self.assertEqual(res2.balance, Decimal("15"))
        self.assertEqual(seen, [(API_KEY, "/api/v1/credits")])

        # Key endpoint must never use OPENROUTER_MANAGEMENT_KEY.
        seen.clear()
        kb = cb.read_key_budget(
            environ={"OPENROUTER_API_KEY": API_KEY, "OPENROUTER_MANAGEMENT_KEY": MGMT_KEY},
            fetch=fake_fetch,
        )
        self.assertEqual(kb.limit_remaining, Decimal("8"))
        self.assertEqual(seen, [(API_KEY, "/api/v1/key")])

        # Malformed management key must fail instead of falling back silently.
        bad_fetch = Mock()
        with self.assertRaisesRegex(cb.BalanceError, "^invalid_key$"):
            cb.read_credits(
                environ={"OPENROUTER_API_KEY": API_KEY, "OPENROUTER_MANAGEMENT_KEY": "bad\nkey"},
                fetch=bad_fetch,
            )
        bad_fetch.assert_not_called()


class BudgetBalanceAndCreditsGuard(unittest.TestCase):
    def test_minimum_of_account_balance_key_limit_and_effective_budget(self):
        cases = [
            ("account_lower", key_obs("10", "5", "4"), credits_obs("0.80"), "account_balance", "0.80"),
            ("key_lower", key_obs("10", "0.70", "4"), credits_obs("5"), "key_limit", "0.70"),
            ("effective_lower", key_obs("10", "5", "0.60"), credits_obs("5"), "effective_budget", "0.60"),
            ("negative_balance", key_obs("10", "5", None), credits_obs("-1.50"), "account_balance", "-1.50"),
            ("no_key_limit_low_balance", key_obs(None, None, None), credits_obs("0.90"), "account_balance", "0.90"),
            ("no_key_limit_low_effective", key_obs(None, None, "0.25"), credits_obs("5"), "effective_budget", "0.25"),
        ]
        for label, kobs, cobs, expected_source, expected_amount in cases:
            with self.subTest(label=label), \
                    patch.object(p, "_key_observation", return_value=kobs), \
                    patch.object(p, "_credits_observation", return_value=cobs), \
                    self.assertRaises(p.Failure) as err:
                p.check_budget(CFG)
            detail = err.exception.detail
            self.assertEqual(err.exception.code, "budget_pause")
            self.assertEqual(detail["reason"], "reserve_reached")
            self.assertEqual(detail["source"], expected_source)
            self.assertEqual(detail["remaining_usd"], expected_amount)
            self.assertIn(expected_amount, detail["message"])

    def test_no_key_limit_works_with_account_balance_and_pauses_on_403_even_with_effective_budget(self):
        with patch.object(p, "_key_observation", return_value=key_obs(None, None, "5")), \
                patch.object(p, "_credits_observation", return_value=credits_obs("5")):
            self.assertIsNone(p.check_budget(CFG))

        for used_mgmt, expected_code in ((False, "management_key_missing"), (True, "management_key_rejected")):
            with self.subTest(used_mgmt=used_mgmt), \
                    patch.object(p, "_key_observation", return_value=key_obs(None, None, "50")), \
                    patch.object(p, "_credits_observation", return_value=credits_obs(error="access_denied", used_mgmt=used_mgmt)), \
                    self.assertRaises(p.Failure) as err:
                p.check_budget(CFG)
            detail = err.exception.detail
            self.assertEqual(err.exception.code, "budget_pause")
            self.assertEqual(detail["reason"], "no_key_limit")
            self.assertIn("OPENROUTER_MANAGEMENT_KEY", detail["message"])
            self.assertEqual(detail["credits_warning"]["code"], expected_code)

    def test_credits_401_403_warns_once_and_does_not_requery_within_run(self):
        for used_mgmt, expected_code in ((False, "management_key_missing"), (True, "management_key_rejected")):
            with self.subTest(used_mgmt=used_mgmt):
                stats = {}
                guard = p.BudgetGuard(CFG, stats)
                with patch.object(p, "_key_observation", return_value=key_obs("10", "5")), \
                        patch.object(p, "_credits_observation",
                                     return_value=credits_obs(error="access_denied", used_mgmt=used_mgmt)) as credits_mock:
                    guard.check(retry=True)
                    guard.check(retry=True)
                    guard.check(retry=False)
                self.assertEqual(credits_mock.call_count, 1)
                self.assertEqual(len(stats["budget_warnings"]), 1)
                self.assertEqual(stats["credits_warning"]["code"], expected_code)
                self.assertEqual(stats["budget_warnings"][0]["code"], expected_code)
                self.assertNotIn("Continuing with key limit only", stats["credits_warning"]["message"])

        # Preflight 403 must carry over into provider.run (and its retries) via budget_session.
        session = {}
        with patch.object(p, "_key_observation", return_value=key_obs("10", "5")), \
                patch.object(p, "_credits_observation",
                             return_value=credits_obs(error="access_denied", used_mgmt=True)) as cmock, \
                patch.object(p, "catalog", return_value=dict(model=MODEL, efforts=[], context=64000)), \
                patch.object(p, "codex_binary", return_value="codex.exe"), \
                patch.object(p, "process", side_effect=[
                    p.Failure("network"),
                    (0, report_events(), b"", []),
                ]), \
                patch.object(p, "upstream", return_value=mock_http_response(200, completed_sse())), \
                patch.object(p, "time") as mock_time, \
                patch.dict(os.environ, {p.KEY: API_KEY, p.MANAGEMENT_KEY: MGMT_KEY}):
            mock_time.monotonic = time.monotonic
            mock_time.sleep = lambda *_: None
            with p.budget_session(session):
                p.check_budget(CFG)
                stats = dict(launches=0, retries=0)
                with self.assertRaises(p.Failure):
                    # No HTTP request hits relay in this stub, so request_unconfirmed is expected after checks.
                    p.run(Path.cwd(), "task", MODEL, None, stats, lambda: True, budget=CFG)
        self.assertEqual(cmock.call_count, 1)
        self.assertEqual(stats["credits_warning"]["code"], "management_key_rejected")

    def test_credits_transient_errors_follow_key_policy(self):
        for error in ("network_error", "rate_limited", "provider_unavailable", "timeout"):
            with self.subTest(error=error, mode="retry_succeeds"):
                guard = p.BudgetGuard(CFG)
                guard.retry_wait = 0
                with patch.object(p, "_key_observation", return_value=key_obs("10", "5")), \
                        patch.object(p, "_credits_observation",
                                     side_effect=[credits_obs(error=error), credits_obs("5")]) as cmock:
                    guard.check(retry=True)
                self.assertEqual(cmock.call_count, 2)

            with self.subTest(error=error, mode="retry_exhausted"):
                guard = p.BudgetGuard(CFG)
                guard.retry_wait = 0
                with patch.object(p, "_key_observation", return_value=key_obs("10", "5")), \
                        patch.object(p, "_credits_observation",
                                     side_effect=[credits_obs(error=error), credits_obs(error=error)]) as cmock, \
                        self.assertRaises(p.Failure) as err:
                    guard.check(retry=True)
                self.assertEqual(cmock.call_count, 2)
                self.assertEqual(err.exception.code, "budget_pause")
                self.assertEqual(err.exception.detail["reason"], error)
                self.assertEqual(err.exception.detail["source"], "account_balance")

            with self.subTest(error=error, mode="preflight_no_retry"):
                with patch.object(p, "_key_observation", return_value=key_obs("10", "5")), \
                        patch.object(p, "_credits_observation", return_value=credits_obs(error=error)) as cmock, \
                        self.assertRaises(p.Failure) as err:
                    p.check_budget(CFG)
                self.assertEqual(cmock.call_count, 1)
                self.assertEqual(err.exception.detail["reason"], error)

    def test_key_and_credits_run_concurrently_within_observation_timeout(self):
        guard = p.BudgetGuard(CFG)
        guard.observation_timeout = 0.45
        started = threading.Barrier(2, timeout=2)

        def slow_key(timeout=10):
            started.wait()
            time.sleep(0.18)
            return key_obs("10", "5")

        def slow_credits(timeout=10):
            started.wait()
            time.sleep(0.18)
            return credits_obs("5")

        t0 = time.monotonic()
        with patch.object(p, "_key_observation", side_effect=slow_key), \
                patch.object(p, "_credits_observation", side_effect=slow_credits):
            guard.check()
        self.assertLess(time.monotonic() - t0, 0.45)

    def test_watch_and_send_apply_same_credits_rule(self):
        stats = {}
        guard = p.BudgetGuard(dict(CFG, poll_seconds=1), stats)
        conn = mock_http_response(200, completed_sse())
        with patch.object(p, "_key_observation", return_value=key_obs(None, None)), \
                patch.object(p, "_credits_observation", side_effect=[credits_obs("5"), credits_obs("0.50")]):
            guard.send(conn, b"{}", {}, p.RelayMetrics(stats, None), time.monotonic() + 10)
            guard.watch()
        self.assertTrue(guard.paused.is_set())
        self.assertEqual(guard.detail["reason"], "reserve_reached")
        self.assertEqual(guard.detail["source"], "account_balance")
        self.assertEqual(guard.detail["remaining_usd"], "0.50")


class RelayLimitSource(unittest.TestCase):
    def test_pause_limit_sources_and_weight_exceeds_budget_forward_body_unchanged(self):
        cases = [
            (402, "openrouter_credits", "insufficient", "account_balance", None),
            (402, "openrouter_credits", "weight_exceeds_budget", "account_balance", "single request"),
            (402, "openrouter_key_limit", None, "key_limit", None),
            (403, "openrouter_guardrail_budget", None, "effective_budget", None),
            (403, "openrouter_workspace_budget", None, "effective_budget", None),
            (403, "openrouter_key_limit", None, "key_limit", None),
        ]
        for status, limit_source, err_reason, expected_source, hint_fragment in cases:
            with self.subTest(status=status, limit_source=limit_source, err_reason=err_reason):
                meta = {"limit_source": limit_source}
                if err_reason:
                    meta["reason"] = err_reason
                body = json.dumps({"error": {"code": status, "message": "raw-body-marker", "metadata": meta}}).encode()
                guard, env, row = p.BudgetGuard(CFG), {}, {}
                conn = mock_http_response(status, body, {"Content-Type": "application/json"})
                with patch.dict(os.environ, {p.KEY: API_KEY}), \
                        patch.object(p, "upstream", return_value=conn), \
                        patch.object(p, "_key_observation", return_value=key_obs("10", "5")), \
                        patch.object(p, "_credits_observation", return_value=credits_obs("5")), \
                        p.route(dict(model=MODEL), env, row, time.monotonic() + 15, guard) as (_, server):
                    got_status, got_body, _ = local_post(server, env)
                self.assertEqual(got_status, status)
                self.assertEqual(got_body, body)
                self.assertTrue(guard.paused.is_set())
                self.assertEqual(guard.detail["reason"], limit_source)
                self.assertEqual(guard.detail["limit_source"], limit_source)
                self.assertEqual(guard.detail["source"], expected_source)
                self.assertNotIn("raw-body-marker", json.dumps(guard.detail))
                self.assertNotIn("raw-body-marker", json.dumps(row))
                if hint_fragment:
                    self.assertEqual(guard.detail["error_reason"], "weight_exceeds_budget")
                    self.assertIn("reduce", guard.detail["message"].lower())
                    self.assertIn("credit", guard.detail["message"].lower())

    def test_403_without_or_unknown_limit_source_does_not_pause(self):
        for body in (
            b'{"error":{"code":403,"message":"blocked"}}',
            b'{"error":{"code":403,"message":"blocked","metadata":{"limit_source":"unknown_source"}}}',
            b'not-json',
        ):
            with self.subTest(body=body):
                guard, env, row = p.BudgetGuard(CFG), {}, {}
                conn = mock_http_response(403, body, {"Content-Type": "application/json"})
                with patch.dict(os.environ, {p.KEY: API_KEY}), \
                        patch.object(p, "upstream", return_value=conn), \
                        patch.object(p, "_key_observation", return_value=key_obs("10", "5")), \
                        patch.object(p, "_credits_observation", return_value=credits_obs("5")), \
                        p.route(dict(model=MODEL), env, row, time.monotonic() + 15, guard) as (_, server):
                    got_status, got_body, _ = local_post(server, env)
                self.assertEqual(got_status, 403)
                self.assertEqual(got_body, body)
                self.assertFalse(guard.paused.is_set())

    def test_402_without_known_limit_source_keeps_legacy_pause(self):
        for body in (
            b'{"error":{"code":402,"message":"pay"}}',
            b'{"error":{"code":402,"message":"pay","metadata":{"limit_source":"future_source"}}}',
            b'not-json',
        ):
            with self.subTest(body=body):
                guard, env = p.BudgetGuard(CFG), {}
                conn = mock_http_response(402, body, {"Content-Type": "application/json"})
                with patch.dict(os.environ, {p.KEY: API_KEY}), \
                        patch.object(p, "upstream", return_value=conn), \
                        patch.object(p, "_key_observation", return_value=key_obs("10", "5")), \
                        patch.object(p, "_credits_observation", return_value=credits_obs("5")), \
                        p.route(dict(model=MODEL), env, {}, time.monotonic() + 15, guard) as (_, server):
                    got_status, got_body, _ = local_post(server, env)
                self.assertEqual(got_status, 402)
                self.assertEqual(got_body, body)
                self.assertTrue(guard.paused.is_set())
                self.assertEqual(guard.detail["reason"], "provider_payment_required")

    def test_in_flight_budget_retries_with_retry_after_and_defaults_to_5s(self):
        body_402 = json.dumps({
            "error": {"code": 402, "message": "in flight",
                      "metadata": {"reason": "in_flight_budget_exhausted",
                                   "limit_source": "openrouter_in_flight_budget"}}
        }).encode()
        waits = []

        def fake_wait(self, seconds):
            waits.append(seconds)
            return False

        conns = [
            mock_http_response(402, body_402, {"Retry-After": "7"}),
            mock_http_response(402, body_402, {}),  # missing Retry-After -> 5 s
            mock_http_response(200, completed_sse(), {"Content-Type": "text/event-stream"}),
        ]
        guard, env, row = p.BudgetGuard(CFG), {}, {}
        with patch.dict(os.environ, {p.KEY: API_KEY}), \
                patch.object(p, "upstream", side_effect=conns), \
                patch.object(p, "_key_observation", return_value=key_obs("10", "5")), \
                patch.object(p, "_credits_observation", return_value=credits_obs("5")), \
                patch.object(p.BudgetGuard, "wait_interruptible", new=fake_wait), \
                p.route(dict(model=MODEL), env, row, time.monotonic() + 120, guard) as (_, server):
            status, body, _ = local_post(server, env)
        self.assertEqual(status, 200)
        self.assertIn(b"response.completed", body)
        self.assertFalse(guard.paused.is_set())
        self.assertEqual(waits, [7.0, 5.0])
        self.assertEqual(row["in_flight_retries"], 2)

    def test_in_flight_budget_retry_after_over_60_or_over_deadline_does_not_retry(self):
        body_402 = json.dumps({
            "error": {"code": 402, "message": "in flight",
                      "metadata": {"reason": "in_flight_budget_exhausted",
                                   "limit_source": "openrouter_in_flight_budget"}}
        }).encode()
        for label, retry_after, ttl in (("over_60", "61", 120), ("over_deadline", "15", 5),
                                        ("invalid_header", "not-a-date", 120)):
            with self.subTest(label=label):
                waits = []
                guard, env, row = p.BudgetGuard(CFG), {}, {}
                conn = mock_http_response(402, body_402, {"Retry-After": retry_after})
                with patch.dict(os.environ, {p.KEY: API_KEY}), \
                        patch.object(p, "upstream", return_value=conn) as up, \
                        patch.object(p, "_key_observation", return_value=key_obs("10", "5")), \
                        patch.object(p, "_credits_observation", return_value=credits_obs("5")), \
                        patch.object(p.BudgetGuard, "wait_interruptible",
                                     new=lambda self, s: (waits.append(s), False)[1]), \
                        p.route(dict(model=MODEL), env, row, time.monotonic() + ttl, guard) as (_, server):
                    status, body, _ = local_post(server, env)
                self.assertEqual(status, 402)
                self.assertEqual(body, body_402)
                self.assertEqual(waits, [])
                self.assertEqual(up.call_count, 1)
                self.assertFalse(guard.paused.is_set())
                self.assertTrue(server.in_flight_exhausted)

    def test_in_flight_budget_exhausted_ends_stage_without_budget_pause(self):
        body_402 = json.dumps({
            "error": {"code": 402, "message": "in flight",
                      "metadata": {"reason": "in_flight_budget_exhausted",
                                   "limit_source": "openrouter_in_flight_budget"}}
        }).encode()
        conns = [mock_http_response(402, body_402, {"Retry-After": "1"}) for _ in range(4)]

        def fake_process(args, prompt, work, env, timeout, stats=None, *, budget_guard=None):
            # Extract relay URL from args.
            url = next(a.split("=", 1)[1].strip('"') for a in args if "base_url=" in a)
            port = int(url.split(":")[2].split("/")[0])
            with p.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                client.request("POST", "/v1/responses", json.dumps({"model": MODEL}),
                               {"Authorization": "Bearer " + env[p.KEY]})
                resp = client.getresponse()
                resp.read()
            return 1, b'{"type":"error","message":"unexpected status 402 Payment Required"}\n', b"", []

        with patch.dict(os.environ, {p.KEY: API_KEY, p.MANAGEMENT_KEY: MGMT_KEY}), \
                patch.object(p, "upstream", side_effect=conns) as up, \
                patch.object(p, "catalog", return_value=dict(model=MODEL, efforts=[], context=64000)), \
                patch.object(p, "codex_binary", return_value="codex.exe"), \
                patch.object(p, "process", side_effect=fake_process), \
                patch.object(p, "_key_observation", return_value=key_obs("10", "5")), \
                patch.object(p, "_credits_observation", return_value=credits_obs("5")), \
                patch.object(p.BudgetGuard, "wait_interruptible", return_value=False):
            stats = dict(launches=0, retries=0)
            with self.assertRaises(p.Failure) as err:
                p.run(Path.cwd(), "task", MODEL, None, stats, lambda: True, budget=CFG)
        self.assertEqual(up.call_count, 4)  # 1 initial + 3 retries
        self.assertEqual(err.exception.code, "openrouter_in_flight_budget")
        self.assertEqual(stats["in_flight_retries"], 3)

    def test_in_flight_budget_wait_aborts_on_pause_or_stop(self):
        guard = p.BudgetGuard(CFG)
        t = threading.Thread(target=lambda: (time.sleep(0.05), guard.trip("reserve_reached")), daemon=True)
        t.start()
        t0 = time.monotonic()
        interrupted = guard.wait_interruptible(30)
        t.join(2)
        self.assertTrue(interrupted)
        self.assertLess(time.monotonic() - t0, 2)


class ManagementKeyIsolation(unittest.TestCase):
    def test_management_key_absent_from_all_child_envs_and_worker_config(self):
        env_patch = {p.KEY: API_KEY, p.MANAGEMENT_KEY: MGMT_KEY, "openrouter_management_key": MGMT_KEY}
        with patch.dict(os.environ, env_patch, clear=False), tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            for with_key in (False, True):
                isolated = p.isolated_env(root, with_key=with_key)
                self.assertNotIn(MGMT_KEY, isolated.values())
                self.assertFalse(any(k.upper() == p.MANAGEMENT_KEY for k in isolated))

            cfg = p.worker_config(root, True, (), None, "codex.exe")
            self.assertIn('shell_environment_policy.filters.OPENROUTER_MANAGEMENT_KEY="exclude"', cfg)

            genv = ws.git_env()
            self.assertFalse(any(k.upper() in (p.KEY, p.MANAGEMENT_KEY) for k in genv))

            with patch.object(p.subprocess, "run", return_value=Mock(returncode=0)) as mock_run:
                p._kill_process_tree(Mock(pid=1234))
                if os.name == "nt":
                    passed_env = mock_run.call_args.kwargs.get("env")
                    self.assertIsNotNone(passed_env)
                    self.assertFalse(any(k.upper() in (p.KEY, p.MANAGEMENT_KEY) for k in passed_env))

            with patch.object(p.subprocess, "run", return_value=Mock(returncode=0)) as mock_run:
                p._validate_powershell_command("Write-Output 'ok'")
                if os.name == "nt":
                    passed_env = mock_run.call_args.kwargs["env"]
                    self.assertFalse(any(k.upper() in (p.KEY, p.MANAGEMENT_KEY) for k in passed_env))

            if os.name == "nt":
                probe_res = Mock(returncode=0, stdout=b"x", stderr=b"")
                with patch.object(p.subprocess, "run", return_value=probe_res) as mock_run:
                    try:
                        p.run_probe("codex.exe", root, root, [], 5)
                    except p.Failure:
                        pass
                    passed_env = mock_run.call_args.kwargs["env"]
                    self.assertNotIn(MGMT_KEY, passed_env.values())
                    self.assertNotIn(API_KEY, passed_env.values())

            fake_child = Mock()
            fake_child.stdout = BytesIO(b"out " + MGMT_KEY.encode() + b"\n")
            fake_child.stderr = BytesIO(b"")
            fake_child.wait.return_value = 0
            with patch.object(p, "codex_binary", return_value="codex.exe"), \
                    patch.object(p, "_validate_powershell_command"), \
                    patch.object(p.subprocess, "Popen", return_value=fake_child) as mock_popen:
                out_file = root / "check.log"
                p.run_sandbox_command(root, "Write-Output hi", output_file=out_file)
                passed_env = mock_popen.call_args.kwargs["env"]
                self.assertNotIn(MGMT_KEY, passed_env.values())
                self.assertNotIn(API_KEY, passed_env.values())
                self.assertNotIn(MGMT_KEY, out_file.read_text(encoding="utf-8"))

            with self.assertRaisesRegex(p.Failure, "secret_in_result"):
                p.interpret(0, "\n".join([
                    json.dumps({"type": "item.completed",
                                "item": {"id": "1", "type": "agent_message", "text": MGMT_KEY}}),
                    json.dumps({"type": "turn.completed", "usage": {"input_tokens": 1, "output_tokens": 1}}),
                ]).encode() + b"\n", b"", {})

            with self.assertRaisesRegex(p.Failure, "secret_in_prompt"):
                p.run(root, "prompt " + MGMT_KEY, MODEL, None, dict(launches=0, retries=0), lambda: True)

            captured_process_envs = []

            def fake_proc_with_post(args, prompt, work, env, timeout, stats=None, *, budget_guard=None):
                captured_process_envs.append(dict(env))
                url = next(a.split("=", 1)[1].strip('"') for a in args if "base_url=" in a)
                port = int(url.split(":")[2].split("/")[0])
                with p.closing(http.client.HTTPConnection("127.0.0.1", port, timeout=5)) as client:
                    client.request("POST", "/v1/responses", json.dumps({"model": MODEL}),
                                   {"Authorization": "Bearer " + env[p.KEY]})
                    client.getresponse().read()
                return 0, report_events(), b"", []

            conn = mock_http_response(200, completed_sse(), {"Content-Type": "text/event-stream"})
            with patch.object(p, "catalog", return_value=dict(model=MODEL, efforts=[], context=64000)), \
                    patch.object(p, "codex_binary", return_value="codex.exe"), \
                    patch.object(p, "upstream", return_value=conn), \
                    patch.object(p, "process", side_effect=fake_proc_with_post):
                p.run(root, "safe task", MODEL, None, dict(launches=0, retries=0), lambda: True)
            self.assertEqual(len(captured_process_envs), 1)
            self.assertNotIn(MGMT_KEY, captured_process_envs[0].values())
            self.assertNotIn(API_KEY, captured_process_envs[0].values())
            self.assertFalse(any(k.upper() == p.MANAGEMENT_KEY for k in captured_process_envs[0]))

            # Verify all three git subprocess call sites receive git_env() without either key.
            (root / ".git").mkdir()
            (root / "base").mkdir()
            (root / "work").mkdir()
            with patch.object(ws.subprocess, "run", return_value=Mock(returncode=1, stdout=b"")) as grun, \
                    patch.object(ws.subprocess, "check_output", return_value=b"") as gco:
                ws.git_ignored(root, ["a.txt"])
                list(ws.files(root, project=True))
                ws.git_diff(root, "work")
            self.assertEqual(grun.call_count, 2)
            for call in (*grun.call_args_list, *gco.call_args_list):
                passed_env = call.kwargs["env"]
                self.assertFalse(any(k.upper() in (p.KEY, p.MANAGEMENT_KEY) for k in passed_env))

            # Verify checkpoint rejects management key in WORKER-REPORT.md.
            state = {"id": "0" * 16, "stage": 0, "attempt": 1, "stage_attempt": 1, "readonly": False,
                     "done": [], "fix_done": [], "findings": [], "stages": [{"tasks": ["t"]}]}
            folder = root / "run1"
            folder.mkdir()
            sandbox = root / "sb"
            sandbox.mkdir()
            (sandbox / o.PROGRESS).write_text("- [ ] T1. t\n", encoding="utf-8")
            (sandbox / o.NOTES).write_text("note " + MGMT_KEY, encoding="utf-8")
            row = {}
            o.checkpoint(sandbox, folder, state, row, {}, o.activity(sandbox))
            self.assertTrue(row["checkpoint_invalid"])
            self.assertNotIn(MGMT_KEY.encode(), (folder / "interim-1.json").read_bytes())

            # Verify orchestrator CLI rejects management key in stdin and stdout.
            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(SCRIPTS / "orchestrator.py"), "parse"],
                input=json.dumps({"command": "$orchestrator status " + MGMT_KEY}).encode(),
                cwd=root, env={**os.environ, p.KEY: API_KEY, p.MANAGEMENT_KEY: MGMT_KEY},
                capture_output=True, timeout=15,
            )
            self.assertEqual(json.loads(proc.stdout)["error"], "secret_in_input")
            self.assertNotIn(MGMT_KEY.encode(), proc.stdout + proc.stderr)

    def test_empty_env_keys_do_not_trigger_secret_detection(self):
        with patch.dict(os.environ, {p.KEY: "", p.MANAGEMENT_KEY: ""}, clear=False), \
                tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            self.assertFalse(p.contains_secret("normal text"))
            self.assertFalse(p.contains_secret(b"normal bytes"))
            self.assertEqual(p.redact_secrets("abc"), "abc")
            src = root / "src"
            dst = root / "dst"
            src.mkdir()
            (src / "a.txt").write_text("hello", encoding="utf-8")
            ws.copy(src, dst)
            self.assertEqual((dst / "a.txt").read_text(encoding="utf-8"), "hello")

    def test_management_key_rejected_in_workspace_planbundle_and_planner(self):
        import importlib.util as _iu
        pspec = _iu.spec_from_file_location("planner_secret_test", ROOT / ".agents/skills/project-planner/scripts/planner.py")
        planner_mod = _iu.module_from_spec(pspec)
        pspec.loader.exec_module(planner_mod)
        with patch.dict(os.environ, {p.KEY: API_KEY, p.MANAGEMENT_KEY: MGMT_KEY}, clear=False), \
                tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            src = root / "src"
            dst = root / "dst"
            src.mkdir()
            (src / "leak.txt").write_text("x " + MGMT_KEY, encoding="utf-8")
            with self.assertRaisesRegex(p.Failure, "secret_in_workspace"):
                ws.copy(src, dst)
            with self.assertRaisesRegex(p.Failure, "secret_in_input"):
                planner_mod.safe({"note": MGMT_KEY})
            fixture = json.loads((ROOT / "tests/fixtures/planbundle-v1.json").read_bytes())
            fixture["goal"] = "leak " + MGMT_KEY
            bundle_path = root / ws.STATE / "planning" / fixture["plan_id"] / str(fixture["revision"]) / "bundle.json"
            bundle_path.parent.mkdir(parents=True, exist_ok=True)
            bundle_path.write_text(json.dumps(fixture), encoding="utf-8")
            with self.assertRaisesRegex(p.Failure, "secret_in_input"):
                planbundle.load(root, fixture["plan_id"], fixture["revision"])

    def test_resume_rechecks_key_and_credits_and_hides_management_key_everywhere(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "a.txt").write_text("before", encoding="utf-8")
            with patch.dict(os.environ, {p.KEY: API_KEY, p.MANAGEMENT_KEY: MGMT_KEY}), \
                    patch.object(p, "probe_mxc", return_value={"status": "passed"}), \
                    patch.object(p, "key_usage", return_value=None):
                init = o.handle(root, "init", data={
                    "command": f"$orchestrator provider=openrouter model={MODEL} reserve_usd=1.00 -- edit",
                    "scope": ["a.txt"],
                })
                ident = init["id"]

                # First run pauses because account balance < reserve even though key limit is high.
                with patch.object(p, "_key_observation", return_value=key_obs("100", "90")), \
                        patch.object(p, "_credits_observation", return_value=credits_obs("0.50")) as cmock:
                    paused = o.handle(root, "run", ident)
                self.assertEqual(cmock.call_count, 1)
                self.assertEqual(paused["status"], "paused_budget")
                self.assertEqual(paused["budget_pause"]["source"], "account_balance")
                self.assertEqual(paused["budget_pause"]["remaining_usd"], "0.50")

                # Explicit resume rechecks /credits; now /credits returns 403 -> warns once, runs by key limit.
                def fake_run(work, prompt, model, effort, stats, unchanged, *args, **kwargs):
                    (work / "a.txt").write_text("after", encoding="utf-8")
                    (work / o.PROGRESS).write_text("- [x] T1. edit\n", encoding="utf-8")
                    stats["launches"] = 1
                    guard = p.BudgetGuard(kwargs["budget"], stats)
                    guard.check()
                    return {"status": "done", "done": [1], "summary": "done", "build": "skipped", "tests": "skipped"}

                with patch.object(p, "_key_observation", return_value=key_obs("100", "90")) as kmock, \
                        patch.object(p, "_credits_observation",
                                     return_value=credits_obs(error="access_denied", used_mgmt=True)) as cmock, \
                        patch.object(p, "run", side_effect=fake_run):
                    resumed = o.handle(root, "resume", ident)
                self.assertEqual(resumed["status"], "review")
                self.assertGreaterEqual(kmock.call_count, 1)
                self.assertEqual(cmock.call_count, 1)  # latched after 403 in the same resume run
                self.assertEqual(resumed["credits_warning"]["code"], "management_key_rejected")

                # Management key must not appear in any saved state, log, or response.
                self.assertNotIn(MGMT_KEY, json.dumps(paused))
                self.assertNotIn(MGMT_KEY, json.dumps(resumed))
                for path in (root / ws.STATE).rglob("*"):
                    if path.is_file():
                        self.assertNotIn(MGMT_KEY.encode(), path.read_bytes(), str(path))


class Stage1bBudgetAlwaysOnAndFixes(unittest.TestCase):
    def test_consecutive_pauses_overwrite_all_optional_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "a.txt").write_text("base", encoding="utf-8")
            with patch.dict(os.environ, {p.KEY: API_KEY, p.MANAGEMENT_KEY: MGMT_KEY}), \
                    patch.object(p, "probe_mxc", return_value={"status": "passed"}), \
                    patch.object(p, "key_usage", return_value=None):
                init = o.handle(root, "init", data={
                    "command": f"$orchestrator provider=openrouter model={MODEL} -- edit",
                    "scope": ["a.txt"],
                })
                ident = init["id"]
                first_detail = {
                    "reason": "openrouter_credits",
                    "remaining_usd": "0.10",
                    "reserve_usd": "0.50",
                    "source": "account_balance",
                    "limit_source": "openrouter_credits",
                    "error_reason": "weight_exceeds_budget",
                    "message": "single request exceeds budget",
                    "credits_warning": {"code": "management_key_rejected", "message": "warn"},
                }
                second_detail = {
                    "reason": "timeout",
                    "remaining_usd": None,
                    "reserve_usd": "0.50",
                    "message": "timeout message",
                }
                with patch.object(p, "check_budget", side_effect=p.Failure("budget_pause", first_detail)):
                    first = o.handle(root, "run", ident)
                self.assertEqual(first["budget_pause"]["limit_source"], "openrouter_credits")
                self.assertEqual(first["budget_pause"]["error_reason"], "weight_exceeds_budget")
                self.assertEqual(first["budget_pause"]["source"], "account_balance")
                self.assertEqual(first["credits_warning"]["code"], "management_key_rejected")

                with patch.object(p, "check_budget", side_effect=p.Failure("budget_pause", second_detail)):
                    second = o.handle(root, "resume", ident)
                bp = second["budget_pause"]
                self.assertEqual(bp["reason"], "timeout")
                self.assertIsNone(bp["remaining_usd"])
                self.assertIsNone(bp["source"])
                self.assertIsNone(bp["limit_source"])
                self.assertIsNone(bp["error_reason"])
                self.assertEqual(bp["message"], "timeout message")
                self.assertIsNone(bp["credits_warning"])
                self.assertNotIn("credits_warning", second)

    def test_default_reserve_050_explicit_override_free_and_openai(self):
        paid = o.parse(f"$orchestrator provider=openrouter model={MODEL} -- work")
        self.assertEqual(paid["budget"], dict(reserve_usd="0.50", poll_seconds=60, grace_seconds=5))

        explicit = o.parse(f"$orchestrator provider=openrouter model={MODEL} reserve_usd=2.25 -- work")
        self.assertEqual(explicit["budget"], dict(reserve_usd="2.25", poll_seconds=60, grace_seconds=5))

        interval_only = o.parse(f"$orchestrator provider=openrouter model={MODEL} budget_interval=25 -- work")
        self.assertEqual(interval_only["budget"], dict(reserve_usd="0.50", poll_seconds=25, grace_seconds=5))

        free_default = o.parse(f"$orchestrator provider=openrouter model={MODEL}:free -- work")
        self.assertNotIn("budget", free_default)
        self.assertIsNone(o.effective_budget(free_default))

        free_explicit = o.parse(f"$orchestrator provider=openrouter model={MODEL}:free reserve_usd=1.00 -- work")
        self.assertEqual(free_explicit["budget"], dict(reserve_usd="1.00", poll_seconds=60, grace_seconds=5))

        native = o.parse("$orchestrator model=sol -- work")
        self.assertNotIn("budget", native)
        self.assertIsNone(o.effective_budget(native))

        # Exact boundary at 0.50 USD pauses.
        with patch.object(p, "_key_observation", return_value=key_obs("10", "5")), \
                patch.object(p, "_credits_observation", return_value=credits_obs("0.50")), \
                self.assertRaises(p.Failure) as err:
            p.check_budget(paid["budget"])
        self.assertEqual(err.exception.code, "budget_pause")
        self.assertEqual(err.exception.detail["reason"], "reserve_reached")
        self.assertEqual(err.exception.detail["source"], "account_balance")
        self.assertEqual(err.exception.detail["remaining_usd"], "0.50")
        self.assertEqual(err.exception.detail["reserve_usd"], "0.50")

    def test_legacy_openrouter_state_without_budget_uses_050_on_run_and_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "a.txt").write_text("base", encoding="utf-8")
            with patch.dict(os.environ, {p.KEY: API_KEY, p.MANAGEMENT_KEY: MGMT_KEY}), \
                    patch.object(p, "probe_mxc", return_value={"status": "passed"}), \
                    patch.object(p, "key_usage", return_value=None):
                init = o.handle(root, "init", data={
                    "command": f"$orchestrator provider=openrouter model={MODEL} -- edit",
                    "stages": [{"tasks": ["one"], "scope": ["a.txt"]}, {"tasks": ["two"], "scope": ["a.txt"]}],
                })
                ident = init["id"]
                run_dir = root / ws.STATE / "runs" / ident
                state = json.loads((run_dir / "state.json").read_bytes())
                state.pop("budget", None)
                ws.save(run_dir / "state.json", state)
                plan_path = root / init["plan"]
                plan_path.write_bytes(o.markdown(state))
                self.assertNotIn(b"OpenRouter reserve:", plan_path.read_bytes())

                # status exposes effective default reserve without mutating plan.
                status = o.handle(root, "status", ident)
                self.assertEqual(status["budget"]["reserve_usd"], "0.50")

                # run enforces 0.50 default reserve and pauses cleanly without plan_changed.
                with patch.object(p, "_key_observation", return_value=key_obs("10", "5")), \
                        patch.object(p, "_credits_observation", return_value=credits_obs("0.50")):
                    paused = o.handle(root, "run", ident)
                self.assertEqual(paused["status"], "paused_budget")
                self.assertEqual(paused["budget_pause"]["reserve_usd"], "0.50")
                self.assertEqual(paused["budget_pause"]["source"], "account_balance")

                # resume rechecks with the same 0.50 default reserve.
                def fake_run(work, prompt, model, effort, stats, unchanged, *args, **kwargs):
                    self.assertEqual(kwargs["budget"]["reserve_usd"], "0.50")
                    (work / "a.txt").write_text("after", encoding="utf-8")
                    (work / o.PROGRESS).write_text("- [x] T1. one\n", encoding="utf-8")
                    stats["launches"] = 1
                    return {"status": "done", "done": [1], "summary": "ok", "build": "skipped", "tests": "skipped"}

                with patch.object(p, "_key_observation", return_value=key_obs("10", "5")), \
                        patch.object(p, "_credits_observation", return_value=credits_obs("5.00")), \
                        patch.object(p, "run", side_effect=fake_run):
                    resumed = o.handle(root, "resume", ident)
                self.assertEqual(resumed["status"], "review")

    def test_free_and_openai_run_without_balance_checks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            (root / "a.txt").write_text("base", encoding="utf-8")
            with patch.dict(os.environ, {p.KEY: API_KEY}), \
                    patch.object(p, "probe_mxc", return_value={"status": "passed"}), \
                    patch.object(p, "key_usage", return_value=None), \
                    patch.object(p, "_key_observation", side_effect=AssertionError("unexpected /key")), \
                    patch.object(p, "_credits_observation", side_effect=AssertionError("unexpected /credits")):
                free_id = o.handle(root, "init", data={
                    "command": f"$orchestrator provider=openrouter model={MODEL}:free -- edit",
                    "scope": ["a.txt"],
                })["id"]
                def fake_free(work, prompt, model, effort, stats, unchanged, *args, **kwargs):
                    self.assertIsNone(kwargs.get("budget"))
                    (work / "a.txt").write_text("after", encoding="utf-8")
                    (work / o.PROGRESS).write_text("- [x] T1. edit\n", encoding="utf-8")
                    stats["launches"] = 1
                    return {"status": "done", "done": [1], "summary": "ok", "build": "skipped", "tests": "skipped"}
                with patch.object(p, "run", side_effect=fake_free):
                    self.assertEqual(o.handle(root, "run", free_id)["status"], "review")

                native_id = o.handle(root, "init", data={
                    "command": "$orchestrator model=sol -- inspect",
                    "scope": [],
                    "readonly": True,
                })["id"]
                self.assertIn("message", o.handle(root, "run", native_id))


if __name__ == "__main__":
    unittest.main(verbosity=2)
