#!/usr/bin/env python3
"""
Gemini Team Agent Bridge + Live War Room Dashboard
--------------------------------------------------
- Điều khiển 5 đoạn chat Gemini Web làm Subagent chạy ngầm (tiết kiệm tối đa token).
- Giao tiếp real-time qua WebSocket (/ws/extension) với aiohttp.web + fallback HTTP polling.
- Lưu trữ bền vững bằng SQLite WAL (shared_memory/team_agent.db) & bảo vệ API bằng .bridge_token.
- Throttling (MAX_CONCURRENT_ASK=3, Dispatch Jitter 1.5-3.0s), Per-role Lock, Auto-Retry & Circuit Breaker.
"""

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import hashlib
import json
import os
import random
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

from core import db, security  # noqa: E402

HOST = "127.0.0.1"
PORT = 8765
VENV_PYTHON = os.path.join(BASE_DIR, ".venv", "bin", "python3")
AGENTS_FILE = os.path.join(BASE_DIR, "agents.json")
SHARED_DIR = os.path.join(BASE_DIR, "shared_memory")
CONSENSUS_FILE = os.path.join(SHARED_DIR, "CONSENSUS_PLAN.md")
ARCHIVES_DIR = os.path.join(SHARED_DIR, "archives")
DASHBOARD_HTML_FILE = os.path.join(BASE_DIR, "web", "dashboard.html")

MAX_CONCURRENT_ASK = 3
MAX_TURNS_PER_CHAT = 18
RETRYABLE_ERRORS = {"network", "gemini_error", "stream_stalled", "no_response_started", "tab_busy"}
FATAL_PAUSE_ERRORS = {"captcha", "rate_limit", "auth_expired"}
BACKOFF_SECONDS = [10, 30]
DISPATCH_JITTER_RANGE = (1.5, 3.0)

os.makedirs(SHARED_DIR, exist_ok=True)
os.makedirs(ARCHIVES_DIR, exist_ok=True)


