#!/usr/bin/env python3
"""Automated integration tests for Wave 2 Bridge Server on temporary port 18768."""

import asyncio
import json
import os
import sys
import tempfile
import time

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import aiohttp  # noqa: E402
import bridge  # noqa: E402
from core import db, security  # noqa: E402

TEST_PORT = 18768
BASE_URL = f"http://127.0.0.1:{TEST_PORT}"
WS_URL = f"ws://127.0.0.1:{TEST_PORT}/ws/extension"


async def run_tests():
    # Isolate DB & token in a temp directory so production DB is untouched
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_db = os.path.join(tmpdir, "test_team_agent.db")
        tmp_token_file = os.path.join(tmpdir, ".bridge_token")

        orig_db_path = db.DB_PATH
        orig_token_file = security.TOKEN_FILE
        orig_backoff = list(bridge.BACKOFF_SECONDS)
        orig_jitter = bridge.DISPATCH_JITTER_RANGE

        db.DB_PATH = tmp_db
        security.TOKEN_FILE = tmp_token_file
        bridge.BACKOFF_SECONDS = [0.1, 0.2]
        bridge.DISPATCH_JITTER_RANGE = (0.05, 0.08)

        try:
            tok = security.ensure_token()
            db.init_db()

            app = bridge.create_app(host="127.0.0.1", port=TEST_PORT)
            runner = aiohttp.web.AppRunner(app)
            await runner.setup()
            site = aiohttp.web.TCPSite(runner, "127.0.0.1", TEST_PORT)
            await site.start()

            try:
                jar = aiohttp.CookieJar(unsafe=True)
                async with aiohttp.ClientSession(cookie_jar=jar) as session:
                    # 1. Cookie login via GET /?token=...
                    async with session.get(
                        f"{BASE_URL}/?token={tok}", allow_redirects=False
                    ) as resp:
                        assert resp.status == 302, f"Expected 302, got {resp.status}"
                        set_cookie = resp.headers.get("Set-Cookie", "")
                        assert "bridge_token=" in set_cookie and "HttpOnly" in set_cookie and "SameSite=Strict" in set_cookie, set_cookie

                    # Verify unauthorized WS is rejected with 403 (using a clean session without cookies)
                    async with aiohttp.ClientSession() as clean_sess:
                        try:
                            async with clean_sess.ws_connect(f"{WS_URL}?token=wrong"):
                                raise AssertionError("Expected WS 403 for wrong token")
                        except aiohttp.WSServerHandshakeError as e:
                            assert e.status == 403, f"Expected 403, got {e.status}"

                    # 2. WebSocket connect + ping/pong
                    async with session.ws_connect(f"{WS_URL}?token={tok}") as ws:
                        await ws.send_json({"type": "ping", "ts": 123456})
                        pong = await ws.receive_json(timeout=3)
                        assert pong == {"type": "pong", "ts": 123456}, f"Unexpected pong: {pong}"

                        # Verify /health and /api/dashboard report ws_connected=True
                        async with session.get(
                            f"{BASE_URL}/health", headers={"X-Bridge-Token": tok}
                        ) as resp:
                            assert resp.status == 200
                            h = await resp.json()
                            assert h["ws_connected"] is True
                            assert h["queue_paused"] is False
                            assert h["pause_reason"] is None

                        async with session.get(
                            f"{BASE_URL}/api/dashboard", headers={"X-Bridge-Token": tok}
                        ) as resp:
                            assert resp.status == 200
                            d = await resp.json()
                            assert d["ws_connected"] is True
                            assert d["queue_paused"] is False
                            assert d["self_test_cache"] is None

                        # 3. Task push + result via WS
                        async def ws_worker_success():
                            msg = await ws.receive_json(timeout=5)
                            assert msg["type"] == "task", msg
                            t = msg["task"]
                            assert t["action"] == "ASK"
                            assert t["attempt"] == 1
                            assert t["isRetry"] is False
                            assert t["role"] == "world_architect"
                            assert t["startTimeoutMs"] == 25000
                            assert t["idleTimeoutMs"] == 25000
                            assert t["hardCapMs"] == 300000
                            assert "promptHash" in t and len(t["promptHash"]) == 40
                            await ws.send_json({
                                "type": "result",
                                "id": t["id"],
                                "attempt": t["attempt"],
                                "ok": True,
                                "answer": "Xin chào từ WS!",
                                "url": "https://gemini.google.com/app/test1",
                            })

                        worker = asyncio.create_task(ws_worker_success())
                        async with session.post(
                            f"{BASE_URL}/api/task",
                            headers={"X-Bridge-Token": tok},
                            json={"action": "ASK", "agentKey": "world_architect", "prompt": "Hello WS"},
                        ) as resp:
                            assert resp.status == 200
                            res = await resp.json()
                            assert res["ok"] is True
                            assert res["answer"] == "Xin chào từ WS!"
                        await worker

                        dash_data = db.get_dashboard_data()
                        assert len(dash_data["messages"]) == 1
                        assert dash_data["messages"][0]["answer"] == "Xin chào từ WS!"

                        # 4. Retryable error -> auto-bump attempt 1 -> 2
                        async def ws_worker_retry():
                            m1 = await ws.receive_json(timeout=5)
                            t1 = m1["task"]
                            assert t1["attempt"] == 1
                            assert t1["isRetry"] is False
                            await ws.send_json({
                                "type": "result",
                                "id": t1["id"],
                                "attempt": 1,
                                "ok": False,
                                "errorType": "stream_stalled",
                                "error": "stream_stalled",
                            })
                            m2 = await ws.receive_json(timeout=5)
                            t2 = m2["task"]
                            assert t2["id"] == t1["id"]
                            assert t2["attempt"] == 2
                            assert t2["isRetry"] is True
                            # Send stale attempt=1 first -> should be ignored
                            await ws.send_json({
                                "type": "result",
                                "id": t2["id"],
                                "attempt": 1,
                                "ok": True,
                                "answer": "STALE",
                            })
                            await ws.send_json({
                                "type": "result",
                                "id": t2["id"],
                                "attempt": 2,
                                "ok": True,
                                "answer": "Thành công ở lần 2",
                            })

                        worker = asyncio.create_task(ws_worker_retry())
                        async with session.post(
                            f"{BASE_URL}/api/task",
                            headers={"X-Bridge-Token": tok},
                            json={"action": "ASK", "agentKey": "power_arbiter", "prompt": "Test retry"},
                        ) as resp:
                            assert resp.status == 200
                            res = await resp.json()
                            assert res["ok"] is True
                            assert res["answer"] == "Thành công ở lần 2"
                        await worker

                        # 5. Fatal error (captcha) -> queue_paused=True, no retry, blocks new ASK with 503
                        async def ws_worker_captcha():
                            m = await ws.receive_json(timeout=5)
                            t = m["task"]
                            await ws.send_json({
                                "type": "result",
                                "id": t["id"],
                                "attempt": t["attempt"],
                                "ok": False,
                                "errorType": "captcha",
                                "error": "CAPTCHA detected",
                            })

                        worker = asyncio.create_task(ws_worker_captcha())
                        async with session.post(
                            f"{BASE_URL}/api/task",
                            headers={"X-Bridge-Token": tok},
                            json={"action": "ASK", "agentKey": "plot_director", "prompt": "Trigger captcha"},
                        ) as resp:
                            assert resp.status == 200
                            res = await resp.json()
                            assert res["ok"] is False
                            assert res["errorType"] == "captcha"
                        await worker

                        # Verify new ASK returns 503 queue_paused:captcha
                        async with session.post(
                            f"{BASE_URL}/api/task",
                            headers={"X-Bridge-Token": tok},
                            json={"action": "ASK", "agentKey": "qc1_logic", "prompt": "Should be blocked"},
                        ) as resp:
                            assert resp.status == 503, f"Expected 503, got {resp.status}"
                            res = await resp.json()
                            assert res == {"ok": False, "error": "queue_paused:captcha"}, res

                        # Verify /api/dashboard shows queue_paused=True
                        async with session.get(f"{BASE_URL}/api/dashboard") as resp:
                            # Using cookie set in step 1!
                            body = await resp.text()
                            assert resp.status == 200, f"Expected 200, got {resp.status}: {body}"
                            d = json.loads(body)
                            assert d["queue_paused"] is True
                            assert d["pause_reason"] == "captcha"

                        # 6. Resume queue via cookie auth (simulating Dashboard button)
                        async with session.post(f"{BASE_URL}/api/resume-queue", json={}) as resp:
                            body = await resp.text()
                            assert resp.status == 200, f"Expected 200, got {resp.status}: {body}"
                            res = json.loads(body)
                            assert res["ok"] is True
                            assert res["queue_paused"] is False

                        # 7. SELF_TEST via cookie auth + self_test_cache populated
                        async def ws_worker_selftest():
                            m = await ws.receive_json(timeout=5)
                            t = m["task"]
                            assert t["action"] == "SELF_TEST"
                            await ws.send_json({
                                "type": "result",
                                "id": t["id"],
                                "ok": True,
                                "tabs": [{"id": 1, "ok": True}],
                            })

                        worker = asyncio.create_task(ws_worker_selftest())
                        async with session.post(
                            f"{BASE_URL}/api/task",
                            json={"action": "SELF_TEST"},
                        ) as resp:
                            assert resp.status == 200
                            res = await resp.json()
                            assert res["ok"] is True
                        await worker

                        async with session.get(f"{BASE_URL}/api/dashboard") as resp:
                            assert resp.status == 200
                            d = await resp.json()
                            assert d["self_test_cache"] is not None
                            assert d["self_test_cache"]["result"]["ok"] is True

                        # 8. Dispatch jitter verification (>= 1.5s when using real range)
                        bridge.DISPATCH_JITTER_RANGE = (1.5, 1.6)
                        dispatch_times = []

                        async def ws_worker_jitter():
                            for _ in range(2):
                                m = await ws.receive_json(timeout=5)
                                dispatch_times.append(time.monotonic())
                                t = m["task"]
                                await ws.send_json({
                                    "type": "result",
                                    "id": t["id"],
                                    "attempt": t["attempt"],
                                    "ok": True,
                                    "answer": "jitter ok",
                                })

                        worker = asyncio.create_task(ws_worker_jitter())
                        r1, r2 = await asyncio.gather(
                            session.post(
                                f"{BASE_URL}/api/task",
                                headers={"X-Bridge-Token": tok},
                                json={"action": "ASK", "agentKey": "qc1_logic", "prompt": "J1"},
                            ),
                            session.post(
                                f"{BASE_URL}/api/task",
                                headers={"X-Bridge-Token": tok},
                                json={"action": "ASK", "agentKey": "qc2_stylist", "prompt": "J2"},
                            ),
                        )
                        assert r1.status == 200 and r2.status == 200
                        await worker
                        delta = dispatch_times[1] - dispatch_times[0]
                        assert delta >= 1.45, f"Expected >=1.5s jitter between dispatches, got {delta:.3f}s"

                        # 9. Direct unit check for db.bump_job_attempt
                        jid = db.create_job(role="qc1_logic", prompt="bump test")
                        assert db.mark_job_sent(jid, 1) is True
                        assert db.bump_job_attempt(jid, 2, error="network") is True
                        conn = db._connect()
                        try:
                            row = conn.execute(
                                "SELECT attempt, status, error, t_sent FROM jobs WHERE id = ?",
                                (jid,),
                            ).fetchone()
                            assert row["attempt"] == 2
                            assert row["status"] == "queued"
                            assert row["error"] == "network"
                            assert row["t_sent"] is None
                        finally:
                            conn.close()

                print("ALL_WAVE2_TESTS_PASSED")
            finally:
                await runner.cleanup()
        finally:
            db.DB_PATH = orig_db_path
            security.TOKEN_FILE = orig_token_file
            bridge.BACKOFF_SECONDS = orig_backoff
            bridge.DISPATCH_JITTER_RANGE = orig_jitter


if __name__ == "__main__":
    asyncio.run(run_tests())
