"""Canon indexer and smart hash-cached context packet builder for Team Agent."""

import glob
import hashlib
import json
import os
import re
import unicodedata

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CANON_DIR = os.path.abspath(os.path.expanduser(os.environ.get("AI_BRIDGE_CANON_DIR", os.path.join(BASE_DIR, "canon"))))
CANON_INDEX_PATH = os.path.join(BASE_DIR, "canon_index.json")

ALL_CORE_ROLES = ["world_architect", "power_arbiter", "plot_director", "qc1_logic"]
STYLE_FILES = {
    "master_style.md",
    "description_rules.md",
    "dialouge_rules.md",
    "voice_profile.md",
    "style.md",
}

_STOP_ALIASES = {
    "overview",
    "ideas",
    "rules",
    "the",
    "and",
    "for",
    "arc",
    "arc 1",
    "arc 2",
    "arc 3",
    "ho so",
    "tong quan",
    "quy tac",
    "dia danh",
    "chung toc",
    "nhan vat",
    "trai dat",
    "primordia",
    "vo 1",
    "vo 2",
    "nguoi trai dat",
    "nguoi primordia",
    "vong am thuc tai",
    "tuyen nhan vat",
    "ho so nhan vat",
    "ho so phe",
    "ho so doi",
    "thong tin chung",
    "khong co",
    "nguoi",
    "nhom",
    "hoi",
    "phe",
    "thanh",
    "dao",
    "vuong",
    "sieu",
    "lien",
    "nhung",
    "con",
    "thu",
    "long",
    "duc",
    "tien",
    "nhan",
    "vong",
    "xac",
    "giao",
    "dai",
    "tong",
    "phan",
    "hoi 2",
    "hoi 3",
    "master",
    "characters",
    "places",
    "races",
    "world",
    "tieu",
    "ha",
}

_VIET_TITLES = {
    "giáo sư",
    "giao su",
    "đại giáo chủ",
    "dai giao chu",
    "đội trưởng",
    "doi truong",
}

_PREFIX_PATTERNS = [
    r"^hồ sơ nhân vật\s*:\s*",
    r"^hồ sơ phe[^:]*:\s*",
    r"^hồ sơ đội[^:]*:\s*",
    r"^địa danh trái đất\s*:\s*",
    r"^địa danh primordia\s*:\s*",
    r"^chủng tộc\s*:\s*",
    r"^tuyến nhân vật phụ\s*:\s*",
    r"^premise\s*:\s*",
    r"^style guide\s*:\s*",
    r"^hệ thống sức mạnh(?:\s*\([^)]*\))?\s*:\s*",
    r"^cấu trúc thế giới(?:\s*\([^)]*\))?\s*:\s*",
    r"^kho ý tưởng mở(?:\s*\([^)]*\))?\s*:\s*",
]


def strip_vietnamese_accents(text: str) -> str:
    """Remove Vietnamese diacritics while converting đ/Đ cleanly to d/D."""
    if not text:
        return ""
    replaced = text.replace("đ", "d").replace("Đ", "D")
    nfd = unicodedata.normalize("NFD", replaced)
    stripped = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")
    return unicodedata.normalize("NFC", stripped)


def normalize_for_match(text: str) -> str:
    """Normalize text to lowercase accent-free space-collapsed tokens for matching."""
    no_acc = strip_vietnamese_accents(text or "").lower()
    cleaned = re.sub(r"[_\-/\\|.,:;!?\"'()\[\]{}]+", " ", no_acc)
    return re.sub(r"\s+", " ", cleaned).strip()


def clean_obsidian_wikilinks(text: str) -> str:
    """Convert [[path/file|Display Name]] -> Display Name and [[TenFile]] -> TenFile."""
    if not text:
        return ""

    def _replace(match: re.Match) -> str:
        inner = match.group(1).strip()
        if "|" in inner:
            _, display = inner.split("|", 1)
            return display.strip()
        target = inner.split("#", 1)[0].strip()
        if "/" in target:
            target = target.rsplit("/", 1)[-1].strip()
        return target

    return re.sub(r"\[\[([^\[\]]+)\]\]", _replace, text)


def _slugify(value: str) -> str:
    no_acc = strip_vietnamese_accents(value or "").lower()
    slug = re.sub(r"[^a-z0-9]+", "_", no_acc).strip("_")
    return slug or "canon_doc"


