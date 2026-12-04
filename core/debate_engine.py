"""Structured QC output parser and multi-round debate/review engine."""

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
import inspect
import os
import re

from core.context_builder import build_context_packet

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SHARED_DIR = os.path.join(BASE_DIR, "shared_memory")
CONSENSUS_FILE = os.path.join(SHARED_DIR, "CONSENSUS_PLAN.md")

QC_ROLES = {"qc1_logic", "qc2_stylist", "power_arbiter"}
CREATIVE_ROLES = ["plot_director", "world_architect"]
RETRY_FORMAT_PROMPT = (
    "Vui lòng trả lời đúng khung ## VERDICT / ## ISSUES / ## PROPOSED_CHANGES, không thêm lời dẫn."
)

_SECTION_RE = re.compile(
    r"(?im)^\s*(?:#{1,4}\s*|\*{1,2}\s*)?"
    r"(VERDICT|ISSUES|PROPOSED[_\s]+CHANGES|OPEN[_\s]+QUESTIONS)"
    r"(?:\s*\*{1,2})?\s*(?::\s*(.*))?$"
)
_VERDICT_VALUE_RE = re.compile(r"\b(PASS|REVISE|BLOCK)\b", re.IGNORECASE)
_ISSUE_LINE_RE = re.compile(
    r"^\s*(?:[-*+]|\d+[.)])?\s*"
    r"\[\s*(high|med|medium|low)\s*\]\s*"
    r"(?:\[\s*ref\s*:\s*([^\]]+)\]\s*)?"
    r"(.+)$",
    re.IGNORECASE,
)
_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s*")


def build_qc_format_instruction() -> str:
    """Return strict structured output instructions for QC/arbiter roles in review mode."""
    return (
        "BẮT BUỘC phản hồi theo đúng khung sau (không thêm lời dẫn thừa):\n"
        "## VERDICT: PASS | REVISE | BLOCK\n"
        "## ISSUES\n"
        "- [high|med|low] [ref: <chương/canon>] <mô tả lỗi cụ thể>\n"
        "## PROPOSED_CHANGES\n"
        "- <đề xuất chỉnh sửa cụ thể>\n"
        "## OPEN_QUESTIONS\n"
        "- <câu hỏi cần tác giả chốt nếu có>"
    )


def _clean_bullet_line(line: str) -> str:
    cleaned = _BULLET_PREFIX_RE.sub("", line or "").strip()
    if cleaned in {"---", "***"}:
        return ""
    return cleaned


def _normalize_severity(raw: str) -> str:
    val = (raw or "").strip().lower()
    if val == "medium":
        return "med"
    if val in {"high", "med", "low"}:
        return val
    return "med"


def parse_structured_output(text: str) -> dict:
    """
    Parse structured QC response into verdict, issues, proposed_changes, and open_questions.

    Tolerates whitespace variations, markdown headers (## VERDICT:) and bold (**VERDICT:**).
    """
    raw = (text or "").replace(r"\[", "[").replace(r"\]", "]").replace(r"\_", "_")
    verdict = None
    issues: list[dict] = []
    proposed_changes: list[str] = []
    open_questions: list[str] = []

    current_section = None
    for line in raw.splitlines():
        sec_match = _SECTION_RE.match(line)
        if sec_match:
            sec_name = re.sub(r"\s+", "_", sec_match.group(1).upper())
            inline_val = (sec_match.group(2) or "").strip()
            current_section = sec_name
            if sec_name == "VERDICT" and inline_val:
                vm = _VERDICT_VALUE_RE.search(inline_val)
                if vm:
                    verdict = vm.group(1).upper()
            continue

        stripped = line.strip()
        if not stripped:
            continue

        if current_section == "VERDICT":
            if verdict is None:
                vm = _VERDICT_VALUE_RE.search(stripped)
                if vm:
                    verdict = vm.group(1).upper()
            continue

        if current_section == "ISSUES":
            im = _ISSUE_LINE_RE.match(stripped)
            if im:
                issues.append(
                    {
                        "severity": _normalize_severity(im.group(1)),
                        "ref": (im.group(2) or "").strip(),
                        "text": im.group(3).strip(),
                    }
                )
            else:
                item = _clean_bullet_line(stripped)
                if item and item.lower() not in {"không có", "none", "n/a", "không"}:
                    issues.append({"severity": "med", "ref": "", "text": item})
            continue

        if current_section == "PROPOSED_CHANGES":
            item = _clean_bullet_line(stripped)
            if item and item.lower() not in {"không có", "none", "n/a", "không"}:
                proposed_changes.append(item)
            continue

        if current_section == "OPEN_QUESTIONS":
            item = _clean_bullet_line(stripped)
            if item and item.lower() not in {"không có", "none", "n/a", "không"}:
                open_questions.append(item)
            continue

    if verdict is None:
        fallback_vm = re.search(
            r"(?im)(?:^|\n)\s*(?:#{1,4}\s*|\*{1,2})?\s*VERDICT\s*(?:\*{1,2})?\s*[:\-]\s*\**\s*(PASS|REVISE|BLOCK)\b",
            raw,
        )
        if fallback_vm:
            verdict = fallback_vm.group(1).upper()

    return {
        "verdict": verdict,
        "issues": issues,
        "proposed_changes": proposed_changes,
        "open_questions": open_questions,
        "has_valid_structure": verdict is not None,
    }


