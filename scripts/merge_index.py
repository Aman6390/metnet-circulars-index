#!/usr/bin/env python3
"""
Deterministic, idempotent index merger for `Aman6390/metnet-circulars-index`.
Reads off-tree batch updates JSON, loads fresh `circulars_ai_index.json`,
merges entries without Git rebase conflicts (priority: `gemini_*` > fallback,
then newer `indexed_at`), and writes both canonical and legacy mirror paths.
"""

import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CANONICAL_INDEX = os.path.join(REPO_ROOT, "circulars_ai_index.json")
MIRROR_INDEX = os.path.join(REPO_ROOT, "data", "circulars_ai_index.json")


def normalize_title(title: str) -> str:
    return re.sub(r"[^a-zA-Z0-9\u0900-\u097F]", "", (title or "").lower()).strip()


def normalize_date(date_str: str) -> str:
    s = (date_str or "").strip()
    if not s:
        return ""
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%Y-%m-%d", "%Y/%m/%d", "%d-%b-%Y", "%d %b %Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    m = re.search(r"(\d{2})[-/](\d{2})[-/](\d{4})", s)
    if m:
        return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"
    return ""


def canonical_url_path(url: str) -> str:
    u = (url or "").strip()
    if not u:
        return ""
    try:
        parsed = urlsplit(u)
        path = unquote(parsed.path or "").strip().lower()
        path = re.sub(r"/+", "/", path).rstrip("/")
        if parsed.query:
            q_items = [
                (k.lower(), v.strip())
                for k, v in parse_qsl(parsed.query, keep_blank_values=False)
                if k.lower() not in {"jsessionid", "phpsessid", "v", "_", "ts"}
            ]
            q_items.sort()
            if q_items:
                return f"{path}?{urlencode(q_items)}"
        return path
    except Exception:
        return u.lower()


def compute_doc_key(url: str, title: str = "", date: str = "") -> str:
    cpath = canonical_url_path(url)
    if cpath:
        return hashlib.sha256(cpath.encode("utf-8")).hexdigest()[:16]
    ndate = normalize_date(date)
    ntitle = normalize_title(title)
    return hashlib.sha256(f"title:{ntitle}|{ndate}".encode("utf-8")).hexdigest()[:16]


def _entry_rank(entry: dict) -> tuple[int, str]:
    src = str(entry.get("source", "")).lower()
    is_gemini = 1 if src.startswith("gemini") and len(str(entry.get("summary_en", "")).strip()) >= 30 else 0
    return (is_gemini, str(entry.get("indexed_at", "")))


def _enrich_keys(entry: dict) -> dict:
    out = dict(entry)
    url = str(out.get("url", "")).strip()
    title = str(out.get("title", "")).strip()
    date = str(out.get("date", "")).strip()
    cpath = canonical_url_path(url)
    dkey = compute_doc_key(url, title, date)
    ndate = normalize_date(date)
    ntitle = normalize_title(title)
    if not out.get("id"):
        out["id"] = dkey
    out["doc_key"] = dkey
    if cpath:
        out["url_hash"] = hashlib.sha256(cpath.encode("utf-8")).hexdigest()[:16]
    if ntitle and ndate:
        out["norm_title_date"] = f"{ntitle}|{ndate}"
    return out


def load_canonical_index() -> dict:
    for p in (CANONICAL_INDEX, MIRROR_INDEX):
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if isinstance(data, dict) and isinstance(data.get("circulars"), dict):
                    return data
            except Exception:
                pass
    return {
        "version": 1,
        "last_updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "enable_ai_index": True,
        "circulars": {},
    }


def save_canonical_and_mirror(data: dict):
    data["last_updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for p in (CANONICAL_INDEX, MIRROR_INDEX):
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)


def merge_updates(updates_path: str) -> int:
    with open(updates_path, "r", encoding="utf-8") as f:
        raw = json.load(f)

    updates_list = list(raw.values()) if isinstance(raw, dict) else list(raw)
    index = load_canonical_index()
    circulars: dict = index.setdefault("circulars", {})

    url_hash_to_cid: dict[str, str] = {}
    for cid, existing in list(circulars.items()):
        if isinstance(existing, dict):
            enriched = _enrich_keys(existing)
            circulars[cid] = enriched
            uh = enriched.get("url_hash", "")
            if uh:
                url_hash_to_cid[uh] = cid

    applied = 0
    for item in updates_list:
        if not isinstance(item, dict) or not item.get("title"):
            continue
        candidate = _enrich_keys(item)
        uh = candidate.get("url_hash", "")
        target_cid = url_hash_to_cid.get(uh) or candidate.get("doc_key") or candidate.get("id")
        if not target_cid:
            continue

        existing = circulars.get(target_cid)
        if existing is None or _entry_rank(candidate) >= _entry_rank(existing):
            candidate["id"] = target_cid
            circulars[target_cid] = candidate
            if uh:
                url_hash_to_cid[uh] = target_cid
            applied += 1

    save_canonical_and_mirror(index)
    print(f"[✓] Merged {applied} updates into index ({len(circulars)} total circulars).")
    return applied


def main():
    if len(sys.argv) < 2:
        print("Usage: merge_index.py <updates_json_path>")
        sys.exit(1)
    merge_updates(sys.argv[1])


if __name__ == "__main__":
    main()
