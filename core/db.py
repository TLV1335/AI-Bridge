"""SQLite (WAL mode) persistence layer for Team Agent Bridge."""

from datetime import datetime
import hashlib
import json
import math
import os
import sqlite3
import threading
import time
import uuid

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHARED_DIR = os.path.join(BASE_DIR, "shared_memory")
DB_PATH = os.path.join(SHARED_DIR, "team_agent.db")
FEED_FILE = os.path.join(SHARED_DIR, "live_feed.json")
ARCHIVES_DIR = os.path.join(SHARED_DIR, "archives")

_write_lock = threading.Lock()


def _resolve_db_path(db_path: str = None) -> str:
    return db_path if db_path is not None else DB_PATH


def _connect(db_path: str = None) -> sqlite3.Connection:
    path = _resolve_db_path(db_path)
    parent = os.path.dirname(os.path.abspath(path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, ddl_type: str) -> None:
    cols = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}")


def init_db(db_path: str = None) -> None:
    """Initialize SQLite schema with WAL mode and required tables."""
    with _write_lock:
        conn = _connect(db_path)
        try:
            with conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS jobs (
                      id TEXT PRIMARY KEY,
                      parent_id TEXT,
                      topic TEXT DEFAULT 'Chung',
                      role TEXT NOT NULL,
                      round INT DEFAULT 1,
                      status TEXT NOT NULL,
                      attempt INT DEFAULT 1,
                      prompt TEXT,
                      prompt_hash TEXT,
                      response_md TEXT,
                      verdict TEXT,
                      issues_json TEXT,
                      error TEXT,
                      selector_fallback_used TEXT,
                      turn_count_at_send INT DEFAULT 0,
                      t_created REAL,
                      t_sent REAL,
                      t_done REAL,
                      round_note TEXT,
                      archived INT DEFAULT 0
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS tab_state (
                      role TEXT PRIMARY KEY,
                      chat_url TEXT,
                      turn_count INT DEFAULT 0,
                      chat_started_at REAL,
                      loaded_files_json TEXT
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS activity_logs (
                      id INTEGER PRIMARY KEY AUTOINCREMENT,
                      t_created REAL,
                      agent TEXT,
                      note TEXT,
                      status TEXT
                    )
                    """
                )
                _ensure_column(conn, "jobs", "round_note", "TEXT")
                _ensure_column(conn, "jobs", "archived", "INT DEFAULT 0")
                _ensure_column(conn, "activity_logs", "status", "TEXT")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_role ON jobs(role)")
                conn.execute("CREATE INDEX IF NOT EXISTS idx_logs_t_created ON activity_logs(t_created)")
        finally:
            conn.close()


def recover_stale_jobs(db_path: str = None) -> int:
    """Mark leftover sent/streaming jobs as failed ('bridge_restarted') on startup."""
    with _write_lock:
        conn = _connect(db_path)
        try:
            with conn:
                cur = conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'failed',
                        error = 'bridge_restarted',
                        t_done = ?
                    WHERE status IN ('sent', 'streaming')
                    """,
                    (time.time(),),
                )
                return cur.rowcount
        finally:
            conn.close()


def create_job(
    role: str,
    prompt: str,
    topic: str = "Chung",
    parent_id: str = None,
    round_num: int = 1,
    status: str = "queued",
    attempt: int = 1,
    round_note: str = None,
    job_id: str = None,
    db_path: str = None,
) -> str:
    """Insert a new job record into SQLite and return its id."""
    jid = job_id or str(uuid.uuid4())
    prompt_str = prompt or ""
    prompt_hash = hashlib.sha1(prompt_str.encode("utf-8")).hexdigest()
    now_t = time.time()
    with _write_lock:
        conn = _connect(db_path)
        try:
            with conn:
                conn.execute(
                    """
                    INSERT INTO jobs (
                      id, parent_id, topic, role, round, status, attempt,
                      prompt, prompt_hash, t_created, round_note, archived
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                    """,
                    (
                        jid,
                        parent_id,
                        topic or "Chung",
                        role,
                        int(round_num),
                        status,
                        int(attempt),
                        prompt_str,
                        prompt_hash,
                        now_t,
                        round_note,
                    ),
                )
        finally:
            conn.close()
    return jid


def mark_job_sent(
    job_id: str,
    attempt: int,
    turn_count_at_send: int = 0,
    db_path: str = None,
) -> bool:
    """Transition a job to 'sent' only if its current attempt matches."""
    with _write_lock:
        conn = _connect(db_path)
        try:
            with conn:
                cur = conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'sent',
                        t_sent = ?,
                        turn_count_at_send = ?
                    WHERE id = ? AND attempt = ?
                    """,
                    (time.time(), int(turn_count_at_send or 0), job_id, int(attempt)),
                )
                return cur.rowcount > 0
        finally:
            conn.close()


def bump_job_attempt(
    job_id: str,
    new_attempt: int,
    error: str = None,
    db_path: str = None,
) -> bool:
    """Reset job to 'queued' with incremented attempt and cleared t_sent for Auto-Retry."""
    with _write_lock:
        conn = _connect(db_path)
        try:
            with conn:
                cur = conn.execute(
                    """
                    UPDATE jobs
                    SET attempt = ?,
                        status = 'queued',
                        error = ?,
                        t_sent = NULL,
                        t_done = NULL
                    WHERE id = ?
                    """,
                    (int(new_attempt), error, job_id),
                )
                return cur.rowcount > 0
        finally:
            conn.close()


def complete_job(
    job_id: str,
    attempt: int,
    ok: bool,
    response_md: str = None,
    error: str = None,
    selector_fallback_used: str = None,
    verdict: str = None,
    issues_json: str = None,
    status_override: str = None,
    db_path: str = None,
) -> bool:
    """
    Complete a job ONLY if `attempt` matches the latest attempt stored in DB.

    Returns True if accepted and updated, False if job missing or attempt mismatched.
    """
    if attempt is None:
        return False
    try:
        attempt_int = int(attempt)
    except (TypeError, ValueError):
        return False

    new_status = "done" if ok else (status_override or "failed")
    now_t = time.time()

    with _write_lock:
        conn = _connect(db_path)
        try:
            with conn:
                row = conn.execute(
                    "SELECT attempt FROM jobs WHERE id = ?",
                    (job_id,),
                ).fetchone()
                if not row or int(row["attempt"]) != attempt_int:
                    return False

                cur = conn.execute(
                    """
                    UPDATE jobs
                    SET status = ?,
                        response_md = ?,
                        error = ?,
                        selector_fallback_used = ?,
                        verdict = ?,
                        issues_json = ?,
                        t_done = ?
                    WHERE id = ? AND attempt = ?
                    """,
                    (
                        new_status,
                        response_md if ok else None,
                        None if ok else (error or ""),
                        selector_fallback_used,
                        verdict,
                        issues_json,
                        now_t,
                        job_id,
                        attempt_int,
                    ),
                )
                return cur.rowcount > 0
        finally:
            conn.close()


def update_tab_state(
    role: str,
    chat_url: str = None,
    increment_turn: bool = False,
    turn_count: int = None,
    loaded_files_json: str = None,
    db_path: str = None,
) -> None:
    """Create or update tab_state for a role."""
    now_t = time.time()
    with _write_lock:
        conn = _connect(db_path)
        try:
            with conn:
                row = conn.execute(
                    "SELECT role, chat_url, turn_count, chat_started_at, loaded_files_json FROM tab_state WHERE role = ?",
                    (role,),
                ).fetchone()
                if not row:
                    tc = int(turn_count) if turn_count is not None else (1 if increment_turn else 0)
                    conn.execute(
                        """
                        INSERT INTO tab_state (role, chat_url, turn_count, chat_started_at, loaded_files_json)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (role, chat_url, tc, now_t, loaded_files_json or "{}"),
                    )
                else:
                    new_url = chat_url if chat_url is not None else row["chat_url"]
                    if turn_count is not None:
                        new_tc = int(turn_count)
                    elif increment_turn:
                        new_tc = int(row["turn_count"] or 0) + 1
                    else:
                        new_tc = int(row["turn_count"] or 0)
                    new_files = loaded_files_json if loaded_files_json is not None else row["loaded_files_json"]
                    conn.execute(
                        """
                        UPDATE tab_state
                        SET chat_url = ?,
                            turn_count = ?,
                            loaded_files_json = ?
                        WHERE role = ?
                        """,
                        (new_url, new_tc, new_files, role),
                    )
        finally:
            conn.close()


