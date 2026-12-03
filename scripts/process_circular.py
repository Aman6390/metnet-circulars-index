#!/usr/bin/env python3
"""
Git AI Circular Processor & Self-Healing Batch Worker
-----------------------------------------------------
Never writes directly to repo-tracked JSON files or closes issues before push.
Writes:
  - Batch upserts -> /tmp/batch_updates.json (applied atomically by scripts/merge_index.py)
  - Deferred ACKs -> /tmp/ack_actions.json (executed ONLY after `git push` exits 0)
"""

import argparse
import base64
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

import requests

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO_ROOT, "scripts"))

from merge_index import (  # noqa: E402
    compute_doc_key,
    load_canonical_index,
    canonical_url_path,
)

INDEX_REPO = os.environ.get("GITHUB_REPOSITORY", "Aman6390/metnet-circulars-index")
STAGING_REPO = os.environ.get("STAGING_REPO", "Aman6390/metnet-scout-staging")
STAGING_RELEASE_TAG = "staging-inbox"

HINDI_SCIENTIST_MAP = {
    "b": ["b", "बी", "ख"],
    "c": ["c", "सी", "ग"],
    "d": ["d", "डी", "घ"],
    "e": ["e", "ई"],
    "f": ["f", "एफ"],
    "g": ["g", "जी"],
    "h": ["h", "एच"],
}

FALLBACK_VIP_KEYWORDS = [
    "seniority", "promotion", "macp", "modified acp", "wmo vacancy",
    "transfer", "posting", "working arrangement", "lacd", "recruitment",
    "cadre review", "disciplinary", "deputation", "roster", "training course",
]


def detect_imd_cadre(title: str) -> str:
    t = title.lower()
    cadres = []

    for g in ["b", "c", "d", "e", "f", "g", "h"]:
        reg = re.compile(r"(?:sc|scientist)[.\s-]*['\"]?\s*" + g + r"\b['\"]?", re.IGNORECASE)
        hindi_variants = HINDI_SCIENTIST_MAP.get(g, [g])
        hindi_match = any(f"वैज्ञानिक {h}" in t or f"वैज्ञानिक '{h}'" in t for h in hindi_variants)
        if reg.search(t) or hindi_match:
            cadres.append(f"Scientist {g.upper()}")

    if re.search(r"\b(?:s\.?\s*o\.?|scientific\s+officer)[-.\s]*(?:i|1)\b", t):
        cadres.append("SO-I")
    if re.search(r"\b(?:s\.?\s*o\.?|scientific\s+officer)[-.\s]*(?:ii|2)\b", t):
        cadres.append("SO-II")
    if re.search(r"\b(?:s\.?\s*o\.?|scientific\s+officer)[-.\s]*(?:iii|3)\b", t):
        cadres.append("SO-III")

    if re.search(r"\b(?:met\.?|meteorologist|am)[-.\s]*(?:gr(?:ade)?\.?[-.\s]*)?['\"]?\s*(?:a|i)\b['\"]?", t):
        cadres.append("Met A")
    if re.search(r"\b(?:met\.?|meteorologist|am)[-.\s]*(?:gr(?:ade)?\.?[-.\s]*)?['\"]?\s*(?:b|ii)\b['\"]?", t):
        cadres.append("Met B")

    if (
        re.search(r"\b(?:s\.?\s*a\.?|ssa|scientific\s+asstt?\.?|sci\.?\s*asstt?\.?|sc\.?\s*asstt?\.?|scientific\s+assistant)\b", t)
        or "वैज्ञानिक सहायक" in t
    ):
        cadres.append("Scientific Assistant (SA)")

    if re.search(r"\b(?:clerk|clerks|udc|ldc|upper\s+div\w*\s+clerk|lower\s+div\w*\s+clerk|clerical)\b", t):
        cadres.append("Clerk (UDC/LDC)")

    if re.search(r"\b(?:mts|multi[- ]tasking|attendant|peon)\b", t):
        cadres.append("MTS / Attendant")

    if re.search(r"\b(?:engineer|telecom|instrumentation|draughtsman|workshop)\b", t):
        cadres.append("Engineering / Tech")

    if re.search(r"\b(?:finance|account|accounts|ddo|pao|audit|budget)\b", t):
        cadres.append("Finance & Accounts")

    if not cadres:
        if re.search(r"\b(?:administrative|section\s+officer|steno\w*|ministerial)\b", t):
            return "Administrative"
        if "scientist" in t:
            return "Scientist"
        if "meteorologist" in t:
            return "Meteorologist"
        return "General / All"

    return " / ".join(cadres)


