"""Offline budget guard tests: real loopback relay and subprocess; no upstream traffic."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import http.client
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/orchestrator/scripts"))
import provider as p


KEY = "test-dummy-budget-key"
MODEL = "fixture/model"
CFG = dict(reserve_usd="1.00", poll_seconds=60, grace_seconds=0)


def reading(value):
    return SimpleNamespace(limit_remaining=Decimal(value) if value is not None else None,
                           limit=Decimal("1000") if value is not None else None), None


def post(server, env, body=None):
    with p.closing(http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)) as client:
        client.request("POST", "/v1/responses", json.dumps(body or {"model": MODEL}),
                       {"Authorization": "Bearer " + env[p.KEY]})
        response = client.getresponse()
        return response.status, response.read()


def credits_reading(value="100"):
    return SimpleNamespace(total_credits=Decimal(value), total_usage=Decimal("0"),
                           balance=Decimal(value)), None, True


def fake_connection(status=200, body=b""):
    conn = Mock()
    conn.getresponse.return_value.status = status
    conn.getresponse.return_value.getheader.return_value = None
    conn.getresponse.return_value.read.return_value = body
    conn.getresponse.return_value.readline.side_effect = [
        b'data: {"type":"response.completed","response":{}}\n', b'']
    return conn


class BudgetTransport(unittest.TestCase):
    def test_preflight_validates_options_and_terminal_conditions(self):
        for bad in (dict(reserve_usd=True), dict(reserve_usd="NaN"), dict(reserve_usd="0"),
                    dict(CFG, poll_seconds=0), dict(CFG, grace_seconds=61)):
            with self.subTest(bad=bad), self.assertRaisesRegex(p.Failure, 'invalid_budget'):
                p.check_budget(bad)
        for value, credits, reason in (
                (reading("0"), credits_reading("100"), "reserve_reached"),
                (reading("1"), credits_reading("100"), "reserve_reached"),
                (reading(None), (None, "access_denied", False), "no_key_limit"),
                ((None, "access_denied"), credits_reading("100"), "access_denied"),
                ((None, "timeout"), credits_reading("100"), "timeout")):
            with self.subTest(reason=reason), patch.object(p, "_key_observation", return_value=value), \
                    patch.object(p, "_credits_observation", return_value=credits), \
                    self.assertRaises(p.Failure) as raised:
                p.check_budget(CFG)
            self.assertEqual((raised.exception.code, raised.exception.detail["reason"]),
                             ("budget_pause", reason))
        with patch.object(p, "_key_observation", return_value=reading("1.00001")), \
                patch.object(p, "_credits_observation", return_value=credits_reading("100")):
            self.assertIsNone(p.check_budget(CFG))

    def test_bounded_observation_abandons_late_reader(self):
        waiting = threading.Event()
        guard = p.BudgetGuard(CFG)
        guard.observation_timeout = .01
        def delayed(timeout=10):
            waiting.wait(5)
            return reading("9")
        try:
            with patch.object(p, "_key_observation", side_effect=delayed), \
                    patch.object(p, "_credits_observation", return_value=credits_reading("100")), \
                    self.assertRaises(p.Failure) as error:
                guard.check(retry=True)
            self.assertEqual(error.exception.detail["reason"], "observation_timeout")
            self.assertTrue(guard.paused.is_set())
        finally:
            waiting.set()
            guard.stop()

    def test_numeric_loopback_relay_does_not_reverse_resolve_its_bind_address(self):
        env = {}
        conn = fake_connection()
        info = dict(model=MODEL, endpoint="test/x", provider_name="Test")
        with patch.dict(os.environ, {p.KEY: KEY}), patch.object(p, "upstream", return_value=conn), \
                patch.object(p.socket, "gethostbyaddr", side_effect=AssertionError("unexpected reverse DNS")) as lookup, \
                p.route(info, env, {}, time.monotonic() + 15) as (url, server):
            self.assertEqual(server.socket.getsockname(), ("127.0.0.1", server.server_port))
            self.assertEqual(server.server_name, "127.0.0.1")
            self.assertEqual(url, f"http://127.0.0.1:{server.server_port}/v1")
            self.assertEqual(post(server, env)[0], 200)
            lookup.assert_not_called()
            conn.request.assert_called_once()

    def test_paid_boundary_rechecks_serially_and_latches_until_explicit_retry(self):
        guard, env, row = p.BudgetGuard(CFG), {}, {}
        upstream = fake_connection()
        with patch.dict(os.environ, {p.KEY:KEY}), patch.object(p, "upstream", return_value=upstream), \
             patch.object(p, "_key_observation", side_effect=[reading("5"), reading("1")]) as check, \
             patch.object(p, "_credits_observation", return_value=credits_reading("100")), \
             p.route(dict(model=MODEL), env, row, time.monotonic()+15, guard) as (_, server):
            self.assertNotEqual(env[p.KEY], KEY)
            self.assertEqual(post(server,env,{"model":MODEL,"provider":{"only":["other"]}})[0], 200)
            self.assertNotIn("provider", json.loads(upstream.request.call_args.args[2]))
            self.assertEqual(upstream.request.call_args.args[3]["Authorization"], "Bearer " + KEY)
            self.assertEqual(post(server,env)[0], 402)
            self.assertEqual(post(server,env)[0], 402)
            self.assertEqual(check.call_count, 2)
            upstream.request.assert_called_once()
            self.assertEqual(row["requests_started"], 1)
            self.assertEqual(row["responses_completed"], 1)
            self.assertEqual(guard.detail["remaining_usd"], "1")
            self.assertNotIn(KEY,str(guard.detail)+str(row))

    def test_transient_observation_blocks_post_until_success_or_pause(self):
        for second, expected in ((reading("9"),200), ((None,"network_error"),402)):
            with self.subTest(expected=expected):
                guard, env, row = p.BudgetGuard(CFG), {}, {}
                guard.retry_wait = 0
                conn = fake_connection()
                with patch.dict(os.environ, {p.KEY:KEY}), patch.object(p, "upstream",return_value=conn), \
                     patch.object(p, "_key_observation",side_effect=[(None,"timeout"), second]) as check, \
                     patch.object(p, "_credits_observation", return_value=credits_reading("100")), \
                     p.route(dict(model=MODEL,endpoint="test/x",provider_name="Test"),env,row,
                             time.monotonic()+15,guard) as (_,server):
                    self.assertEqual(post(server,env)[0],expected)
                    self.assertEqual(check.call_count,2)
                    self.assertEqual(conn.request.call_count,int(expected==200))
                    if expected==200:
                        self.assertEqual(json.loads(conn.request.call_args.args[2])["provider"]["only"],["test/x"])

    def test_upstream_payment_failure_blocks_subsequent_paid_requests(self):
        guard, env = p.BudgetGuard(CFG), {}
        conn = fake_connection(402)
        with patch.dict(os.environ,{p.KEY:KEY}), patch.object(p,"upstream",return_value=conn), \
             patch.object(p,"_key_observation",return_value=reading("9")), \
             patch.object(p, "_credits_observation", return_value=credits_reading("100")), \
             p.route(dict(model=MODEL), env, {}, time.monotonic()+15,guard) as (_,server):
            self.assertEqual(post(server,env)[0],402)
            self.assertEqual(guard.detail["reason"],"provider_payment_required")
            self.assertEqual(post(server,env)[0],402)
            self.assertEqual(conn.request.call_count,1)

    def test_payment_pause_during_observation_prevents_dispatch(self):
        guard, conn = p.BudgetGuard(CFG), fake_connection()
        reading_started, release = threading.Event(), threading.Event()

        def read(timeout=10):
            reading_started.set()
            release.wait(5)
            return reading("9")

        with patch.object(p, "_key_observation", side_effect=read), \
                patch.object(p, "_credits_observation", return_value=credits_reading("100")), \
                ThreadPoolExecutor(2) as pool:
            sending = pool.submit(guard.send, conn, b"{}", {}, p.RelayMetrics({}, None), time.monotonic()+15)
            try:
                self.assertTrue(reading_started.wait(3))
                pool.submit(guard.trip, "provider_payment_required").result(timeout=3)
            finally:
                release.set()
            with self.assertRaises(p.Failure) as raised:
                sending.result(timeout=3)
            self.assertEqual(raised.exception.detail["reason"], "provider_payment_required")
            conn.request.assert_not_called()

    def test_payment_pause_orders_with_write_without_blocking_shutdown(self):
        guard, conn, row = p.BudgetGuard(CFG), fake_connection(), {}
        writing, release, ordered = threading.Event(), threading.Event(), threading.Event()

        class ObservedGate:
            # Signal on contested entry, not after an arbitrary scheduling delay.
            lock = threading.Lock()
            def __enter__(self):
                if not self.lock.acquire(False):
                    ordered.set()
                    self.lock.acquire()
            def __exit__(self, *_):
                self.lock.release()

        def write(*_):
            writing.set()
            self.assertTrue(release.wait(5), "stop() could not interrupt the active write")
            self.assertFalse(guard.paused.is_set(), "terminal pause latched before dispatch finished")

        def payment():
            guard.trip("provider_payment_required")
            ordered.set()  # also detect a latch that incorrectly skipped the gate

        guard.dispatch = ObservedGate()
        conn.request.side_effect = write
        conn.sock.shutdown.side_effect = lambda _: release.set()
        metrics, deadline = p.RelayMetrics(row, None), time.monotonic()+15
        with patch.object(p, "_key_observation", return_value=reading("9")), \
                patch.object(p, "_credits_observation", return_value=credits_reading("100")), \
                ThreadPoolExecutor(2) as pool:
            sending = pool.submit(guard.send, conn, b"{}", {}, metrics, deadline)
            try:
                self.assertTrue(writing.wait(3))
                tripping = pool.submit(payment)
                self.assertTrue(ordered.wait(3))
                self.assertFalse(guard.paused.is_set())
                guard.stop()  # socket cancellation remains independent of the dispatch gate
                self.assertEqual(sending.result(timeout=3), 1)
                tripping.result(timeout=3)
            finally:
                release.set()
            self.assertEqual(guard.detail["reason"], "provider_payment_required")
            later = fake_connection()
            with self.assertRaises(p.Failure) as raised:
                guard.send(later, b"{}", {}, metrics, deadline)
            self.assertEqual(raised.exception.code, "budget_pause")
            later.request.assert_not_called()
            self.assertEqual(row["requests_started"], 1)

    def test_active_poll_pauses_and_settles_inflight_request(self):
        # Start the real watcher only once the real POST handler reaches the
        # upstream response. The gate's admission read must happen first.
        row, observations = {}, []
        guard = p.BudgetGuard(dict(CFG, poll_seconds=1), row)
        metrics = p.RelayMetrics(row, None)
        conn = fake_connection()
        conn.sock = None
        server = SimpleNamespace(authorization=b"Bearer local-fixture", model=MODEL, endpoint=None,
                                 mismatch=False, budget_guard=guard, deadline=time.monotonic() + 15,
                                 stats=row, metrics=metrics, network_error=None)

        def request():
            body = json.dumps({"model": MODEL}).encode()
            return SimpleNamespace(server=server, connection=Mock(), path="/v1/responses", rfile=BytesIO(body),
                                   headers={"Authorization": "Bearer local-fixture", "Content-Length": str(len(body))},
                                   send_response=Mock(), send_error=Mock(), send_header=Mock(),
                                   end_headers=Mock(), wfile=BytesIO())

        in_response = threading.Event()

        def read_balance(timeout=10):
            value = "0" if in_response.is_set() else "9"
            observations.append(value)
            return reading(value)

        with patch.dict(os.environ, {p.KEY: KEY}), patch.object(p, "upstream", new=lambda _: conn), \
                patch.object(p, "_key_observation", new=read_balance), \
                patch.object(p, "_credits_observation", return_value=credits_reading("100")), \
                ThreadPoolExecutor(1) as pool:
            def response():
                self.assertEqual(observations, ["9"], "admission must have read the balance once")
                self.assertEqual(metrics.active[1]["phase"], "headers")
                self.assertFalse(guard.paused.is_set())
                in_response.set()
                pool.submit(guard.watch).result(timeout=4)
                self.assertEqual(observations, ["9", "0"], "exactly one in-flight poll must see the lower balance")
                self.assertTrue(guard.paused.is_set())
                self.assertEqual(guard.detail["reason"], "reserve_reached")
                later = request()
                p.RoutedResponses.do_POST(later)
                later.send_error.assert_called_once_with(402, "Request not forwarded")
                conn.request.assert_called_once()
                self.assertEqual(observations, ["9", "0"], "denied POST must not trigger another balance lookup")
                return SimpleNamespace(status=200, getheader=lambda *_: None, readline=lambda *_: b"")

            conn.getresponse.side_effect = response
            first = request()
            try:
                p.RoutedResponses.do_POST(first)
                self.assertTrue(in_response.is_set(),
                                f"initial POST did not reach upstream: rejected={first.send_error.call_args}, "
                                f"observations={observations}, pause={guard.detail}, relay={server.network_error}")
                first.send_response.assert_called_once_with(200)
            finally:
                guard.stop()
                metrics.close("budget_pause")
        self.assertEqual(row["requests_started"], 1)
        self.assertEqual(row["responses_interrupted"], 1)

    def test_real_sleeping_child_cancelled_with_checkpoint_grace(self):
        row = {}
        guard = p.BudgetGuard(dict(CFG,grace_seconds=1), row)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp)
            marker = path / "checkpoint"
            code = ("import pathlib,time; p=pathlib.Path('checkpoint'); "
                    "p.write_text('started'); time.sleep(.45); p.write_text('saved'); time.sleep(20)")
            def trip():
                deadline = time.monotonic()+5
                while not marker.exists() and time.monotonic()<deadline:
                    time.sleep(.01)
                guard.trip("reserve_reached",Decimal(1))
            monitor=threading.Thread(target=trip,daemon=True)
            monitor.start()
            with self.assertRaises(p.Failure) as error:
                p.process([sys.executable,"-c",code], "", path, p.isolated_env(path,with_key=False),
                          12,row,budget_guard=guard)
            monitor.join(5)
            self.assertEqual(error.exception.code,"budget_pause")
            self.assertLess(time.monotonic()-guard.pause_at,9)
            self.assertEqual(marker.read_text(),"saved")
            self.assertIn("budget_checkpoint_requested_at",row)

    def test_guarded_run_declines_before_cli_or_catalog_unlike_direct_mode(self):
        with patch.dict(os.environ,{p.KEY:KEY}), patch.object(p,"_key_observation",return_value=reading("0")), \
             patch.object(p, "_credits_observation", return_value=credits_reading("100")), \
             patch.object(p,"catalog") as catalog, patch.object(p,"process") as cli, self.assertRaises(p.Failure) as err:
            p.run(Path.cwd(),"task",MODEL,None,dict(launches=0,retries=0),lambda:True,budget=CFG)
        self.assertEqual(err.exception.code,"budget_pause")
        catalog.assert_not_called()
        cli.assert_not_called()
        env = {p.KEY: KEY}
        with patch.dict(os.environ, {p.KEY: KEY}), \
                p.route(dict(model=MODEL), env, {}, time.monotonic() + 1) as (url, relay):
            self.assertTrue(url.startswith("http://127.0.0.1:"))
            self.assertIsNotNone(relay)
            self.assertNotEqual(env[p.KEY], KEY)


if __name__ == "__main__":
    unittest.main()