def _add_alias_pair(aliases: list[str], seen: set[str], raw: str) -> None:
    candidate = re.sub(r"\s+", " ", (raw or "").strip(" \t\r\n—–-:|/()[]*'\".,")).lower()
    if not candidate or len(candidate) > 64:
        return
    if candidate.startswith(("không có", "khong co")):
        return
    norm = normalize_for_match(candidate)
    if len(norm) < 3 or norm in _STOP_ALIASES:
        return
    for variant in (candidate, norm):
        v = variant.strip(" .,")
        if v and v not in seen and normalize_for_match(v) not in _STOP_ALIASES:
            seen.add(v)
            aliases.append(v)


def _extract_heading_and_metadata(text: str) -> tuple[str, list[str]]:
    """Extract first H1 heading and key character/place name fields from top lines."""
    h1 = ""
    extra_names: list[str] = []
    lines = text.splitlines()
    for line in lines[:35]:
        stripped = line.strip()
        if not h1 and stripped.startswith("# "):
            h1 = stripped[2:].strip()
        m = re.match(
            r"^\*\s*\*\*(?:Tên đầy đủ|Tên thường gọi|Tên gọi|Tên nhân vật chính|Chủng tộc|Biệt danh)[^:]*:\*\*\s*(.+)$",
            stripped,
            re.IGNORECASE,
        )
        if m:
            val = re.sub(r"\*+", "", m.group(1))
            val = re.sub(r"\([^)]*\)", "", val)
            for part in re.split(r"[,;/|—–]", val):
                extra_names.append(part.strip())
    return h1, extra_names


def _extract_aliases(rel_path: str, text: str) -> list[str]:
    """Generate both accented and unaccented aliases from filename, heading, and metadata."""
    aliases: list[str] = []
    seen: set[str] = set()

    stem = os.path.splitext(os.path.basename(rel_path))[0]
    stem_words = stem.replace("_", " ").replace("-", " ").strip()
    _add_alias_pair(aliases, seen, stem_words)

    rel_lower = rel_path.replace("\\", "/").lower()
    is_char_doc = ("characters/" in rel_lower) or ("references/characters/" in rel_lower)

    h1, extra_names = _extract_heading_and_metadata(text)
    if h1:
        cleaned_h1 = h1
        for pat in _PREFIX_PATTERNS:
            cleaned_h1 = re.sub(pat, "", cleaned_h1, flags=re.IGNORECASE).strip()
        for segment in re.split(r"[—–\-/|()]", cleaned_h1):
            seg = segment.strip()
            if not seg:
                continue
            for title in _VIET_TITLES:
                if seg.lower().startswith(title + " "):
                    _add_alias_pair(aliases, seen, seg[len(title) :].strip())
            _add_alias_pair(aliases, seen, seg)

    for name in extra_names:
        _add_alias_pair(aliases, seen, name)

    if is_char_doc and "overview" not in stem_words.lower():
        stem_parts = stem_words.split()
        if len(stem_parts) >= 2 and len(stem_parts[0]) >= 4:
            if stem_parts[0].lower() not in {"exorcist", "resistance", "scavenger", "silva", "the", "character"}:
                _add_alias_pair(aliases, seen, stem_parts[0])
        elif len(stem_parts) == 1 and len(stem_parts[0]) >= 4:
            _add_alias_pair(aliases, seen, stem_parts[0])
        # For Vietnamese 3-word names like "tieu truong sinh" or "ha linh an", also add given name ("truong sinh", "linh an")
        if len(stem_parts) == 3 and all(len(p) >= 2 for p in stem_parts):
            _add_alias_pair(aliases, seen, " ".join(stem_parts[1:]))

    return aliases