def analyze_with_rules(title: str, section: str = "", text: str = "") -> dict:
    combined = f"{title} {text}".lower()
    matched = [kw for kw in FALLBACK_VIP_KEYWORDS if kw in combined]
    is_vip = len(matched) > 0
    cadre = detect_imd_cadre(title)
    category = section if section else ("Establishment" if is_vip else "General")
    action_required = any(
        kw in combined
        for kw in ["representation", "objection", "proforma", "apply", "last date", "by 1700", "option"]
    )

    return {
        "is_vip": is_vip,
        "vip_reasons": matched[:3],
        "target_cadre": cadre,
        "category": category,
        "summary_en": f"Official notice ({category}): {title}",
        "summary_hi": f"विभागीय सूचना ({category}): {title}",
        "key_points": [],
        "action_detail": "",
        "deadline": "",
        "order_number": "",
        "action_required": action_required,
        "source": "rules_fallback",
    }


def analyze_with_gemini(
    title: str,
    section: str,
    date: str,
    text: str,
    api_key: str,
    pdf_bytes: bytes | None = None,
) -> dict:
    snippet_block = f'\nExtracted Text Snippet:\n"{text[:6000]}"\n' if text else ""
    prompt = f"""You are an expert HR & administrative analyst for the India Meteorological Department (IMD / MoES).
Read the attached official circular/order PDF (and metadata below) thoroughly and extract a detailed, concrete, non-robotic breakdown for IMD employees.

Title: "{title}"
Section/Feed: "{section}"
Date: "{date}"
{snippet_block}
Rules:
- DO NOT repeat the title verbatim or write generic filler like "Official departmental order regarding..." or "Review circular before deadline".
- Extract concrete facts directly from the PDF: WHO is affected (exact cadres, grades, specific offices/RMCs/MCs/stations, or count/names of officials), WHAT exact decision/posting/rule/eligibility it communicates, any ORDER/FILE NUMBER, and any EXACT DEADLINE DATE/TIME & submission channel.
- `summary_en`: Write a clear, detailed 2-4 sentence executive brief (55-100 words) explaining the substance of the notice so an employee knows everything important without opening the PDF.
- `key_points`: Provide 3 to 5 crisp, factual bullet points from the PDF (specific stations, dates, eligibility criteria, pay matrix levels, submission steps, or named divisions).
- `action_detail`: Specific step-by-step action for affected staff (including exact deadline and where/how to submit), or "No action required — informational notice." if none.
- `deadline`: Exact deadline date if mentioned (e.g., "15-12-2026" or "10-12-2026 by 17:00 hrs"), otherwise "".
- `order_number`: Official file/order/circular reference number from the PDF if present, otherwise "".

Extract valid JSON matching this exact structure:
{{
  "is_vip": true or false,
  "vip_reasons": ["short specific tag like 'transfer order', 'seniority list', 'MACP', 'representation deadline'"],
  "target_cadre": "Specific cadre(s) e.g. 'Clerk (UDC/LDC)', 'Scientific Assistant (SA)', 'Met A', 'Met B', 'SO-I', 'SO-II', 'SO-III', 'Scientist B', 'Scientist C', 'Scientist D', 'Scientist E', 'Scientist F', 'Scientist G', 'Scientist H', 'MTS / Attendant', 'Engineering / Tech', 'Finance & Accounts', 'Administrative', or 'General / All'",
  "category": "Transfer" or "Promotion" or "MACP" or "Seniority" or "Training" or "Exam" or "Vacancy" or "General",
  "summary_en": "Detailed 2-4 sentence English brief with concrete specifics from the PDF.",
  "summary_hi": "Detailed 2-3 sentence Hindi (Devanagari) brief with concrete specifics.",
  "key_points": ["Specific fact 1 from PDF", "Specific fact 2 from PDF", "Specific fact 3 from PDF"],
  "action_detail": "Exact action required with deadline & submission channel, or informational note.",
  "deadline": "Exact deadline string or empty",
  "order_number": "Official file/order no. or empty",
  "action_required": true or false
}}
Only output valid JSON."""

    parts = []
    if pdf_bytes and len(pdf_bytes) <= 18 * 1024 * 1024:
        parts.append({
            "inline_data": {
                "mime_type": "application/pdf",
                "data": base64.b64encode(pdf_bytes).decode("ascii"),
            }
        })
    parts.append({"text": prompt})

    models_to_try = ["gemini-3.1-flash-lite", "gemini-3-flash-preview"]
    payload = {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "response_mime_type": "application/json",
            "temperature": 0.2,
            "thinkingConfig": {"thinkingBudget": 0},
        },
    }

    for model_name in models_to_try:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
        for attempt in range(1, 3):
            try:
                resp = requests.post(url, json=payload, headers={"Content-Type": "application/json"}, timeout=45)
                if resp.status_code == 200:
                    data = resp.json()
                    raw_text = data["candidates"][0]["content"]["parts"][0]["text"]
                    parsed = json.loads(raw_text)
                    summary = str(parsed.get("summary_en", "")).strip() if isinstance(parsed, dict) else ""
                    if len(summary) >= 30:
                        parsed["source"] = model_name.replace("-", "_")
                        return parsed
                    print(f"[!] Gemini ({model_name}) returned insufficient summary (<30 chars).", flush=True)
                elif resp.status_code in [429, 503]:
                    time.sleep(attempt * 4)
                else:
                    print(f"[!] Gemini ({model_name}) HTTP {resp.status_code}: {resp.text[:200]}", flush=True)
                    break
            except Exception as e:
                print(f"[!] Gemini ({model_name}) attempt {attempt} error: {e}", flush=True)
                time.sleep(attempt * 2)

    return analyze_with_rules(title, section, text)