def _invoke_ask(ask_fn, role: str, prompt: str, note: str = None, topic: str = "Chung") -> str:
    """Call ask_fn (bridge.ask_one or mock) safely and return text answer."""
    kwargs = {}
    try:
        sig = inspect.signature(ask_fn)
        params = sig.parameters
        accepts_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if accepts_varkw or "note" in params:
            kwargs["note"] = note
        if accepts_varkw or "topic" in params:
            kwargs["topic"] = topic
    except (TypeError, ValueError):
        kwargs = {"note": note, "topic": topic}

    res = ask_fn(role, prompt, **kwargs) if kwargs else ask_fn(role, prompt)
    if isinstance(res, dict):
        if res.get("ok") is False and not res.get("answer"):
            err = res.get("error") or "Unknown error"
            return f"[ERROR] {err}"
        return (res.get("answer") or "").strip()
    return str(res or "").strip()


def _notify(note_fn, agent: str, note: str, status: str = None) -> None:
    if note_fn is None:
        return
    try:
        sig = inspect.signature(note_fn)
        params = sig.parameters
        accepts_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        if accepts_varkw or "status" in params:
            note_fn(agent, note, status=status)
        else:
            note_fn(agent, note)
    except Exception:
        pass


def _attach_canon(
    role: str,
    user_prompt: str,
    with_canon: bool,
    loaded_hashes_by_role: dict[str, dict],
) -> str:
    if not with_canon:
        return user_prompt
    role_hashes = loaded_hashes_by_role.setdefault(role, {})
    pkt = build_context_packet(role=role, prompt=user_prompt, loaded_hashes=role_hashes)
    if pkt.get("new_hashes"):
        role_hashes.update(pkt["new_hashes"])
    packet_text = (pkt.get("packet_text") or "").strip()
    if not packet_text:
        return user_prompt
    return f"{packet_text}\n\n---\n\n{user_prompt}"


def _write_consensus_file(content: str, consensus_path: str = CONSENSUS_FILE) -> str:
    parent = os.path.dirname(os.path.abspath(consensus_path))
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(consensus_path, "w", encoding="utf-8") as fh:
        fh.write(content)
    return consensus_path


def _ask_qc_with_retry(
    qc_role: str,
    qc_prompt: str,
    topic: str,
    round_num: int,
    with_canon: bool,
    loaded_hashes_by_role: dict[str, dict],
    ask_fn,
) -> tuple[str, dict]:
    full_prompt = _attach_canon(qc_role, qc_prompt, with_canon, loaded_hashes_by_role)
    raw = _invoke_ask(
        ask_fn,
        qc_role,
        full_prompt,
        note=f"QC Round {round_num}",
        topic=topic,
    )
    parsed = parse_structured_output(raw)
    if not parsed["has_valid_structure"]:
        raw_retry = _invoke_ask(
            ask_fn,
            qc_role,
            RETRY_FORMAT_PROMPT,
            note=f"QC Round {round_num} (nhắc định dạng)",
            topic=topic,
        )
        parsed_retry = parse_structured_output(raw_retry)
        if parsed_retry["has_valid_structure"] or raw_retry:
            raw = raw_retry
            parsed = parsed_retry
    return raw, parsed