def _parse_json_dict(raw: str) -> dict:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _parse_json_list(raw: str) -> list:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def get_tab_state(role: str, db_path: str = None) -> dict | None:
    """Return tab_state row for a role with parsed loaded_files dict, or None if missing."""
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT role, chat_url, turn_count, chat_started_at, loaded_files_json FROM tab_state WHERE role = ?",
            (role,),
        ).fetchone()
        if not row:
            return None
        return {
            "role": row["role"],
            "chat_url": row["chat_url"],
            "turn_count": int(row["turn_count"] or 0),
            "chat_started_at": row["chat_started_at"],
            "loaded_files": _parse_json_dict(row["loaded_files_json"]),
        }
    finally:
        conn.close()


def reset_tab_state(role: str, db_path: str = None) -> None:
    """Reset tab_state for a specific role or all roles ('all')."""
    now_t = time.time()
    with _write_lock:
        conn = _connect(db_path)
        try:
            with conn:
                if role == "all":
                    conn.execute(
                        """
                        UPDATE tab_state
                        SET chat_url = NULL,
                            turn_count = 0,
                            chat_started_at = ?,
                            loaded_files_json = '{}'
                        """,
                        (now_t,),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO tab_state (role, chat_url, turn_count, chat_started_at, loaded_files_json)
                        VALUES (?, NULL, 0, ?, '{}')
                        ON CONFLICT(role) DO UPDATE SET
                            chat_url = NULL,
                            turn_count = 0,
                            chat_started_at = excluded.chat_started_at,
                            loaded_files_json = '{}'
                        """,
                        (role, now_t),
                    )
        finally:
            conn.close()


def get_health_metrics(db_path: str = None) -> dict:
    """Compute per-role reliability/latency metrics, top errors, and recent selector fallbacks."""
    conn = _connect(db_path)
    try:
        job_rows = conn.execute(
            """
            SELECT id, role, topic, status, attempt, error, selector_fallback_used,
                   t_created, t_sent, t_done
            FROM jobs
            """
        ).fetchall()

        tab_rows = conn.execute(
            "SELECT role, chat_url, turn_count, chat_started_at FROM tab_state"
        ).fetchall()
        tabs_by_role = {r["role"]: dict(r) for r in tab_rows}

        role_buckets = {}
        for r in job_rows:
            role = r["role"] or "orchestrator"
            bucket = role_buckets.setdefault(
                role,
                {
                    "total_jobs": 0,
                    "done_jobs": 0,
                    "failed_jobs": 0,
                    "total_retries": 0,
                    "fallback_count": 0,
                    "latencies": [],
                },
            )
            bucket["total_jobs"] += 1
            st = (r["status"] or "").lower()
            if st == "done":
                bucket["done_jobs"] += 1
                start_t = r["t_sent"] if r["t_sent"] is not None else r["t_created"]
                if r["t_done"] is not None and start_t is not None:
                    bucket["latencies"].append(max(0.0, float(r["t_done"]) - float(start_t)))
            elif st not in ("queued", "sent", "streaming"):
                bucket["failed_jobs"] += 1

            attempt_val = int(r["attempt"] or 1)
            if attempt_val > 1:
                bucket["total_retries"] += attempt_val - 1

            fb = r["selector_fallback_used"]
            if fb is not None and str(fb).strip() != "":
                bucket["fallback_count"] += 1

        all_roles = sorted(set(role_buckets.keys()) | set(tabs_by_role.keys()))
        per_role = {}
        for role in all_roles:
            b = role_buckets.get(
                role,
                {
                    "total_jobs": 0,
                    "done_jobs": 0,
                    "failed_jobs": 0,
                    "total_retries": 0,
                    "fallback_count": 0,
                    "latencies": [],
                },
            )
            tab_info = tabs_by_role.get(role, {})
            done_n = b["done_jobs"]
            failed_n = b["failed_jobs"]
            finished_n = done_n + failed_n
            success_rate = round((done_n * 100.0) / finished_n, 1) if finished_n > 0 else 0.0

            lats = sorted(b["latencies"])
            if lats:
                avg_lat = round(sum(lats) / len(lats), 2)
                p95_idx = min(len(lats) - 1, max(0, int(math.ceil(0.95 * len(lats))) - 1))
                p95_lat = round(lats[p95_idx], 2)
            else:
                avg_lat = 0.0
                p95_lat = 0.0

            per_role[role] = {
                "total_jobs": b["total_jobs"],
                "done_jobs": done_n,
                "failed_jobs": failed_n,
                "success_rate_pct": success_rate,
                "avg_latency_sec": avg_lat,
                "p95_latency_sec": p95_lat,
                "total_retries": b["total_retries"],
                "fallback_count": b["fallback_count"],
                "turn_count": int(tab_info.get("turn_count") or 0),
                "chat_url": tab_info.get("chat_url"),
            }

        err_rows = conn.execute(
            """
            SELECT error, COUNT(*) AS cnt
            FROM jobs
            WHERE error IS NOT NULL AND TRIM(error) != ''
            GROUP BY error
            ORDER BY cnt DESC, MAX(t_created) DESC
            LIMIT 5
            """
        ).fetchall()
        top_errors = [{"error": r["error"], "count": int(r["cnt"])} for r in err_rows]

        fb_rows = conn.execute(
            """
            SELECT id, role, topic, selector_fallback_used, t_done, t_created
            FROM jobs
            WHERE selector_fallback_used IS NOT NULL AND TRIM(selector_fallback_used) != ''
            ORDER BY COALESCE(t_done, t_created) DESC, rowid DESC
            LIMIT 10
            """
        ).fetchall()
        recent_fallbacks = [
            {
                "id": r["id"],
                "role": r["role"],
                "topic": r["topic"] or "Chung",
                "selector_fallback_used": r["selector_fallback_used"],
                "time": _format_ts(r["t_done"] or r["t_created"]),
            }
            for r in fb_rows
        ]

        return {
            "per_role": per_role,
            "top_errors": top_errors,
            "recent_fallbacks": recent_fallbacks,
        }
    finally:
        conn.close()


def add_log(
    agent: str,
    note: str,
    status: str = None,
    t_created: float = None,
    db_path: str = None,
) -> int:
    """Append an entry to activity_logs."""
    now_t = float(t_created) if t_created is not None else time.time()
    with _write_lock:
        conn = _connect(db_path)
        try:
            with conn:
                cur = conn.execute(
                    """
                    INSERT INTO activity_logs (t_created, agent, note, status)
                    VALUES (?, ?, ?, ?)
                    """,
                    (now_t, agent or "orchestrator", note or "", status),
                )
                return cur.lastrowid
        finally:
            conn.close()


def _format_ts(ts: float) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%H:%M:%S")
    except Exception:
        return ""


def get_dashboard_data(db_path: str = None) -> dict:
    """Return feed-compatible dashboard data (agent_states, logs, messages, tab_states)."""
    conn = _connect(db_path)
    try:
        log_rows = conn.execute(
            """
            SELECT t_created, agent, note, status
            FROM activity_logs
            ORDER BY t_created DESC, id DESC
            LIMIT 200
            """
        ).fetchall()

        agent_states = {}
        for row in log_rows:
            ag = row["agent"] or "orchestrator"
            if ag not in agent_states:
                agent_states[ag] = {
                    "status": row["status"] or "idle",
                    "note": row["note"] or "",
                    "updated_at": _format_ts(row["t_created"]),
                }

        active_rows = conn.execute(
            """
            SELECT role, round_note, t_created, t_sent
            FROM jobs
            WHERE status IN ('queued', 'sent', 'streaming')
            ORDER BY t_created DESC
            """
        ).fetchall()
        for row in active_rows:
            role = row["role"]
            prev = agent_states.get(role, {})
            agent_states[role] = {
                "status": "working",
                "note": row["round_note"] or prev.get("note") or "Đang xử lý yêu cầu...",
                "updated_at": _format_ts(row["t_sent"] or row["t_created"]),
            }

        recent_logs = [
            {
                "time": _format_ts(r["t_created"]),
                "agent": r["agent"] or "orchestrator",
                "note": r["note"] or "",
            }
            for r in reversed(log_rows[:80])
        ]

        msg_rows = conn.execute(
            """
            SELECT id, topic, role, round, prompt, response_md, verdict,
                   issues_json, selector_fallback_used, round_note, t_created, t_done
            FROM jobs
            WHERE status = 'done' AND COALESCE(archived, 0) = 0
            ORDER BY COALESCE(t_done, t_created) ASC, rowid ASC
            """
        ).fetchall()

        messages = []
        for r in msg_rows:
            ts = r["t_done"] or r["t_created"]
            messages.append(
                {
                    "id": r["id"],
                    "time": _format_ts(ts),
                    "agent": r["role"],
                    "role": "agent",
                    "topic": r["topic"] or "Chung",
                    "prompt": r["prompt"] or "",
                    "answer": r["response_md"] or "",
                    "round_note": r["round_note"] or "",
                    "verdict": r["verdict"],
                    "issues": _parse_json_list(r["issues_json"]),
                    "selector_fallback_used": r["selector_fallback_used"],
                }
            )

        tab_rows = conn.execute("SELECT * FROM tab_state").fetchall()
        tab_states = {r["role"]: dict(r) for r in tab_rows}

        return {
            "agent_states": agent_states,
            "logs": recent_logs,
            "messages": messages,
            "tab_states": tab_states,
        }
    finally:
        conn.close()


def archive_done_jobs(
    agents_info: dict = None,
    archives_dir: str = None,
    db_path: str = None,
) -> dict:
    """Export non-archived done jobs to Markdown/JSON in archives_dir and mark them archived."""
    out_dir = archives_dir if archives_dir is not None else ARCHIVES_DIR
    os.makedirs(out_dir, exist_ok=True)
    agents_info = agents_info or {}

    with _write_lock:
        conn = _connect(db_path)
        try:
            with conn:
                rows = conn.execute(
                    """
                    SELECT id, topic, role, prompt, response_md, round_note, t_created, t_done
                    FROM jobs
                    WHERE status = 'done' AND COALESCE(archived, 0) = 0
                    ORDER BY COALESCE(t_done, t_created) ASC, rowid ASC
                    """
                ).fetchall()

                messages = []
                for r in rows:
                    ts_val = r["t_done"] or r["t_created"]
                    messages.append(
                        {
                            "id": r["id"],
                            "time": _format_ts(ts_val),
                            "agent": r["role"],
                            "role": "agent",
                            "topic": r["topic"] or "Chung",
                            "prompt": r["prompt"] or "",
                            "answer": r["response_md"] or "",
                            "round_note": r["round_note"] or "",
                        }
                    )

                ts = datetime.now().strftime("%Y%m%d_%H%M%S")
                readable_ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                md_filename = f"session_{ts}.md"
                json_filename = f"session_{ts}.json"
                md_path = os.path.join(out_dir, md_filename)
                json_path = os.path.join(out_dir, json_filename)

                with open(json_path, "w", encoding="utf-8") as f:
                    json.dump(
                        {
                            "archived_at": readable_ts,
                            "total_messages": len(messages),
                            "messages": messages,
                        },
                        f,
                        ensure_ascii=False,
                        indent=2,
                    )

                topics = list(dict.fromkeys((m.get("topic") or "Chung") for m in messages))
                md_lines = [
                    "# 🏛️ BIÊN BẢN LƯU TRỮ PHIÊN HỌP TEAM AGENT",
                    "",
                    f"- **Thời gian lưu trữ:** `{readable_ts}`",
                    f"- **Tổng số lượt trao đổi:** `{len(messages)}`",
                    f"- **Các chủ đề thảo luận:** {', '.join(f'`{t}`' for t in topics) if topics else 'Không có'}",
                    "",
                    "---",
                    "",
                ]

                if not messages:
                    md_lines.append("*(Phiên họp này không có tin nhắn nào được ghi nhận)*")
                else:
                    for idx, m in enumerate(messages, 1):
                        agent_name = m.get("agent", "AI")
                        display_name = agent_name
                        if agent_name in agents_info and "name" in agents_info[agent_name]:
                            display_name = agents_info[agent_name]["name"]

                        m_time = m.get("time", "")
                        m_topic = m.get("topic", "Chung")
                        m_note = m.get("round_note", "")
                        prompt = (m.get("prompt") or "").strip()
                        answer = (m.get("answer") or "").strip()

                        md_lines.append(f"## {idx}. [{m_time}] [{m_topic}] {display_name}")
                        if m_note:
                            md_lines.append(f"**Ghi chú:** {m_note}\n")
                        if prompt:
                            md_lines.append("### 🎯 Yêu Cầu / Prompt:")
                            md_lines.append("```text")
                            md_lines.append(prompt)
                            md_lines.append("```\n")
                        md_lines.append("### 💬 Phản Hồi / Đóng Góp:")
                        md_lines.append(answer if answer else "*(Chưa có phản hồi)*")
                        md_lines.append("\n---\n")

                with open(md_path, "w", encoding="utf-8") as f:
                    f.write("\n".join(md_lines))

                if rows:
                    conn.execute(
                        """
                        UPDATE jobs
                        SET archived = 1
                        WHERE status = 'done' AND COALESCE(archived, 0) = 0
                        """
                    )

                conn.execute(
                    """
                    INSERT INTO activity_logs (t_created, agent, note, status)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        time.time(),
                        "orchestrator",
                        "Đã lưu trữ phiên thảo luận và dọn bảng thành công",
                        None,
                    ),
                )

            return {
                "ok": True,
                "archive_file": md_filename,
                "json_file": json_filename,
                "count": len(messages),
            }
        finally:
            conn.close()