def _gh_headers(token: str, accept: str = "application/vnd.github.v3+json") -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": accept,
        "User-Agent": "IMD-Git-AI-Indexer/2.0",
    }


def _parse_issue_json(body: str) -> dict | None:
    if not body:
        return None
    m = re.search(r"```json\s*(.*?)\s*```", body, re.DOTALL)
    raw = m.group(1) if m else body.strip()
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def _safe_inbox_path(rel_path: str) -> str | None:
    if not rel_path:
        return None
    norm = rel_path.replace("\\", "/").lstrip("/")
    if not norm.startswith("inbox/") or ".." in norm:
        return None
    full_path = os.path.abspath(os.path.join(REPO_ROOT, norm))
    inbox_root = os.path.abspath(os.path.join(REPO_ROOT, "inbox"))
    if not full_path.startswith(inbox_root + os.sep):
        return None
    return full_path


def _fetch_staging_assets(token: str) -> dict[str, dict]:
    if not token:
        return {}
    try:
        r = requests.get(
            f"https://api.github.com/repos/{STAGING_REPO}/releases/tags/{STAGING_RELEASE_TAG}",
            headers=_gh_headers(token),
            timeout=15,
        )
        if r.status_code != 200:
            return {}
        rel = r.json()
        assets = rel.get("assets", []) or []
        return {a["name"]: a for a in assets if isinstance(a, dict) and a.get("name")}
    except Exception as e:
        print(f"[!] Failed listing staging assets: {e}", flush=True)
        return {}


def _download_staging_asset(token: str, asset_obj: dict) -> bytes | None:
    api_url = asset_obj.get("url")
    if not api_url or not token:
        return None
    try:
        r = requests.get(
            api_url,
            headers=_gh_headers(token, accept="application/octet-stream"),
            timeout=45,
        )
        if r.status_code == 200 and r.content.startswith(b"%PDF-"):
            return r.content
    except Exception as e:
        print(f"[!] Asset download error: {e}", flush=True)
    return None


def _fetch_issues(repo: str, token: str, state: str = "open", per_page: int = 40) -> list[dict]:
    if not token:
        return []
    try:
        r = requests.get(
            f"https://api.github.com/repos/{repo}/issues",
            params={"state": state, "per_page": per_page},
            headers=_gh_headers(token),
            timeout=15,
        )
        if r.status_code == 200:
            return [x for x in r.json() if "pull_request" not in x]
    except Exception as e:
        print(f"[!] Fetch issues error ({repo}): {e}", flush=True)
    return []


def _find_legacy_inbox_metadata(rel_path: str, legacy_issues: list[dict]) -> dict | None:
    for iss in legacy_issues:
        parsed = _parse_issue_json(iss.get("body", ""))
        if parsed and parsed.get("inbox_pdf_path") == rel_path:
            return parsed
    return None