def _classify_entry(rel_path: str) -> tuple[str, list[str], bool]:
    """Assign (category, roles, always_on) based on canon path conventions."""
    norm_rel = rel_path.replace("\\", "/")
    lower_rel = norm_rel.lower()
    fname = os.path.basename(norm_rel).lower()

    if norm_rel == "premise.md":
        return "world", list(ALL_CORE_ROLES), True
    if norm_rel == "world_building/world_overview.md":
        return "world", ["world_architect", "plot_director", "qc1_logic"], True
    if norm_rel == "power_system/master_power_system.md":
        return "power_system", ["power_arbiter", "qc1_logic"], True

    if fname in STYLE_FILES or lower_rel.startswith("voice_profiles/"):
        return "style", ["qc2_stylist"], False

    if lower_rel.startswith("references/"):
        if lower_rel.startswith("references/power_system/"):
            return "reference", ["power_arbiter", "qc1_logic"], False
        if lower_rel.startswith("references/characters/"):
            return "reference", list(ALL_CORE_ROLES), False
        if lower_rel.startswith("references/world/"):
            return "reference", ["world_architect", "plot_director", "qc1_logic"], False
        return "reference", ["plot_director", "world_architect"], False

    if lower_rel.startswith("power_system/"):
        return "power_system", ["power_arbiter", "qc1_logic"], False

    if lower_rel.startswith("characters/") or fname == "character_rules.md":
        return "character", list(ALL_CORE_ROLES), False

    if lower_rel.startswith("places/"):
        return "place", ["world_architect", "plot_director", "qc1_logic"], False

    if lower_rel.startswith("races/"):
        return "race", ["world_architect", "plot_director", "qc1_logic"], False

    if lower_rel.startswith("world_building/"):
        return "world", ["world_architect", "plot_director", "qc1_logic"], False

    if fname == "information_reveal_rules.md":
        return "world", ["plot_director", "qc1_logic", "qc2_stylist"], False

    return "world", list(ALL_CORE_ROLES), False


def rebuild_canon_index(
    canon_dir: str = CANON_DIR,
    index_path: str = CANON_INDEX_PATH,
) -> list[dict]:
    """Scan all .md files in canon_dir (read-only) and write canon_index.json."""
    if not os.path.isdir(canon_dir):
        raise FileNotFoundError(f"Canon directory not found: {canon_dir}")

    md_files = sorted(glob.glob(os.path.join(canon_dir, "**", "*.md"), recursive=True))
    stem_counts: dict[str, int] = {}
    for path in md_files:
        stem = _slugify(os.path.splitext(os.path.basename(path))[0])
        stem_counts[stem] = stem_counts.get(stem, 0) + 1

    entries: list[dict] = []
    used_ids: set[str] = set()

    for abs_path in md_files:
        rel_path = os.path.relpath(abs_path, canon_dir)
        stem = _slugify(os.path.splitext(os.path.basename(abs_path))[0])
        if stem_counts[stem] > 1 or stem == "overview":
            parent = _slugify(os.path.basename(os.path.dirname(abs_path)))
            entry_id = f"{parent}_{stem}" if parent and parent != "canon" else stem
        else:
            entry_id = stem

        if entry_id in used_ids:
            entry_id = _slugify(os.path.splitext(rel_path)[0])
        used_ids.add(entry_id)

        with open(abs_path, "r", encoding="utf-8") as fh:
            raw_text = fh.read()

        category, roles, always_on = _classify_entry(rel_path)
        aliases = _extract_aliases(rel_path, raw_text)

        entries.append(
            {
                "id": entry_id,
                "path": abs_path,
                "category": category,
                "aliases": aliases,
                "roles": roles,
                "always_on": always_on,
            }
        )

    parent_dir = os.path.dirname(os.path.abspath(index_path))
    if parent_dir:
        os.makedirs(parent_dir, exist_ok=True)
    with open(index_path, "w", encoding="utf-8") as fh:
        json.dump(entries, fh, ensure_ascii=False, indent=2)

    return entries