def _format_issues_for_revision(qc_results: dict[str, dict]) -> str:
    lines = ["CÁC VẤN ĐỀ & ĐỀ XUẤT CẦN CHỈNH SỬA TỪ QC:"]
    for qrole, parsed in qc_results.items():
        lines.append(f"\n### [{qrole}] VERDICT: {parsed.get('verdict') or 'UNKNOWN'}")
        issues = parsed.get("issues") or []
        if issues:
            lines.append("ISSUES:")
            for iss in issues:
                ref_tag = f" [ref: {iss['ref']}]" if iss.get("ref") else ""
                lines.append(f"- [{iss['severity']}]{ref_tag} {iss['text']}")
        changes = parsed.get("proposed_changes") or []
        if changes:
            lines.append("PROPOSED_CHANGES:")
            for ch in changes:
                lines.append(f"- {ch}")
    return "\n".join(lines)


def _run_brainstorm(
    topic: str,
    prompt: str,
    roles: list[str],
    with_canon: bool,
    ask_fn,
    note_fn,
    consensus_path: str,
) -> dict:
    brainstorm_roles = roles or ["world_architect", "power_arbiter", "plot_director"]
    loaded_hashes_by_role: dict[str, dict] = {}
    proposals: dict[str, str] = {}

    _notify(note_fn, "orchestrator", f"Bắt đầu Brainstorm '{topic}' với {len(brainstorm_roles)} vai", "working")

    def _ask_member(r: str) -> tuple[str, str]:
        prepared = _attach_canon(r, prompt, with_canon, loaded_hashes_by_role)
        ans = _invoke_ask(ask_fn, r, prepared, note=f"Brainstorm: {topic}", topic=topic)
        return r, ans

    with ThreadPoolExecutor(max_workers=max(1, len(brainstorm_roles))) as pool:
        futs = {pool.submit(_ask_member, r): r for r in brainstorm_roles}
        for fut in as_completed(futs):
            r, ans = fut.result()
            proposals[r] = ans

    ordered_proposals = {r: proposals.get(r, "") for r in brainstorm_roles}
    synthesis_parts = [
        f"CHỦ ĐỀ BRAINSTORM: {topic}",
        f"ĐỀ BÀI GỐC:\n{prompt}",
        "TỔNG HỢP Ý KIẾN CÁC VAI:",
    ]
    for r in brainstorm_roles:
        synthesis_parts.append(f"## [{r}]\n{ordered_proposals[r]}")
    synthesis_parts.append(
        "Hãy soi lỗi logic, mâu thuẫn canon hoặc lỗ hổng cân bằng từ bản tổng hợp trên.\n"
        + build_qc_format_instruction()
    )
    qc_prompt = "\n\n".join(synthesis_parts)

    qc_raw, qc_parsed = _ask_qc_with_retry(
        qc_role="qc1_logic",
        qc_prompt=qc_prompt,
        topic=topic,
        round_num=1,
        with_canon=with_canon,
        loaded_hashes_by_role=loaded_hashes_by_role,
        ask_fn=ask_fn,
    )

    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    md_lines = [
        f"# BÁO CÁO BRAINSTORM: {topic}",
        "",
        f"- **Thời gian:** `{ts}`",
        f"- **Chế độ:** `brainstorm`",
        f"- **Thành viên tham gia:** {', '.join(brainstorm_roles)} + qc1_logic",
        f"- **QC Verdict:** `{qc_parsed.get('verdict') or 'N/A'}`",
        "",
        "---",
        "",
        "## 1. ĐỀ BÀI GỐC",
        prompt,
        "",
        "## 2. ĐÓNG GÓP TỪ CÁC VAI",
    ]
    for r in brainstorm_roles:
        md_lines.extend(["", f"### [{r}]", ordered_proposals[r] or "*(Trống)*"])

    md_lines.extend(["", "---", "", "## 3. THẨM ĐỊNH LOGIC (qc1_logic)", "", qc_raw or "*(Trống)*", ""])
    saved_path = _write_consensus_file("\n".join(md_lines), consensus_path=consensus_path)
    _notify(note_fn, "orchestrator", f"Hoàn tất Brainstorm '{topic}' -> CONSENSUS_PLAN.md", "idle")

    return {
        "ok": True,
        "mode": "brainstorm",
        "topic": topic,
        "status": qc_parsed.get("verdict") or "DONE",
        "proposals": ordered_proposals,
        "qc_review": qc_parsed,
        "qc_raw": qc_raw,
        "consensus_file": saved_path,
        "rounds": 1,
        "disagreement": False,
    }