def _build_entry_for_payload(
    payload: dict,
    pdf_bytes: bytes | None,
    gemini_key: str,
) -> dict | None:
    title = str(payload.get("title", "")).strip()
    url = str(payload.get("url", "")).strip()
    date = str(payload.get("date", "")).strip()
    section = str(payload.get("section", "")).strip()
    extracted_text = str(payload.get("extracted_text", "")).strip()

    if not title:
        return None
    if url and not ("metnet.imd.gov.in" in url or url.startswith("/") or url.startswith("http")):
        print(f"[!] Skipping invalid domain URL: {url}", flush=True)
        return None

    doc_key = str(payload.get("doc_key") or "").strip() or compute_doc_key(url, title, date)
    if gemini_key:
        analysis = analyze_with_gemini(title, section, date, extracted_text, gemini_key, pdf_bytes=pdf_bytes)
    else:
        print("[!] GEMINI_API_KEY missing; falling back to rules.", flush=True)
        analysis = analyze_with_rules(title, section, extracted_text)

    return {
        "id": doc_key,
        "doc_key": doc_key,
        "title": title,
        "url": url,
        "date": date,
        "section": section,
        **analysis,
        "indexed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _already_gemini_indexed(index_circulars: dict, url: str, title: str, doc_key: str) -> bool:
    cpath = canonical_url_path(url)
    url_hash = hashlib.sha256(cpath.encode("utf-8")).hexdigest()[:16] if cpath else ""
    legacy_cid = hashlib.sha256(f"{url}::{title}".encode("utf-8")).hexdigest()[:16] if url else ""

    for cid, entry in index_circulars.items():
        if not isinstance(entry, dict):
            continue
        src = str(entry.get("source", "")).lower()
        if not src.startswith("gemini"):
            continue
        if cid in {doc_key, url_hash, legacy_cid}:
            return True
        if entry.get("doc_key") == doc_key or (url_hash and entry.get("url_hash") == url_hash):
            return True
        if cpath and canonical_url_path(str(entry.get("url", ""))) == cpath:
            return True
    return False


def run_batch(
    out_updates: str,
    out_acks: str,
    event_issue_file: str | None = None,
    staging_issue_num: int | None = None,
    max_items: int = 20,
):
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    staging_token = os.environ.get("SCOUT_STAGING_TOKEN", "").strip() or os.environ.get("GH_TOKEN", "").strip()
    main_token = os.environ.get("GH_TOKEN", "").strip()

    index = load_canonical_index()
    index_circulars = index.get("circulars", {})

    updates: dict[str, dict] = {}
    acks = {
        "close_issues": [],
        "delete_assets": [],
        "remove_repo_paths": [],
    }

    staging_assets = _fetch_staging_assets(staging_token)
    seen_doc_keys: set[str] = set()
    processed_count = 0

    def handle_issue_obj(repo: str, iss: dict):
        nonlocal processed_count
        if processed_count >= max_items:
            return
        title = iss.get("title", "")
        if not title.startswith("[NEW CIRCULAR]"):
            return
        num = iss.get("number")
        payload = _parse_issue_json(iss.get("body", ""))
        if not payload:
            print(f"[!] Issue {repo}#{num} had unparseable JSON; queuing close.", flush=True)
            acks["close_issues"].append({"repo": repo, "number": num, "comment": "Closed: unparseable payload."})
            return

        url = str(payload.get("url", "")).strip()
        c_title = str(payload.get("title", "")).strip()
        date = str(payload.get("date", "")).strip()
        doc_key = str(payload.get("doc_key") or "").strip() or compute_doc_key(url, c_title, date)
        asset_name = str(payload.get("asset_name") or "").strip() or f"{doc_key}.pdf"
        legacy_rel = str(payload.get("inbox_pdf_path") or "").strip()

        asset_obj = staging_assets.get(asset_name)
        asset_id = payload.get("asset_id") or (asset_obj.get("id") if asset_obj else None)

        if _already_gemini_indexed(index_circulars, url, c_title, doc_key) or doc_key in seen_doc_keys:
            print(f"[i] Already Gemini-indexed ({doc_key}); scheduling clean ACK for {repo}#{num}.", flush=True)
            acks["close_issues"].append({"repo": repo, "number": num, "comment": "✓ Already indexed with Gemini PDF summary."})
            if asset_id and asset_name in staging_assets:
                acks["delete_assets"].append({"repo": STAGING_REPO, "asset_id": asset_id, "name": asset_name})
            if legacy_rel and _safe_inbox_path(legacy_rel) and os.path.exists(_safe_inbox_path(legacy_rel)):
                acks["remove_repo_paths"].append(legacy_rel)
            return

        pdf_bytes = None
        if asset_obj:
            pdf_bytes = _download_staging_asset(staging_token, asset_obj)
            if pdf_bytes:
                print(f"[i] Downloaded private staging PDF ({len(pdf_bytes)} bytes): {asset_name}", flush=True)
        elif legacy_rel:
            lp = _safe_inbox_path(legacy_rel)
            if lp and os.path.exists(lp):
                with open(lp, "rb") as pf:
                    pdf_bytes = pf.read()
                print(f"[i] Loaded legacy inbox PDF ({len(pdf_bytes)} bytes): {legacy_rel}", flush=True)

        entry = _build_entry_for_payload(payload, pdf_bytes, gemini_key)
        if not entry:
            return

        src = entry.get("source", "")
        if src.startswith("gemini"):
            updates[doc_key] = entry
            seen_doc_keys.add(doc_key)
            processed_count += 1
            print(f"[✓] Queued {doc_key} ({entry['title'][:55]}) via {src}", flush=True)
            acks["close_issues"].append({"repo": repo, "number": num, "comment": "✓ Processed by Gemini and committed to circulars_ai_index.json."})
            if asset_id and asset_name in staging_assets:
                acks["delete_assets"].append({"repo": STAGING_REPO, "asset_id": asset_id, "name": asset_name})
            if legacy_rel and _safe_inbox_path(legacy_rel) and os.path.exists(_safe_inbox_path(legacy_rel)):
                acks["remove_repo_paths"].append(legacy_rel)
            time.sleep(1.5)
        else:
            print(f"[!] Rules fallback for {repo}#{num}; keeping issue open for cron retry.", flush=True)
            updates[doc_key] = entry

    if staging_issue_num and staging_token:
        try:
            r = requests.get(
                f"https://api.github.com/repos/{STAGING_REPO}/issues/{staging_issue_num}",
                headers=_gh_headers(staging_token),
                timeout=15,
            )
            if r.status_code == 200:
                handle_issue_obj(STAGING_REPO, r.json())
        except Exception as e:
            print(f"[!] Could not load staging issue #{staging_issue_num}: {e}", flush=True)

    for iss in _fetch_issues(STAGING_REPO, staging_token, state="open"):
        handle_issue_obj(STAGING_REPO, iss)

    if event_issue_file and os.path.exists(event_issue_file):
        try:
            with open(event_issue_file, "r", encoding="utf-8") as f:
                ev = json.load(f)
            if isinstance(ev, dict) and ev.get("number"):
                handle_issue_obj(INDEX_REPO, ev)
        except Exception as e:
            print(f"[!] Could not parse event issue file: {e}", flush=True)

    for iss in _fetch_issues(INDEX_REPO, main_token, state="open"):
        handle_issue_obj(INDEX_REPO, iss)

    inbox_dir = os.path.join(REPO_ROOT, "inbox")
    if os.path.isdir(inbox_dir) and processed_count < max_items:
        pdf_files = sorted([f for f in os.listdir(inbox_dir) if f.lower().endswith(".pdf")])
        if pdf_files:
            closed_legacy = _fetch_issues(INDEX_REPO, main_token, state="closed", per_page=60)
            for fname in pdf_files:
                if processed_count >= max_items:
                    break
                rel_path = f"inbox/{fname}"
                full_p = os.path.join(inbox_dir, fname)
                cid_stem = os.path.splitext(fname)[0]
                meta = _find_legacy_inbox_metadata(rel_path, closed_legacy)
                if not meta:
                    meta = {"title": f"IMD Circular {cid_stem}", "url": "", "date": "", "section": ""}
                url = str(meta.get("url", "")).strip()
                c_title = str(meta.get("title", "")).strip()
                date = str(meta.get("date", "")).strip()
                doc_key = compute_doc_key(url, c_title, date) if url else cid_stem
                if _already_gemini_indexed(index_circulars, url, c_title, doc_key):
                    acks["remove_repo_paths"].append(rel_path)
                    continue
                with open(full_p, "rb") as pf:
                    pdf_bytes = pf.read()
                entry = _build_entry_for_payload(meta, pdf_bytes, gemini_key)
                if entry and entry.get("source", "").startswith("gemini"):
                    updates[doc_key] = entry
                    acks["remove_repo_paths"].append(rel_path)
                    processed_count += 1
                    print(f"[✓] Recovered stranded {rel_path} -> {c_title[:55]}", flush=True)
                    time.sleep(1.5)

    handled_asset_ids = {a["asset_id"] for a in acks["delete_assets"]}
    for name, aobj in staging_assets.items():
        if aobj.get("id") in handled_asset_ids:
            continue
        stem = os.path.splitext(name)[0]
        if any(
            isinstance(e, dict)
            and e.get("source", "").startswith("gemini")
            and (e.get("doc_key") == stem or e.get("id") == stem or e.get("url_hash") == stem)
            for e in {**index_circulars, **updates}.values()
        ):
            acks["delete_assets"].append({"repo": STAGING_REPO, "asset_id": aobj["id"], "name": name})

    for cid, entry in list(index_circulars.items()):
        if processed_count >= max_items:
            break
        if isinstance(entry, dict) and entry.get("source") == "rules_fallback" and entry.get("title"):
            doc_key = str(entry.get("doc_key") or cid)
            if doc_key in seen_doc_keys:
                continue
            analysis = analyze_with_gemini(
                entry["title"], entry.get("section", ""), entry.get("date", ""), "", gemini_key
            )
            if analysis.get("source", "").startswith("gemini"):
                updates[doc_key] = {**entry, **analysis, "doc_key": doc_key, "indexed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
                processed_count += 1
                time.sleep(1.5)

    with open(out_updates, "w", encoding="utf-8") as f:
        json.dump(updates, f, indent=2, ensure_ascii=False)
    with open(out_acks, "w", encoding="utf-8") as f:
        json.dump(acks, f, indent=2, ensure_ascii=False)

    print(
        f"[i] Batch complete: {len(updates)} index updates, {len(acks['close_issues'])} issues to ACK, "
        f"{len(acks['delete_assets'])} assets to reclaim, {len(acks['remove_repo_paths'])} legacy paths to prune.",
        flush=True,
    )


def apply_acks(acks_path: str):
    if not os.path.exists(acks_path):
        print("[i] No acks file found.")
        return
    with open(acks_path, "r", encoding="utf-8") as f:
        acks = json.load(f)

    staging_token = os.environ.get("SCOUT_STAGING_TOKEN", "").strip() or os.environ.get("GH_TOKEN", "").strip()
    main_token = os.environ.get("GH_TOKEN", "").strip()

    for asset in acks.get("delete_assets", []):
        repo = asset.get("repo", STAGING_REPO)
        aid = asset.get("asset_id")
        if not aid or not staging_token:
            continue
        r = requests.delete(
            f"https://api.github.com/repos/{repo}/releases/assets/{aid}",
            headers=_gh_headers(staging_token),
            timeout=15,
        )
        print(f"[ACK asset delete] {repo}#{aid} ({asset.get('name')}): HTTP {r.status_code}", flush=True)

    for iss in acks.get("close_issues", []):
        repo = iss.get("repo")
        num = iss.get("number")
        tok = staging_token if repo == STAGING_REPO else main_token
        if not repo or not num or not tok:
            continue
        comment = iss.get("comment") or "✓ Processed and published."
        requests.post(
            f"https://api.github.com/repos/{repo}/issues/{num}/comments",
            headers=_gh_headers(tok),
            json={"body": comment},
            timeout=15,
        )
        r = requests.patch(
            f"https://api.github.com/repos/{repo}/issues/{num}",
            headers=_gh_headers(tok),
            json={"state": "closed"},
            timeout=15,
        )
        print(f"[ACK issue close] {repo}#{num}: HTTP {r.status_code}", flush=True)


def main():
    parser = argparse.ArgumentParser(description="Git AI Circular Processor")
    parser.add_argument("--run-batch", action="store_true")
    parser.add_argument("--apply-acks", action="store_true")
    parser.add_argument("--out-updates", default="/tmp/batch_updates.json")
    parser.add_argument("--out-acks", default="/tmp/ack_actions.json")
    parser.add_argument("--event-issue-file", default="")
    parser.add_argument("--staging-issue-num", type=int, default=0)
    args = parser.parse_args()

    if args.run_batch:
        run_batch(
            out_updates=args.out_updates,
            out_acks=args.out_acks,
            event_issue_file=args.event_issue_file or None,
            staging_issue_num=args.staging_issue_num or None,
        )
    elif args.apply_acks:
        apply_acks(args.out_acks)
    else:
        parser.print_help()


if __name__ == "__main__":
    main()