def load_agents():
    if not os.path.exists(AGENTS_FILE):
        return {}
    try:
        with open(AGENTS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_agents(data):
    with open(AGENTS_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def load_dashboard_html():
    with open(DASHBOARD_HTML_FILE, "r", encoding="utf-8") as f:
        return f.read()


def _safe_parse_structured_output(answer: str):
    """Lazy-import debate_engine.parse_structured_output safely; returns (verdict, issues_json, issues_list)."""
    if not answer:
        return None, None, None
    try:
        from core import debate_engine  # noqa: PLC0415

        parsed = debate_engine.parse_structured_output(answer)
        if isinstance(parsed, dict):
            verdict = parsed.get("verdict")
            issues = parsed.get("issues")
            issues_list = issues if isinstance(issues, list) else None
            issues_json = json.dumps(issues_list, ensure_ascii=False) if issues_list is not None else None
            return verdict, issues_json, issues_list
    except Exception:
        pass
    return None, None, None


class BridgeState:
    """In-memory runtime state for the aiohttp Bridge Server."""

    def __init__(self, host=HOST, port=PORT, allowed_hosts=None, allowed_origins=None):
        self.host = host
        self.port = port
        self.allowed_hosts = allowed_hosts
        self.allowed_origins = allowed_origins

        self.active_ws = None
        self.last_ws_heartbeat_time = 0.0
        self.last_ext_poll_time = 0.0
        self.connected_tabs = {}

        self.queue_paused = False
        self.pause_reason = None
        self.self_test_cache = None

        self.ask_semaphore = asyncio.Semaphore(MAX_CONCURRENT_ASK)
        self.role_locks = {}
        self.dispatch_lock = asyncio.Lock()
        self.last_dispatch_time = 0.0

        self.pending_tasks = []
        self.poll_condition = asyncio.Condition()
        self.result_futures = {}
        self.in_flight_attempts = {}
        self.db_job_ids = set()

    def get_role_lock(self, role: str) -> asyncio.Lock:
        """Return a dedicated async serialization lock for the given role."""
        key = role or "gemini_tab"
        if key not in self.role_locks:
            self.role_locks[key] = asyncio.Lock()
        return self.role_locks[key]

    def is_ws_connected(self) -> bool:
        return bool(self.active_ws is not None and not self.active_ws.closed)

    def is_extension_connected(self) -> bool:
        if self.is_ws_connected():
            return True
        if (time.time() - self.last_ext_poll_time) < 30.0:
            return True
        return any((time.time() - v.get("last_seen", 0)) < 20.0 for v in self.connected_tabs.values())

    def active_tabs_count(self) -> int:
        return len([v for v in self.connected_tabs.values() if time.time() - v.get("last_seen", 0) < 20.0])

    async def _push_task_now(self, task: dict) -> None:
        ws = self.active_ws
        if ws is not None and not ws.closed:
            await ws.send_json({"type": "task", "task": task})
            if task.get("action") == "ASK":
                db.mark_job_sent(task["id"], task.get("attempt", 1))
        else:
            async with self.poll_condition:
                self.pending_tasks.append(task)
                self.poll_condition.notify_all()

    async def dispatch_task(self, task: dict, apply_jitter: bool = False) -> None:
        if apply_jitter:
            async with self.dispatch_lock:
                now = time.monotonic()
                if self.last_dispatch_time > 0:
                    low, high = DISPATCH_JITTER_RANGE
                    jitter = random.uniform(low, high)
                    elapsed = now - self.last_dispatch_time
                    if elapsed < jitter:
                        await asyncio.sleep(jitter - elapsed)
                await self._push_task_now(task)
                self.last_dispatch_time = time.monotonic()
        else:
            await self._push_task_now(task)

    def handle_extension_result(self, data: dict) -> tuple[int, dict]:
        """Validate attempt against SQLite/in-flight state and resolve awaiting Future."""
        task_id = data.get("id")
        if not task_id:
            return 400, {"ok": False, "error": "missing_task_id"}

        is_db_job = task_id in self.db_job_ids
        fut = self.result_futures.get(task_id)
        expected_attempt = self.in_flight_attempts.get(task_id)

        if is_db_job:
            if expected_attempt is None:
                return 200, {"ok": False, "ignored": True, "reason": "attempt_mismatch"}
            attempt = data.get("attempt") if "attempt" in data else expected_attempt
            try:
                attempt_int = int(attempt)
            except (TypeError, ValueError):
                return 200, {"ok": False, "ignored": True, "reason": "attempt_mismatch"}
            if attempt_int != expected_attempt:
                return 200, {"ok": False, "ignored": True, "reason": "attempt_mismatch"}

            err_text = data.get("error") or data.get("errorType")
            verdict = data.get("verdict")
            issues_json = data.get("issues_json")
            if bool(data.get("ok")) and data.get("answer") and verdict is None and issues_json is None:
                parsed_v, parsed_ij, _ = _safe_parse_structured_output(data.get("answer"))
                verdict = parsed_v
                issues_json = parsed_ij

            accepted = db.complete_job(
                job_id=task_id,
                attempt=attempt_int,
                ok=bool(data.get("ok")),
                response_md=data.get("answer"),
                error=err_text,
                selector_fallback_used=data.get("selector_fallback_used"),
                verdict=verdict,
                issues_json=issues_json,
            )
            if not accepted:
                return 200, {"ok": False, "ignored": True, "reason": "attempt_mismatch"}

        if fut is not None and not fut.done():
            fut.set_result(data)

        return 200, {"ok": True}


def _cors_headers(allowed_origin: str = None) -> dict:
    if not allowed_origin:
        return {}
    return {
        "Access-Control-Allow-Origin": allowed_origin,
        "Vary": "Origin",
        "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
        "Access-Control-Allow-Headers": "Content-Type, X-Bridge-Token",
    }


def _json_response(web_mod, status: int, payload: dict, allowed_origin: str = None):
    return web_mod.json_response(
        payload,
        status=status,
        headers=_cors_headers(allowed_origin),
        dumps=lambda obj: json.dumps(obj, ensure_ascii=False),
    )


def create_app(host=HOST, port=PORT, state: BridgeState = None):
    """Build and configure the aiohttp.web.Application (imports aiohttp lazily)."""
    from aiohttp import WSMsgType, web

    allowed_hosts = None
    allowed_origins = None
    if port != PORT or host != HOST:
        allowed_hosts = {f"{host}:{port}", f"localhost:{port}", f"127.0.0.1:{port}"}
        allowed_origins = {f"http://{host}:{port}", f"http://localhost:{port}", f"http://127.0.0.1:{port}"}

    if state is None:
        state = BridgeState(host=host, port=port, allowed_hosts=allowed_hosts, allowed_origins=allowed_origins)

    def _validate(request, allow_cookie: bool = False):
        return security.validate_request(
            request.headers,
            query_params=request.query,
            allow_cookie=allow_cookie,
            allowed_hosts=state.allowed_hosts,
            allowed_origins=state.allowed_origins,
        )

    async def handle_options(request):
        ok, reason, allowed_origin = security.validate_host_and_origin(
            request.headers,
            allowed_hosts=state.allowed_hosts,
            allowed_origins=state.allowed_origins,
        )
        if not ok:
            return _json_response(web, 403, {"ok": False, "error": reason})
        return _json_response(web, 200, {"ok": True}, allowed_origin=allowed_origin)

    async def handle_dashboard_page(request):
        ok, reason, _ = security.validate_host_and_origin(
            request.headers,
            allowed_hosts=state.allowed_hosts,
            allowed_origins=state.allowed_origins,
        )
        if not ok:
            return _json_response(web, 403, {"ok": False, "error": reason})

        if "token" in request.query:
            tok = (request.query.get("token") or "").strip()
            expected = security.ensure_token()
            if not tok or not secrets.compare_digest(tok, expected):
                return _json_response(web, 403, {"ok": False, "error": "invalid_token"})
            resp = web.Response(status=302, headers={"Location": "/"})
            resp.set_cookie("bridge_token", tok, httponly=True, samesite="Strict", path="/")
            return resp

        try:
            html_str = load_dashboard_html()
        except Exception as e:
            return _json_response(web, 500, {"ok": False, "error": f"Cannot load dashboard: {e}"})
        return web.Response(text=html_str, content_type="text/html", charset="utf-8")

    async def handle_api_dashboard(request):
        ok, reason, allowed_origin = _validate(request, allow_cookie=True)
        if not ok:
            return _json_response(web, 403, {"ok": False, "error": reason}, allowed_origin=allowed_origin)

        consensus_text = ""
        if os.path.exists(CONSENSUS_FILE):
            try:
                with open(CONSENSUS_FILE, "r", encoding="utf-8") as f:
                    consensus_text = f.read()
            except Exception:
                pass

        return _json_response(
            web,
            200,
            {
                "ok": True,
                "ws_connected": state.is_ws_connected(),
                "extension_connected": state.is_extension_connected(),
                "queue_paused": state.queue_paused,
                "pause_reason": state.pause_reason,
                "self_test_cache": state.self_test_cache,
                "active_tabs_count": state.active_tabs_count(),
                "agents": load_agents(),
                "feed": db.get_dashboard_data(),
                "consensus": consensus_text,
            },
            allowed_origin=allowed_origin,
        )

    async def handle_health(request):
        ok, reason, allowed_origin = _validate(request, allow_cookie=False)
        if not ok:
            return _json_response(web, 403, {"ok": False, "error": reason}, allowed_origin=allowed_origin)

        return _json_response(
            web,
            200,
            {
                "ok": True,
                "dashboard_url": f"http://{state.host}:{state.port}/",
                "ws_connected": state.is_ws_connected(),
                "extension_connected": state.is_extension_connected(),
                "queue_paused": state.queue_paused,
                "pause_reason": state.pause_reason,
                "active_tabs_count": state.active_tabs_count(),
                "last_poll_ago_sec": round(time.time() - state.last_ext_poll_time, 1) if state.last_ext_poll_time else None,
                "last_ws_heartbeat_ago_sec": (
                    round(time.time() - state.last_ws_heartbeat_time, 1) if state.last_ws_heartbeat_time else None
                ),
            },
            allowed_origin=allowed_origin,
        )

    async def handle_ws_extension(request):
        ok, reason, allowed_origin = _validate(request, allow_cookie=True)
        if not ok:
            return _json_response(web, 403, {"ok": False, "error": reason}, allowed_origin=allowed_origin)

        ws = web.WebSocketResponse(max_msg_size=16 * 1024 * 1024)
        await ws.prepare(request)

        old_ws = state.active_ws
        state.active_ws = ws
        state.last_ws_heartbeat_time = time.time()
        if old_ws is not None and old_ws is not ws and not old_ws.closed:
            try:
                await old_ws.close()
            except Exception:
                pass

        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    try:
                        payload = json.loads(msg.data)
                    except Exception:
                        continue
                    if not isinstance(payload, dict):
                        continue
                    mtype = payload.get("type")
                    if mtype == "ping":
                        state.last_ws_heartbeat_time = time.time()
                        await ws.send_json({"type": "pong", "ts": payload.get("ts")})
                    elif mtype == "result":
                        res_data = payload.get("result") if isinstance(payload.get("result"), dict) else payload
                        state.handle_extension_result(res_data)
                    elif mtype in ("pong", "heartbeat", "status"):
                        state.last_ws_heartbeat_time = time.time()
                elif msg.type == WSMsgType.ERROR:
                    break
        finally:
            if state.active_ws is ws:
                state.active_ws = None

        return ws

    async def handle_ext_poll(request):
        ok, reason, allowed_origin = _validate(request, allow_cookie=False)
        if not ok:
            return _json_response(web, 403, {"ok": False, "error": reason}, allowed_origin=allowed_origin)

        state.last_ext_poll_time = time.time()
        async with state.poll_condition:
            if not state.pending_tasks:
                try:
                    await asyncio.wait_for(state.poll_condition.wait(), timeout=15.0)
                except asyncio.TimeoutError:
                    pass
            state.last_ext_poll_time = time.time()
            task = state.pending_tasks.pop(0) if state.pending_tasks else None

        if task and task.get("action") == "ASK":
            db.mark_job_sent(task["id"], task.get("attempt", 1))
        return _json_response(web, 200, {"task": task}, allowed_origin=allowed_origin)

    async def _read_json_body(request) -> dict:
        try:
            raw = await request.text()
            return json.loads(raw) if raw.strip() else {}
        except Exception:
            return {}

    async def handle_ext_result(request):
        ok, reason, allowed_origin = _validate(request, allow_cookie=False)
        if not ok:
            return _json_response(web, 403, {"ok": False, "error": reason}, allowed_origin=allowed_origin)

        data = await _read_json_body(request)
        status_code, resp_payload = state.handle_extension_result(data)
        return _json_response(web, status_code, resp_payload, allowed_origin=allowed_origin)

    async def handle_api_note(request):
        ok, reason, allowed_origin = _validate(request, allow_cookie=False)
        if not ok:
            return _json_response(web, 403, {"ok": False, "error": reason}, allowed_origin=allowed_origin)

        data = await _read_json_body(request)
        db.add_log(
            agent=data.get("agent", "orchestrator"),
            note=data.get("note", ""),
            status=data.get("status"),
        )
        return _json_response(web, 200, {"ok": True}, allowed_origin=allowed_origin)

    async def handle_api_archive(request):
        ok, reason, allowed_origin = _validate(request, allow_cookie=True)
        if not ok:
            return _json_response(web, 403, {"ok": False, "error": reason}, allowed_origin=allowed_origin)

        res = db.archive_done_jobs(agents_info=load_agents(), archives_dir=ARCHIVES_DIR)
        return _json_response(web, 200, res, allowed_origin=allowed_origin)

    async def handle_api_resume_queue(request):
        ok, reason, allowed_origin = _validate(request, allow_cookie=True)
        if not ok:
            return _json_response(web, 403, {"ok": False, "error": reason}, allowed_origin=allowed_origin)

        state.queue_paused = False
        state.pause_reason = None
        db.add_log(
            agent="orchestrator",
            note="▶ Đã mở khóa hàng đợi (Resume Queue) — Sẵn sàng nhận tác vụ mới.",
            status="idle",
        )
        return _json_response(
            web,
            200,
            {"ok": True, "queue_paused": False, "pause_reason": None},
            allowed_origin=allowed_origin,
        )

    async def handle_api_health_metrics(request):
        ok, reason, allowed_origin = _validate(request, allow_cookie=True)
        if not ok:
            return _json_response(web, 403, {"ok": False, "error": reason}, allowed_origin=allowed_origin)

        return _json_response(
            web,
            200,
            {
                "ok": True,
                "metrics": db.get_health_metrics(),
                "self_test_cache": state.self_test_cache,
                "max_turns_per_chat": MAX_TURNS_PER_CHAT,
            },
            allowed_origin=allowed_origin,
        )

    async def handle_api_reset_chat(request):
        ok, reason, allowed_origin = _validate(request, allow_cookie=True)
        if not ok:
            return _json_response(web, 403, {"ok": False, "error": reason}, allowed_origin=allowed_origin)

        data = await _read_json_body(request)
        role = (data.get("role") or "").strip()
        if not role:
            return _json_response(web, 400, {"ok": False, "error": "missing_role"}, allowed_origin=allowed_origin)

        db.reset_tab_state(role)
        db.add_log(
            agent=role if role != "all" else "orchestrator",
            note=f"🔄 Đã reset phiên Gem cho '{role}' — Lượt tiếp theo sẽ mở chat mới từ Gem.",
            status="idle",
        )
        return _json_response(
            web,
            200,
            {"ok": True, "role": role},
            allowed_origin=allowed_origin,
        )

    async def handle_api_task(request):
        ok, reason, allowed_origin = _validate(request, allow_cookie=True)
        if not ok:
            return _json_response(web, 403, {"ok": False, "error": reason}, allowed_origin=allowed_origin)

        data = await _read_json_body(request)
        action = data.get("action", "ASK")

        # Require header/query token (not browser cookie alone) for non-SELF_TEST actions
        if action != "SELF_TEST":
            has_header_or_query = bool(
                (request.headers.get("X-Bridge-Token") or "").strip()
                or (request.query.get("token") or "").strip()
            )
            if not has_header_or_query:
                return _json_response(web, 403, {"ok": False, "error": "invalid_token"}, allowed_origin=allowed_origin)

        agent_key = data.get("agentKey") or data.get("role") or "gemini_tab"
        topic = data.get("topic") or "Chung"
        prompt = data.get("prompt") or ""
        short_note = data.get("note") or f"Đang xử lý yêu cầu ({len(prompt)} ký tự)..."

        if action != "ASK":
            default_timeout = 30000 if action == "SELF_TEST" else 15000
            timeout_ms = int(data.get("timeoutMs", default_timeout))
            task_id = str(uuid.uuid4())
            task = {
                "id": task_id,
                "action": action,
                "targetUrl": data.get("targetUrl"),
                "tabId": data.get("tabId"),
                "prompt": prompt,
                "timeoutMs": timeout_ms,
            }
            loop = asyncio.get_running_loop()
            fut = loop.create_future()
            state.result_futures[task_id] = fut
            await state.dispatch_task(task, apply_jitter=False)

            wait_sec = (timeout_ms / 1000.0) + 10.0
            try:
                res = await asyncio.wait_for(fut, timeout=wait_sec)
            except asyncio.TimeoutError:
                res = None
            finally:
                state.pending_tasks[:] = [t for t in state.pending_tasks if t.get("id") != task_id]
                state.result_futures.pop(task_id, None)

            if res is None:
                return _json_response(
                    web,
                    504,
                    {
                        "ok": False,
                        "error": "Extension chưa kết nối hoặc không phản hồi. Hãy kiểm tra trình duyệt.",
                    },
                    allowed_origin=allowed_origin,
                )

            if action == "SELF_TEST":
                state.self_test_cache = {
                    "ts": time.time(),
                    "updated_at": datetime.now().strftime("%H:%M:%S"),
                    "result": res,
                }

            return _json_response(web, 200, res, allowed_origin=allowed_origin)

        # Circuit Breaker check before queuing any ASK
        if state.queue_paused:
            return _json_response(
                web,
                503,
                {"ok": False, "error": f"queue_paused:{state.pause_reason}"},
                allowed_origin=allowed_origin,
            )

        # Per-role Lock: tại 1 thời điểm mỗi role chỉ chạy tối đa 1 job (kể cả retry)
        role_lock = state.get_role_lock(agent_key)
        async with role_lock:
            if state.queue_paused:
                return _json_response(
                    web,
                    503,
                    {"ok": False, "error": f"queue_paused:{state.pause_reason}"},
                    allowed_origin=allowed_origin,
                )

            attempt = int(data.get("attempt", 1))
            prompt_hash = hashlib.sha1(prompt.encode("utf-8")).hexdigest()
            start_timeout_ms = int(data.get("startTimeoutMs", 25000))
            idle_timeout_ms = int(data.get("idleTimeoutMs", 25000))
            hard_cap_ms = int(data.get("hardCapMs", 300000))
            timeout_ms = int(data.get("timeoutMs", hard_cap_ms))
            target_url = data.get("targetUrl")
            tab_id = data.get("tabId")
            if target_url is None and tab_id is None and agent_key in load_agents():
                target_url, tab_id = resolve_agent_target(agent_key)

            job_id = db.create_job(
                role=agent_key,
                prompt=prompt,
                topic=topic,
                parent_id=data.get("parentId"),
                round_num=int(data.get("round", 1)),
                status="queued",
                attempt=attempt,
                round_note=short_note,
            )
            db.add_log(agent=agent_key, note=short_note, status="working")
            state.db_job_ids.add(job_id)

            try:
                while attempt <= 3:
                    if state.queue_paused:
                        return _json_response(
                            web,
                            503,
                            {"ok": False, "error": f"queue_paused:{state.pause_reason}"},
                            allowed_origin=allowed_origin,
                        )

                    task = {
                        "id": job_id,
                        "attempt": attempt,
                        "isRetry": attempt > 1,
                        "action": "ASK",
                        "role": agent_key,
                        "targetUrl": target_url,
                        "tabId": tab_id,
                        "prompt": prompt,
                        "promptHash": prompt_hash,
                        "startTimeoutMs": start_timeout_ms,
                        "idleTimeoutMs": idle_timeout_ms,
                        "hardCapMs": hard_cap_ms,
                        "timeoutMs": timeout_ms,
                    }

                    async with state.ask_semaphore:
                        loop = asyncio.get_running_loop()
                        fut = loop.create_future()
                        state.in_flight_attempts[job_id] = attempt
                        state.result_futures[job_id] = fut

                        await state.dispatch_task(task, apply_jitter=True)

                        wait_sec = (hard_cap_ms / 1000.0) + 15.0
                        try:
                            res = await asyncio.wait_for(fut, timeout=wait_sec)
                        except asyncio.TimeoutError:
                            res = None
                        finally:
                            state.pending_tasks[:] = [
                                t for t in state.pending_tasks
                                if not (t.get("id") == job_id and t.get("attempt") == attempt)
                            ]
                            state.result_futures.pop(job_id, None)
                            state.in_flight_attempts.pop(job_id, None)

                    if res is None:
                        db.complete_job(
                            job_id=job_id,
                            attempt=attempt,
                            ok=False,
                            error="Extension chưa kết nối hoặc không phản hồi.",
                            status_override="timeout",
                        )
                        db.add_log(agent=agent_key, note="Lỗi: Quá thời gian chờ phản hồi", status="idle")
                        return _json_response(
                            web,
                            504,
                            {
                                "ok": False,
                                "error": "Extension chưa kết nối hoặc không phản hồi. Hãy kiểm tra trình duyệt.",
                            },
                            allowed_origin=allowed_origin,
                        )

                    if res.get("ok"):
                        ans_text = res.get("answer", "") or ""
                        ans_len = len(ans_text)
                        verdict, _, issues_list = _safe_parse_structured_output(ans_text)
                        if verdict is not None and "verdict" not in res:
                            res["verdict"] = verdict
                        if issues_list is not None and "issues" not in res:
                            res["issues"] = issues_list

                        loaded_files_json = data.get("loadedFilesJson")
                        if isinstance(loaded_files_json, dict):
                            loaded_files_json = json.dumps(loaded_files_json, ensure_ascii=False)

                        db.update_tab_state(
                            role=agent_key,
                            chat_url=res.get("url") or target_url,
                            increment_turn=True,
                            loaded_files_json=loaded_files_json,
                        )
                        db.add_log(
                            agent=agent_key,
                            note=f"Hoàn tất trả lời ({ans_len} ký tự)",
                            status="idle",
                        )
                        return _json_response(web, 200, res, allowed_origin=allowed_origin)

                    err_type = (res.get("errorType") or "").strip()
                    if not err_type:
                        raw_err = (res.get("error") or "").strip()
                        if raw_err in FATAL_PAUSE_ERRORS or raw_err in RETRYABLE_ERRORS:
                            err_type = raw_err

                    if err_type in FATAL_PAUSE_ERRORS:
                        state.queue_paused = True
                        state.pause_reason = err_type
                        err_msg = res.get("error") or err_type
                        db.add_log(
                            agent=agent_key,
                            note=f"⛔ CẢNH BÁO ĐỎ [{err_type}]: Hàng đợi tạm dừng - {err_msg}",
                            status="error",
                        )
                        return _json_response(web, 200, res, allowed_origin=allowed_origin)

                    if err_type in RETRYABLE_ERRORS and attempt < 3:
                        backoff_idx = min(attempt - 1, len(BACKOFF_SECONDS) - 1)
                        wait_s = BACKOFF_SECONDS[backoff_idx]
                        err_msg = res.get("error") or err_type
                        db.add_log(
                            agent=agent_key,
                            note=f"🔄 Lỗi tạm thời ({err_type}) ở attempt {attempt}/3. Thử lại sau {wait_s}s...",
                            status="working",
                        )
                        await asyncio.sleep(wait_s)
                        if state.queue_paused:
                            return _json_response(
                                web,
                                503,
                                {"ok": False, "error": f"queue_paused:{state.pause_reason}"},
                                allowed_origin=allowed_origin,
                            )
                        next_attempt = attempt + 1
                        db.bump_job_attempt(job_id, next_attempt, error=err_msg)
                        attempt = next_attempt
                        continue

                    db.add_log(
                        agent=agent_key,
                        note=f"Lỗi: {res.get('error') or err_type or 'Không xác định'}",
                        status="idle",
                    )
                    return _json_response(web, 200, res, allowed_origin=allowed_origin)

                return _json_response(web, 500, {"ok": False, "error": "retry_exhausted"}, allowed_origin=allowed_origin)
            finally:
                state.db_job_ids.discard(job_id)

    app = web.Application()
    app["bridge_state"] = state
    app.router.add_route("OPTIONS", "/{tail:.*}", handle_options)
    app.router.add_get("/", handle_dashboard_page)
    app.router.add_get("/dashboard", handle_dashboard_page)
    app.router.add_get("/api/dashboard", handle_api_dashboard)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/ws/extension", handle_ws_extension)
    app.router.add_get("/ext/poll", handle_ext_poll)
    app.router.add_post("/ext/result", handle_ext_result)
    app.router.add_post("/api/note", handle_api_note)
    app.router.add_post("/api/archive", handle_api_archive)
    app.router.add_post("/api/resume-queue", handle_api_resume_queue)
    app.router.add_get("/api/health-metrics", handle_api_health_metrics)
    app.router.add_post("/api/reset-chat", handle_api_reset_chat)
    app.router.add_post("/api/task", handle_api_task)
    return app


def init_runtime():
    """Initialize security token, SQLite DB, migration, and stale-job recovery."""
    security.ensure_token()
    db.init_db()
    db.migrate_from_live_feed_if_empty()
    recovered = db.recover_stale_jobs()
    if recovered > 0:
        db.add_log(
            "orchestrator",
            f"Khôi phục {recovered} job bị treo trước khi restart -> failed (bridge_restarted)",
        )


def run_server(host=HOST, port=PORT):
    init_runtime()
    from aiohttp import web

    app = create_app(host=host, port=port)
    web.run_app(app, host=host, port=port, print=None)


def _auth_headers(extra=None):
    headers = {"X-Bridge-Token": security.ensure_token()}
    if extra:
        headers.update(extra)
    return headers


def ensure_server_running():
    url = f"http://{HOST}:{PORT}/health"
    req = urllib.request.Request(url, headers=_auth_headers(), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8"))
        except Exception:
            return {"ok": False, "error": f"HTTP {e.code}"}
    except Exception:
        subprocess.run(["pkill", "-f", "bridge.py serve"], stderr=subprocess.DEVNULL)
        time.sleep(0.2)
        py_exe = VENV_PYTHON if os.path.exists(VENV_PYTHON) else sys.executable
        subprocess.Popen(
            [py_exe, os.path.abspath(__file__), "serve"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        for _ in range(15):
            time.sleep(0.2)
            try:
                req_retry = urllib.request.Request(url, headers=_auth_headers(), method="GET")
                with urllib.request.urlopen(req_retry, timeout=1.0) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except Exception:
                pass
        return {"ok": False, "extension_connected": False}


def call_bridge(payload, timeout=325):
    ensure_server_running()
    req = urllib.request.Request(
        f"http://{HOST}:{PORT}/api/task",
        data=json.dumps(payload).encode("utf-8"),
        headers=_auth_headers({"Content-Type": "application/json"}),
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode("utf-8"))
        except Exception:
            return {"ok": False, "error": f"HTTP {e.code}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def resolve_agent_target(agent_key, use_gem_lifecycle=True):
    agents = load_agents()
    if agent_key in agents:
        info = agents[agent_key]
        if use_gem_lifecycle:
            st = db.get_tab_state(agent_key)
            chat_url = (st.get("chat_url") or "") if st else ""
            turn_count = int(st.get("turn_count") or 0) if st else 0
            if st and chat_url.startswith("https://gemini.google.com") and turn_count < MAX_TURNS_PER_CHAT:
                return chat_url, info.get("tabId")
            if st and turn_count >= MAX_TURNS_PER_CHAT:
                db.reset_tab_state(agent_key)
                db.add_log(
                    agent=agent_key,
                    note=f"Tự động reset chat mới từ Gem (đạt ngưỡng {MAX_TURNS_PER_CHAT} lượt)",
                    status="idle",
                )
            return (info.get("gem_url") or info.get("url")), info.get("tabId")
        return (info.get("url") or info.get("gem_url")), info.get("tabId")
    if str(agent_key).isdigit():
        return None, int(agent_key)
    return agent_key, None


def ask_one(agent_key, prompt, note=None, topic="Chung", with_canon=False):
    target_url, tab_id = resolve_agent_target(agent_key)
    final_prompt = prompt
    loaded_files_json = None

    if with_canon:
        try:
            from core import context_builder  # noqa: PLC0415

            st = db.get_tab_state(agent_key)
            loaded_hashes = (st.get("loaded_files") if st else None) or {}
            pkt = context_builder.build_context_packet(agent_key, prompt, loaded_hashes=loaded_hashes)
            if isinstance(pkt, dict):
                packet_text = (pkt.get("packet_text") or "").strip()
                if packet_text:
                    final_prompt = f"{packet_text}\n\n{prompt}"
                new_hashes = pkt.get("new_hashes")
                if isinstance(new_hashes, dict) and new_hashes:
                    merged_hashes = dict(loaded_hashes)
                    merged_hashes.update(new_hashes)
                    loaded_files_json = json.dumps(merged_hashes, ensure_ascii=False)
        except Exception:
            pass

    return call_bridge(
        {
            "action": "ASK",
            "agentKey": agent_key,
            "note": note,
            "topic": topic,
            "targetUrl": target_url,
            "tabId": tab_id,
            "prompt": final_prompt,
            "loadedFilesJson": loaded_files_json,
            "hardCapMs": 300000,
            "timeoutMs": 300000,
        },
        timeout=325,
    )


def post_note(agent_key, note, status=None):
    ensure_server_running()
    req = urllib.request.Request(
        f"http://{HOST}:{PORT}/api/note",
        data=json.dumps({"agent": agent_key, "note": note, "status": status}).encode("utf-8"),
        headers=_auth_headers({"Content-Type": "application/json"}),
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return {"ok": False}


def main():
    if len(sys.argv) < 2:
        print("Cách dùng:")
        print("  python3 bridge.py status                                    # Kiểm tra kết nối & Link Web Dashboard")
        print("  python3 bridge.py self-test                                 # Chạy kiểm tra nhanh Extension & Selector")
        print("  python3 bridge.py health-metrics                            # Xem thống kê sức khỏe từng vai & lỗi gần đây")
        print("  python3 bridge.py reset-chat <role|all>                     # Reset phiên Gem để lượt sau mở chat mới")
        print("  python3 bridge.py resume-queue                              # Mở khóa hàng đợi sau khi xử lý CAPTCHA/Rate-limit")
        print("  python3 bridge.py token                                     # In Bridge Token hiện tại & link mở Dashboard")
        print("  python3 bridge.py rotate-token                              # Tạo lại Bridge Token mới")
        print("  python3 bridge.py note <agent> \"<ghi_chú_ngắn>\"             # Ghi chú trạng thái lên Web Dashboard")
        print("  python3 bridge.py tabs                                      # Liệt kê các tab Gemini đang mở")
        print("  python3 bridge.py list                                      # Xem danh sách Agent con đã lưu")
        print("  python3 bridge.py ask <tên_agent> \"<prompt>\" [topic] [--with-canon]  # Hỏi 1 Agent con")
        print("  python3 bridge.py debate --mode <brainstorm|review> --topic \"<topic>\" \"<prompt>\"")
        print("  python3 bridge.py parallel \"agent1::prompt1\" ...            # Hỏi song song nhiều Agent (hoặc 'agent::topic::prompt')")
        print("  python3 bridge.py archive                                   # Lưu trữ phiên thảo luận & dọn bảng")
        return

    cmd = sys.argv[1]

    if cmd == "serve":
        run_server()
        return

    if cmd == "token":
        tok = security.ensure_token()
        print(f"Token: {tok}")
        print(f"Dashboard URL: http://{HOST}:{PORT}/?token={tok}")
        return

    if cmd == "rotate-token":
        tok = security.rotate_token()
        print(f"New Token: {tok}")
        print(f"Dashboard URL: http://{HOST}:{PORT}/?token={tok}")
        print("Lưu ý: Nếu server đang chạy, hãy khởi động lại bridge để áp dụng cho các phiên đang mở.")
        return

    if cmd == "status":
        st = ensure_server_running()
        print(json.dumps(st, ensure_ascii=False, indent=2))
        return

    if cmd == "self-test":
        res = call_bridge({"action": "SELF_TEST", "timeoutMs": 30000}, timeout=45)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if cmd == "health-metrics":
        ensure_server_running()
        req = urllib.request.Request(
            f"http://{HOST}:{PORT}/api/health-metrics",
            headers=_auth_headers(),
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                print(json.dumps(data, ensure_ascii=False, indent=2))
        except Exception as e:
            print(f"[ERROR] {e}", file=sys.stderr)
            sys.exit(1)
        return

    if cmd == "reset-chat":
        if len(sys.argv) < 3:
            print("Lỗi: Cần nhập <role|all>", file=sys.stderr)
            sys.exit(1)
        role = sys.argv[2].strip()
        ensure_server_running()
        req = urllib.request.Request(
            f"http://{HOST}:{PORT}/api/reset-chat",
            data=json.dumps({"role": role}).encode("utf-8"),
            headers=_auth_headers({"Content-Type": "application/json"}),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                print(resp.read().decode("utf-8"))
        except Exception as e:
            print(f"[ERROR] {e}", file=sys.stderr)
            sys.exit(1)
        return

    if cmd == "resume-queue":
        ensure_server_running()
        req = urllib.request.Request(
            f"http://{HOST}:{PORT}/api/resume-queue",
            data=b"{}",
            headers=_auth_headers({"Content-Type": "application/json"}),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                print(resp.read().decode("utf-8"))
        except Exception as e:
            print(f"[ERROR] {e}", file=sys.stderr)
            sys.exit(1)
        return

    if cmd == "archive":
        ensure_server_running()
        req = urllib.request.Request(
            f"http://{HOST}:{PORT}/api/archive",
            data=b"{}",
            headers=_auth_headers({"Content-Type": "application/json"}),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                print(resp.read().decode("utf-8"))
        except Exception as e:
            print(f"[ERROR] {e}", file=sys.stderr)
            sys.exit(1)
        return

    if cmd == "note":
        ag = sys.argv[2] if len(sys.argv) >= 3 else "orchestrator"
        nt = " ".join(sys.argv[3:]) if len(sys.argv) >= 4 else ""
        post_note(ag, nt)
        print(f"Đã ghi chú [{ag}]: {nt}")
        return

    if cmd == "tabs":
        res = call_bridge({"action": "LIST_TABS", "timeoutMs": 10000}, timeout=20)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if cmd == "list":
        print(json.dumps(load_agents(), ensure_ascii=False, indent=2))
        return

    if cmd == "set":
        if len(sys.argv) < 4:
            print("Lỗi: Cần nhập <tên_agent> và <url_hoặc_tabId>")
            sys.exit(1)
        name = sys.argv[2]
        target = sys.argv[3]
        desc = sys.argv[4] if len(sys.argv) >= 5 else ""
        agents = load_agents()
        entry = dict(agents.get(name, {}))
        if desc:
            entry["description"] = desc
        elif "description" not in entry:
            entry["description"] = ""
        if target.isdigit():
            entry["tabId"] = int(target)
            entry.pop("url", None)
        else:
            entry["url"] = target
            entry.pop("tabId", None)
        agents[name] = entry
        save_agents(agents)
        print(f"Đã lưu Agent '{name}' -> {target}")
        return

    if cmd == "ask":
        parser = argparse.ArgumentParser(prog="bridge.py ask", add_help=False)
        parser.add_argument("--with-canon", action="store_true", dest="with_canon")
        args, rest = parser.parse_known_args(sys.argv[2:])
        if len(rest) < 2:
            print("Lỗi: Cần nhập <tên_agent_hoặc_url> \"<prompt>\" [topic] [--with-canon]")
            sys.exit(1)
        agent_key = rest[0]
        prompt = rest[1]
        topic = rest[2] if len(rest) >= 3 else "Chung"
        res = ask_one(agent_key, prompt, topic=topic, with_canon=args.with_canon)
        if res.get("ok"):
            print(res.get("answer", ""))
        else:
            print(f"[ERROR] {res.get('error')}", file=sys.stderr)
            sys.exit(1)
        return

    if cmd == "debate":
        parser = argparse.ArgumentParser(prog="bridge.py debate")
        parser.add_argument("--mode", choices=["brainstorm", "review"], default="brainstorm")
        parser.add_argument("--topic", default="Chung")
        parser.add_argument("--roles", default=None, help="Danh sách role phân cách bởi dấu phẩy")
        parser.add_argument("--max-rounds", type=int, default=3)
        parser.add_argument("--no-canon", action="store_true")
        parser.add_argument("prompt", nargs="+")
        args = parser.parse_args(sys.argv[2:])
        roles_list = [r.strip() for r in args.roles.split(",") if r.strip()] if args.roles else None
        prompt_text = " ".join(args.prompt)
        try:
            from core import debate_engine  # noqa: PLC0415
        except Exception as e:
            print(f"[ERROR] Chưa nạp được core.debate_engine: {e}", file=sys.stderr)
            sys.exit(1)
        res = debate_engine.run_debate(
            topic=args.topic,
            prompt=prompt_text,
            mode=args.mode,
            roles=roles_list,
            max_rounds=args.max_rounds,
            with_canon=not args.no_canon,
            ask_fn=ask_one,
            note_fn=post_note,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if cmd == "parallel":
        pairs = sys.argv[2:]
        if not pairs:
            print("Lỗi: Nhập ít nhất 1 cặp 'agent::prompt' hoặc 'agent::topic::prompt'")
            sys.exit(1)
        tasks = []
        for item in pairs:
            if "::" not in item:
                print(f"Lỗi định dạng (cần 'agent::prompt' hoặc 'agent::topic::prompt'): {item}", file=sys.stderr)
                sys.exit(1)
            parts = item.split("::")
            if len(parts) >= 3:
                ag, top, pr = parts[0], parts[1], "::".join(parts[2:])
            else:
                ag, pr = parts[0], parts[1]
                top = "Chung"
            tasks.append((ag.strip(), top.strip(), pr.strip()))

        results = {}
        with ThreadPoolExecutor(max_workers=len(tasks)) as pool:
            futs = {pool.submit(ask_one, ag, pr, topic=top): ag for ag, top, pr in tasks}
            for fut in as_completed(futs):
                ag = futs[fut]
                results[ag] = fut.result()

        for ag, top, _ in tasks:
            r = results.get(ag, {})
            print(f"=== [{ag}] [Chủ đề: {top}] ===")
            if r.get("ok"):
                print(r.get("answer", ""))
            else:
                print(f"[ERROR] {r.get('error')}")
            print()
        return

    print(f"Lệnh không hợp lệ: {cmd}", file=sys.stderr)
    sys.exit(1)


if __name__ == "__main__":
    main()