def load_canon_index(
    index_path: str = CANON_INDEX_PATH,
    canon_dir: str = CANON_DIR,
) -> list[dict]:
    """Load canon_index.json, rebuilding it automatically if missing or invalid."""
    if not os.path.exists(index_path):
        return rebuild_canon_index(canon_dir=canon_dir, index_path=index_path)
    try:
        with open(index_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and isinstance(data.get("entries"), list):
            return data["entries"]
    except Exception:
        pass
    return rebuild_canon_index(canon_dir=canon_dir, index_path=index_path)


def _score_entry_match(entry: dict, prompt_raw_lower: str, prompt_norm: str) -> tuple[int, int]:
    """Return (matched_alias_count, max_alias_length) for prompt against entry aliases."""
    hit_count = 0
    max_len = 0
    seen_norm: set[str] = set()
    for alias in entry.get("aliases") or []:
        alias_norm = normalize_for_match(alias)
        if not alias_norm or alias_norm in seen_norm:
            continue
        pattern = r"(?<!\w)" + re.escape(alias_norm) + r"(?!\w)"
        matched = bool(re.search(pattern, prompt_norm))
        if not matched:
            alias_low = (alias or "").lower().strip()
            if alias_low:
                matched = bool(re.search(r"(?<!\w)" + re.escape(alias_low) + r"(?!\w)", prompt_raw_lower))
        if matched:
            seen_norm.add(alias_norm)
            hit_count += 1
            if len(alias_norm) > max_len:
                max_len = len(alias_norm)
    return hit_count, max_len


def build_context_packet(
    role: str,
    prompt: str,
    loaded_hashes: dict = None,
    max_chars: int = 36000,
    max_files: int = 5,
    index_path: str = CANON_INDEX_PATH,
    canon_dir: str = CANON_DIR,
) -> dict:
    """
    Build a deduplicated, hash-cached canon context packet for a specific role and prompt.

    Returns:
        {
            "packet_text": str,
            "files_used": list[str],
            "skipped_cached": list[str],
            "new_hashes": dict,
            "warnings": list[str],
        }
    """
    loaded = dict(loaded_hashes or {})
    entries = load_canon_index(index_path=index_path, canon_dir=canon_dir)

    prompt_raw_lower = (prompt or "").lower()
    prompt_norm = normalize_for_match(prompt or "")

    always_on_entries: list[dict] = []
    scored_matches: list[tuple[tuple[int, int], dict]] = []

    for entry in entries:
        roles = entry.get("roles") or []
        if role and role not in roles:
            continue
        if entry.get("always_on"):
            always_on_entries.append(entry)
            continue
        hits, max_len = _score_entry_match(entry, prompt_raw_lower, prompt_norm)
        if hits > 0:
            scored_matches.append(((hits, max_len), entry))

    scored_matches.sort(key=lambda item: (item[0][0], item[0][1]), reverse=True)
    matched_entries = [entry for _, entry in scored_matches[: max(0, int(max_files))]]

    selected: list[dict] = []
    seen_paths: set[str] = set()
    # Ưu tiên các file khớp trực tiếp với prompt trước, sau đó mới bổ sung always_on
    for entry in matched_entries + always_on_entries:
        p = entry.get("path")
        if p and p not in seen_paths:
            seen_paths.add(p)
            selected.append(entry)

    blocks: list[str] = []
    files_used: list[str] = []
    skipped_cached: list[str] = []
    new_hashes: dict[str, str] = {}
    warnings: list[str] = []
    total_chars = 0
    separator = "\n\n---\n\n"

    for entry in selected:
        path = entry["path"]
        filename = os.path.basename(path)
        if not os.path.exists(path):
            warnings.append(f"Không tìm thấy file canon: {path}")
            continue

        with open(path, "r", encoding="utf-8") as fh:
            raw_text = fh.read()

        clean_text = clean_obsidian_wikilinks(raw_text).strip()
        sha1 = hashlib.sha1(clean_text.encode("utf-8")).hexdigest()

        if loaded.get(path) == sha1:
            skipped_cached.append(path)
            continue

        if path in loaded:
            header = f"[CẬP NHẬT CANON MỚI NHẤT — THAY THẾ BẢN CŨ: {filename}]"
        else:
            header = f"[CANON: {filename}]"

        block = f"{header}\n{clean_text}"
        added_len = len(block) + (len(separator) if blocks else 0)

        if max_chars is not None and max_chars > 0 and (total_chars + added_len) > max_chars:
            if not blocks:
                blocks.append(block)
                files_used.append(path)
                new_hashes[path] = sha1
                total_chars += added_len
                warnings.append(
                    f"Cảnh báo max_chars ({total_chars} > {max_chars}): "
                    f"file '{filename}' vượt trần nhưng vẫn giữ nguyên vẹn (không cắt lặng lẽ)."
                )
            else:
                warnings.append(
                    f"Vượt giới hạn max_chars ({max_chars}): đã dừng nạp thêm '{filename}' "
                    f"({len(block)} ký tự, tổng nếu thêm = {total_chars + added_len}) thay vì cắt lặng lẽ."
                )
            continue

        blocks.append(block)
        files_used.append(path)
        new_hashes[path] = sha1
        total_chars += added_len

    return {
        "packet_text": separator.join(blocks),
        "files_used": files_used,
        "skipped_cached": skipped_cached,
        "new_hashes": new_hashes,
        "warnings": warnings,
    }