def _parse_hhmmss(time_str: str, base_date: datetime, fallback_ts: float) -> float:
    if not time_str:
        return fallback_ts
    try:
        parsed_t = datetime.strptime(time_str.strip(), "%H:%M:%S").time()
        return datetime.combine(base_date.date(), parsed_t).timestamp()
    except Exception:
        return fallback_ts


def migrate_from_live_feed_if_empty(
    feed_file: str = None,
    db_path: str = None,
) -> dict:
    """Import messages & logs from legacy live_feed.json if DB tables are empty."""
    src_feed = feed_file if feed_file is not None else FEED_FILE
    if not os.path.exists(src_feed):
        return {"migrated": False, "jobs": 0, "logs": 0}

    with _write_lock:
        conn = _connect(db_path)
        try:
            jobs_count = conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            logs_count = conn.execute("SELECT COUNT(*) FROM activity_logs").fetchone()[0]
            if jobs_count > 0 or logs_count > 0:
                return {"migrated": False, "jobs": 0, "logs": 0}

            try:
                with open(src_feed, "r", encoding="utf-8") as f:
                    feed = json.load(f)
            except Exception:
                return {"migrated": False, "jobs": 0, "logs": 0}

            base_mtime = os.path.getmtime(src_feed)
            base_dt = datetime.fromtimestamp(base_mtime)
            messages = feed.get("messages") or []
            logs = feed.get("logs") or []

            n_jobs = 0
            n_logs = 0
            with conn:
                for idx, m in enumerate(messages):
                    ts = _parse_hhmmss(m.get("time"), base_dt, base_mtime) + (idx * 0.001)
                    prompt = m.get("prompt") or ""
                    prompt_hash = hashlib.sha1(prompt.encode("utf-8")).hexdigest()
                    conn.execute(
                        """
                        INSERT INTO jobs (
                          id, topic, role, round, status, attempt,
                          prompt, prompt_hash, response_md,
                          t_created, t_sent, t_done, round_note, archived
                        )
                        VALUES (?, ?, ?, 1, 'done', 1, ?, ?, ?, ?, ?, ?, ?, 0)
                        """,
                        (
                            str(uuid.uuid4()),
                            m.get("topic") or "Chung",
                            m.get("agent") or "orchestrator",
                            prompt,
                            prompt_hash,
                            m.get("answer") or "",
                            ts,
                            ts,
                            ts,
                            m.get("round_note") or "",
                        ),
                    )
                    n_jobs += 1

                for idx, entry in enumerate(logs):
                    ts = _parse_hhmmss(entry.get("time"), base_dt, base_mtime) + (idx * 0.001)
                    conn.execute(
                        """
                        INSERT INTO activity_logs (t_created, agent, note, status)
                        VALUES (?, ?, ?, ?)
                        """,
                        (
                            ts,
                            entry.get("agent") or "orchestrator",
                            entry.get("note") or "",
                            None,
                        ),
                    )
                    n_logs += 1

            return {"migrated": True, "jobs": n_jobs, "logs": n_logs}
        finally:
            conn.close()
