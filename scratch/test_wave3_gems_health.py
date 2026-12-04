#!/usr/bin/env python3
"""Automated tests for Wave 3 (Gems Lifecycle, Health Metrics, Structured Verdict & Context Packet)."""

import asyncio
import json
import os
import sys
import tempfile
import types

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import aiohttp  # noqa: E402
import bridge  # noqa: E402
from core import db, security  # noqa: E402

TEST_PORT = 18769
BASE_URL = f"http://127.0.0.1:{TEST_PORT}"
WS_URL = f"ws://127.0.0.1:{TEST_PORT}/ws/extension"


async def run_tests():
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_db = os.path.join(tmpdir, "test_wave3.db")
        tmp_token_file = os.path.join(tmpdir, ".bridge_token")

        orig_db_path = db.DB_PATH
        orig_token_file = security.TOKEN_FILE
        orig_backoff = list(bridge.BACKOFF_SECONDS)
        orig_jitter = bridge.DISPATCH_JITTER_RANGE

        db.DB_PATH = tmp_db
        security.TOKEN_FILE = tmp_token_file
        bridge.BACKOFF_SECONDS = [0.05, 0.1]
        bridge.DISPATCH_JITTER_RANGE = (0.01, 0.02)

        # Provide temporary mock modules ONLY if Subagent 1's modules aren't on disk yet
        inserted_mocks = []
        try:
            try:
                from core import debate_engine as _de  # noqa: F401
            except ImportError:
                mock_de = types.ModuleType("core.debate_engine")

                def _mock_parse(text: str) -> dict:
                    if "## VERDICT: REVISE" in (text or ""):
                        return {
                            "verdict": "REVISE",
                            "issues": [{"severity": "high", "ref": "Edor.md", "description": "Sai tuổi nhân vật"}],
                            "proposed_changes": ["Sửa thành 18 tuổi"],
                            "open_questions": [],
                            "has_valid_structure": True,
                        }
                    return {"verdict": None, "issues": [], "proposed_changes": [], "open_questions": [], "has_valid_structure": False}

                mock_de.parse_structured_output = _mock_parse
                sys.modules["core.debate_engine"] = mock_de
                inserted_mocks.append("core.debate_engine")

            try:
                from core import context_builder as _cb  # noqa: F401
            except ImportError:
                mock_cb = types.ModuleType("core.context_builder")

                def _mock_build(role: str, prompt: str, loaded_hashes: dict = None, max_chars: int = 24000) -> dict:
                    return {
                        "packet_text": "[CANON CONTEXT]\nEdor là thợ rèn.",
                        "files_used": ["Edor.md"],
                        "skipped_cached": [],
                        "new_hashes": {"Edor.md": "abc123"},
                        "warnings": [],
                    }

                mock_cb.build_context_packet = _mock_build
                sys.modules["core.context_builder"] = mock_cb
                inserted_mocks.append("core.context_builder")

            tok = security.ensure_token()
            db.init_db()

            # 1. Test db.get_tab_state & db.reset_tab_state
            assert db.get_tab_state("world_architect") is None
            db.update_tab_state(
                role="world_architect",
                chat_url="https://gemini.google.com/gem/sample-world-gem/chat123",
                turn_count=5,
                loaded_files_json=json.dumps({"Edor.md": "hash1"}),
            )
            st = db.get_tab_state("world_architect")
            assert st is not None
            assert st["chat_url"] == "https://gemini.google.com/gem/sample-world-gem/chat123"
            assert st["turn_count"] == 5
            assert st["loaded_files"] == {"Edor.md": "hash1"}

            # 2. Test resolve_agent_target Gem-first lifecycle & auto-reset at >= 18 turns
            agents = bridge.load_agents()
            gem_url = agents["world_architect"]["gem_url"]
            legacy_url = agents["world_architect"]["url"]

            # turn_count=5 (<18) -> reuses existing chat_url
            t_url, _ = bridge.resolve_agent_target("world_architect")
            assert t_url == "https://gemini.google.com/gem/sample-world-gem/chat123", t_url

            # use_gem_lifecycle=False -> legacy url
            t_legacy, _ = bridge.resolve_agent_target("world_architect", use_gem_lifecycle=False)
            assert t_legacy == legacy_url, t_legacy

            # Fresh role -> gem_url
            t_fresh, _ = bridge.resolve_agent_target("power_arbiter")
            assert t_fresh == agents["power_arbiter"]["gem_url"], t_fresh

            # turn_count=18 -> auto-resets tab_state, logs message, returns gem_url
            db.update_tab_state(role="world_architect", turn_count=18)
            t_reset, _ = bridge.resolve_agent_target("world_architect")
            assert t_reset == gem_url, t_reset
            st_after = db.get_tab_state("world_architect")
            assert st_after["chat_url"] is None
            assert st_after["turn_count"] == 0
            assert st_after["loaded_files"] == {}
            dash = db.get_dashboard_data()
            assert any("Tự động reset chat mới từ Gem (đạt ngưỡng 18 lượt)" in lg["note"] for lg in dash["logs"])

            # Test reset_tab_state("all")
            db.update_tab_state(role="world_architect", chat_url="https://gemini.google.com/gem/x/1", turn_count=3)
            db.update_tab_state(role="power_arbiter", chat_url="https://gemini.google.com/gem/y/2", turn_count=4)
            db.reset_tab_state("all")
            assert db.get_tab_state("world_architect")["turn_count"] == 0
            assert db.get_tab_state("world_architect")["chat_url"] is None
            assert db.get_tab_state("power_arbiter")["turn_count"] == 0
            assert db.get_tab_state("power_arbiter")["chat_url"] is None

            # 3. Test db.get_health_metrics
            j1 = db.create_job(role="qc1_logic", prompt="p1", attempt=1)
            db.mark_job_sent(j1, 1)
            db.complete_job(
                j1, 1, ok=True, response_md="ok1",
                selector_fallback_used="fallback_btn_v2",
                verdict="PASS", issues_json="[]",
            )
            j2 = db.create_job(role="qc1_logic", prompt="p2", attempt=2)
            db.mark_job_sent(j2, 2)
            db.complete_job(j2, 2, ok=False, error="stream_stalled")

            hm = db.get_health_metrics()
            assert "per_role" in hm and "top_errors" in hm and "recent_fallbacks" in hm
            qc1 = hm["per_role"]["qc1_logic"]
            assert qc1["total_jobs"] == 2
            assert qc1["done_jobs"] == 1
            assert qc1["failed_jobs"] == 1
            assert qc1["success_rate_pct"] == 50.0
            assert qc1["total_retries"] == 1
            assert qc1["fallback_count"] == 1
            assert isinstance(qc1["avg_latency_sec"], float)
            assert isinstance(qc1["p95_latency_sec"], float)
            assert hm["top_errors"] == [{"error": "stream_stalled", "count": 1}]
            assert len(hm["recent_fallbacks"]) == 1
            assert hm["recent_fallbacks"][0]["selector_fallback_used"] == "fallback_btn_v2"

            # 4. Start aiohttp app and test HTTP endpoints + WS structured verdict & tab_state update
            app = bridge.create_app(host="127.0.0.1", port=TEST_PORT)
            runner = aiohttp.web.AppRunner(app)
            await runner.setup()
            site = aiohttp.web.TCPSite(runner, "127.0.0.1", TEST_PORT)
            await site.start()

            try:
                jar = aiohttp.CookieJar(unsafe=True)
                async with aiohttp.ClientSession(cookie_jar=jar) as session:
                    # Cookie login
                    async with session.get(f"{BASE_URL}/?token={tok}", allow_redirects=False) as resp:
                        assert resp.status == 302

                    async with session.ws_connect(f"{WS_URL}?token={tok}") as ws:
                        structured_md = (
                            "## VERDICT: REVISE\n"
                            "## ISSUES\n"
                            "- [high] [ref: Edor.md] Sai tuổi nhân vật\n"
                            "## PROPOSED_CHANGES\n"
                            "- Sửa thành 18 tuổi\n"
                        )

                        async def ws_worker():
                            msg = await ws.receive_json(timeout=5)
                            t = msg["task"]
                            assert t["targetUrl"] == agents["qc2_stylist"]["gem_url"], t
                            await ws.send_json({
                                "type": "result",
                                "id": t["id"],
                                "attempt": t["attempt"],
                                "ok": True,
                                "answer": structured_md,
                                "url": "https://gemini.google.com/gem/sample-style-gem/conv999",
                            })

                        worker = asyncio.create_task(ws_worker())
                        async with session.post(
                            f"{BASE_URL}/api/task",
                            headers={"X-Bridge-Token": tok},
                            json={
                                "action": "ASK",
                                "agentKey": "qc2_stylist",
                                "prompt": "Review chương 1",
                                "loadedFilesJson": json.dumps({"Edor.md": "abc123"}),
                            },
                        ) as resp:
                            assert resp.status == 200
                            res = await resp.json()
                            assert res["ok"] is True
                            assert res.get("verdict") == "REVISE", res
                        await worker

                        # Verify DB persisted verdict, parsed issues in get_dashboard_data, and tab_state
                        dash = db.get_dashboard_data()
                        qc2_msgs = [m for m in dash["messages"] if m["agent"] == "qc2_stylist"]
                        assert len(qc2_msgs) == 1
                        assert qc2_msgs[0]["verdict"] == "REVISE"
                        assert isinstance(qc2_msgs[0]["issues"], list) and len(qc2_msgs[0]["issues"]) == 1
                        assert qc2_msgs[0]["issues"][0]["severity"] == "high"
                        assert qc2_msgs[0]["issues"][0]["ref"] == "Edor.md"
                        assert "Sai tuổi nhân vật" in (qc2_msgs[0]["issues"][0].get("text") or qc2_msgs[0]["issues"][0].get("description") or "")

                        qc2_tab = db.get_tab_state("qc2_stylist")
                        assert qc2_tab["chat_url"] == "https://gemini.google.com/gem/sample-style-gem/conv999"
                        assert qc2_tab["turn_count"] == 1
                        assert qc2_tab["loaded_files"] == {"Edor.md": "abc123"}

                        # Subsequent resolve_agent_target reuses the created Gem conversation URL
                        next_url, _ = bridge.resolve_agent_target("qc2_stylist")
                        assert next_url == "https://gemini.google.com/gem/sample-style-gem/conv999"

                        # GET /api/health-metrics via cookie auth
                        async with session.get(f"{BASE_URL}/api/health-metrics") as resp:
                            assert resp.status == 200
                            hm_resp = await resp.json()
                            assert hm_resp["ok"] is True
                            assert hm_resp["max_turns_per_chat"] == 18
                            assert hm_resp["metrics"]["per_role"]["qc2_stylist"]["turn_count"] == 1

                        # POST /api/reset-chat (missing role -> 400)
                        async with session.post(f"{BASE_URL}/api/reset-chat", json={}) as resp:
                            assert resp.status == 400

                        # POST /api/reset-chat (cookie auth)
                        async with session.post(
                            f"{BASE_URL}/api/reset-chat",
                            json={"role": "qc2_stylist"},
                        ) as resp:
                            assert resp.status == 200
                            rc_resp = await resp.json()
                            assert rc_resp == {"ok": True, "role": "qc2_stylist"}

                        qc2_tab_reset = db.get_tab_state("qc2_stylist")
                        assert qc2_tab_reset["chat_url"] is None
                        assert qc2_tab_reset["turn_count"] == 0

                        # Test ask_one with_canon=True (mocking context_builder.build_context_packet & call_bridge deterministically)
                        from core import context_builder as real_cb
                        orig_build_pkt = real_cb.build_context_packet
                        captured_payloads = []
                        orig_call_bridge = bridge.call_bridge

                        def fake_build_pkt(role, prompt, loaded_hashes=None, max_chars=24000):
                            return {
                                "packet_text": "[CANON: Edor.md]\nEdor là thợ rèn.",
                                "files_used": ["Edor.md"],
                                "skipped_cached": [],
                                "new_hashes": {"Edor.md": "abc123"},
                                "warnings": [],
                            }

                        def fake_call_bridge(payload, timeout=325):
                            captured_payloads.append(payload)
                            return {"ok": True, "answer": "ok"}

                        real_cb.build_context_packet = fake_build_pkt
                        bridge.call_bridge = fake_call_bridge
                        try:
                            bridge.ask_one("world_architect", "Kiểm tra Edor", with_canon=True)
                            assert len(captured_payloads) == 1
                            p = captured_payloads[0]
                            assert "[CANON: Edor.md]" in p["prompt"]
                            assert "Kiểm tra Edor" in p["prompt"]
                            assert json.loads(p["loadedFilesJson"]) == {"Edor.md": "abc123"}
                        finally:
                            real_cb.build_context_packet = orig_build_pkt
                            bridge.call_bridge = orig_call_bridge

                print("ALL_WAVE3_TESTS_PASSED")
            finally:
                await runner.cleanup()
        finally:
            for mod_name in inserted_mocks:
                sys.modules.pop(mod_name, None)
            db.DB_PATH = orig_db_path
            security.TOKEN_FILE = orig_token_file
            bridge.BACKOFF_SECONDS = orig_backoff
            bridge.DISPATCH_JITTER_RANGE = orig_jitter


if __name__ == "__main__":
    asyncio.run(run_tests())