def _run_review(
    topic: str,
    prompt: str,
    roles: list[str],
    max_rounds: int,
    with_canon: bool,
    ask_fn,
    note_fn,
    consensus_path: str,
) -> dict:
    requested_roles = list(roles or ["qc1_logic"])
    qc_roles = [r for r in requested_roles if r in QC_ROLES] or ["qc1_logic"]
    creative_candidates = [r for r in requested_roles if r not in QC_ROLES]
    creative_role = creative_candidates[0] if creative_candidates else "plot_director"

    loaded_hashes_by_role: dict[str, dict] = {}
    current_draft = prompt
    history: list[dict] = []
    last_qc_parsed: dict[str, dict] = {}
    last_qc_raw: dict[str, str] = {}

    total_rounds = max(1, int(max_rounds))
    for round_num in range(1, total_rounds + 1):
        _notify(note_fn, "orchestrator", f"Review '{topic}' — Vòng {round_num}/{total_rounds}", "working")

        qc_prompt = (
            f"CHỦ ĐỀ: {topic}\nVÒNG THẨM ĐỊNH: {round_num}/{total_rounds}\n\n"
            f"NỘI DUNG CẦN KIỂM TRA:\n{current_draft}\n\n"
            + build_qc_format_instruction()
        )

        round_parsed: dict[str, dict] = {}
        round_raw: dict[str, str] = {}
        for qrole in qc_roles:
            raw_ans, parsed = _ask_qc_with_retry(
                qc_role=qrole,
                qc_prompt=qc_prompt,
                topic=topic,
                round_num=round_num,
                with_canon=with_canon,
                loaded_hashes_by_role=loaded_hashes_by_role,
                ask_fn=ask_fn,
            )
            round_raw[qrole] = raw_ans
            round_parsed[qrole] = parsed

        last_qc_parsed = round_parsed
        last_qc_raw = round_raw

        all_pass = all(p.get("verdict") == "PASS" for p in round_parsed.values())
        has_high_issue = any(
            iss.get("severity") == "high"
            for p in round_parsed.values()
            for iss in (p.get("issues") or [])
        )

        round_entry = {
            "round": round_num,
            "draft": current_draft,
            "qc_raw": round_raw,
            "qc_parsed": round_parsed,
            "revision": None,
        }

        if all_pass and not has_high_issue:
            history.append(round_entry)
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            md_lines = [
                f"# BIÊN BẢN ĐỒNG THUẬN REVIEW: {topic}",
                "",
                f"- **Thời gian:** `{ts}`",
                f"- **Trạng thái:** **PASS (Đồng thuận tại vòng {round_num}/{total_rounds})**",
                f"- **QC tham gia:** {', '.join(qc_roles)}",
                "",
                "---",
                "",
                "## BẢN CHỐT CUỐI CÙNG",
                current_draft,
                "",
                "## KẾT QUẢ QC",
            ]
            for qrole in qc_roles:
                md_lines.extend(["", f"### [{qrole}]", round_raw.get(qrole, "")])
            saved_path = _write_consensus_file("\n".join(md_lines), consensus_path=consensus_path)
            _notify(note_fn, "orchestrator", f"Review '{topic}' ĐẠT PASS ở vòng {round_num}", "idle")
            return {
                "ok": True,
                "mode": "review",
                "topic": topic,
                "status": "PASS",
                "rounds": round_num,
                "disagreement": False,
                "final_draft": current_draft,
                "qc_results": round_parsed,
                "history": history,
                "consensus_file": saved_path,
            }

        if round_num < total_rounds:
            issue_brief = _format_issues_for_revision(round_parsed)
            rev_prompt = (
                f"CHỦ ĐỀ: {topic}\n"
                f"Hãy chỉnh sửa phương án/bản thảo dựa CHỈ trên danh sách lỗi và đề xuất bên dưới.\n\n"
                f"{issue_brief}\n\n"
                f"BẢN HIỆN TẠI:\n{current_draft}"
            )
            prepared_rev = _attach_canon(creative_role, rev_prompt, with_canon, loaded_hashes_by_role)
            revised = _invoke_ask(
                ask_fn,
                creative_role,
                prepared_rev,
                note=f"Chỉnh sửa theo QC vòng {round_num}",
                topic=topic,
            )
            round_entry["revision"] = revised
            history.append(round_entry)
            if revised:
                current_draft = revised
        else:
            history.append(round_entry)

    unresolved_issues: list[dict] = []
    for qrole, parsed in last_qc_parsed.items():
        for iss in parsed.get("issues") or []:
            unresolved_issues.append({"role": qrole, **iss})

    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    md_lines = [
        f"# BIÊN BẢN REVIEW CHƯA ĐỒNG THUẬN: {topic}",
        "",
        f"- **Thời gian:** `{ts}`",
        f"- **Trạng thái:** **CHƯA ĐỒNG THUẬN SAU {total_rounds} VÒNG**",
        f"- **Phía sáng tác:** `{creative_role}`",
        f"- **Phía kiểm soát:** {', '.join(qc_roles)}",
        "",
        "---",
        "",
        "## ĐIỂM BẤT ĐỒNG CẦN TÁC GIẢ CHỐT",
        "",
        f"### Lập trường phía sáng tác ({creative_role}):",
        current_draft or "*(Trống)*",
        "",
        "### Lập trường phía kiểm soát (QC):",
    ]
    for qrole in qc_roles:
        verdict_val = last_qc_parsed.get(qrole, {}).get("verdict") or "INVALID_FORMAT"
        md_lines.extend([f"#### [{qrole}] — VERDICT: `{verdict_val}`", last_qc_raw.get(qrole, "") or "*(Trống)*", ""])

    md_lines.append("### Danh sách Issue còn tồn đọng:")
    if unresolved_issues:
        for iss in unresolved_issues:
            ref_tag = f" [ref: {iss['ref']}]" if iss.get("ref") else ""
            md_lines.append(f"- [{iss['severity']}] ({iss['role']}){ref_tag} {iss['text']}")
    else:
        md_lines.append("- *(QC chưa trả về PASS hoặc sai định dạng structured output)*")

    saved_path = _write_consensus_file("\n".join(md_lines), consensus_path=consensus_path)
    _notify(note_fn, "orchestrator", f"Review '{topic}' còn bất đồng sau {total_rounds} vòng", "idle")

    return {
        "ok": True,
        "mode": "review",
        "topic": topic,
        "status": "DISAGREEMENT",
        "rounds": total_rounds,
        "disagreement": True,
        "final_draft": current_draft,
        "qc_results": last_qc_parsed,
        "unresolved_issues": unresolved_issues,
        "history": history,
        "consensus_file": saved_path,
    }


def run_debate(
    topic: str,
    prompt: str,
    mode: str = "brainstorm",
    roles: list = None,
    max_rounds: int = 3,
    with_canon: bool = True,
    ask_fn=None,
    note_fn=None,
    consensus_path: str = CONSENSUS_FILE,
) -> dict:
    """
    Orchestrate multi-agent brainstorm or structured QC review loop.

    Lazy-imports bridge.ask_one when ask_fn is not provided.
    """
    if ask_fn is None:
        from bridge import ask_one as _bridge_ask_one

        ask_fn = _bridge_ask_one

    norm_mode = (mode or "brainstorm").strip().lower()
    if norm_mode == "review":
        return _run_review(
            topic=topic,
            prompt=prompt,
            roles=roles,
            max_rounds=max_rounds,
            with_canon=with_canon,
            ask_fn=ask_fn,
            note_fn=note_fn,
            consensus_path=consensus_path,
        )
    if norm_mode == "brainstorm":
        return _run_brainstorm(
            topic=topic,
            prompt=prompt,
            roles=roles,
            with_canon=with_canon,
            ask_fn=ask_fn,
            note_fn=note_fn,
            consensus_path=consensus_path,
        )
    raise ValueError(f"Unsupported debate mode: {mode}")
