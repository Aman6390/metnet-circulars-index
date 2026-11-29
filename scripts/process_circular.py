#!/usr/bin/env python3
"""
Git AI Circular Processor & Index Enriched Worker
-------------------------------------------------
Triggered by GitHub Issues created by Scout phones.
Reads temporary PDF from `inbox/` (uploaded by Scout), analyzes it directly
with Google Gemini 2.5 Flash multimodal PDF Vision, updates
`circulars_ai_index.json`, deletes the temporary PDF, and closes the issue.
"""

import base64
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, timezone

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
INDEX_FILES = [
    os.path.join(REPO_ROOT, "circulars_ai_index.json"),
    os.path.join(REPO_ROOT, "data", "circulars_ai_index.json"),
]

HINDI_SCIENTIST_MAP = {
    'b': ['b', 'बी', 'ख'],
    'c': ['c', 'सी', 'ग'],
    'd': ['d', 'डी', 'घ'],
    'e': ['e', 'ई'],
    'f': ['f', 'एफ'],
    'g': ['g', 'जी'],
    'h': ['h', 'एच'],
}

FALLBACK_VIP_KEYWORDS = [
    "seniority", "promotion", "macp", "modified acp", "wmo vacancy",
    "transfer", "posting", "working arrangement", "lacd", "recruitment",
    "cadre review", "disciplinary", "deputation", "roster", "training course",
]


def load_index() -> dict:
    for p in INDEX_FILES:
        if os.path.exists(p):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict) and "circulars" in data:
                        return data
            except Exception:
                pass
    return {
        "version": 1,
        "last_updated": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "enable_ai_index": True,
        "circulars": {},
    }


def save_index(data: dict):
    data["last_updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for p in INDEX_FILES:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
    print(f"[✓] Saved updated index with {len(data.get('circulars', {}))} circulars.")


def detect_imd_cadre(title: str) -> str:
    t = title.lower()
    cadres = []

    for g in ['b', 'c', 'd', 'e', 'f', 'g', 'h']:
        reg = re.compile(r"(?:sc|scientist)[.\s-]*['\"]?\s*" + g + r"\b['\"]?", re.IGNORECASE)
        hindi_variants = HINDI_SCIENTIST_MAP.get(g, [g])
        hindi_match = any(f"वैज्ञानिक {h}" in t or f"वैज्ञानिक '{h}'" in t for h in hindi_variants)
        if reg.search(t) or hindi_match:
            cadres.append(f'Scientist {g.upper()}')

    if re.search(r'\b(?:s\.?\s*o\.?|scientific\s+officer)[-.\s]*(?:i|1)\b', t):
        cadres.append('SO-I')
    if re.search(r'\b(?:s\.?\s*o\.?|scientific\s+officer)[-.\s]*(?:ii|2)\b', t):
        cadres.append('SO-II')
    if re.search(r'\b(?:s\.?\s*o\.?|scientific\s+officer)[-.\s]*(?:iii|3)\b', t):
        cadres.append('SO-III')

    if re.search(r"\b(?:met\.?|meteorologist|am)[-.\s]*(?:gr(?:ade)?\.?[-.\s]*)?['\"]?\s*(?:a|i)\b['\"]?", t):
        cadres.append('Met A')
    if re.search(r"\b(?:met\.?|meteorologist|am)[-.\s]*(?:gr(?:ade)?\.?[-.\s]*)?['\"]?\s*(?:b|ii)\b['\"]?", t):
        cadres.append('Met B')

    if re.search(r'\b(?:s\.?\s*a\.?|ssa|scientific\s+asstt?\.?|sci\.?\s*asstt?\.?|sc\.?\s*asstt?\.?|scientific\s+assistant)\b', t) or 'वैज्ञानिक सहायक' in t:
        cadres.append('Scientific Assistant (SA)')

    if re.search(r'\b(?:clerk|clerks|udc|ldc|upper\s+div\w*\s+clerk|lower\s+div\w*\s+clerk|clerical)\b', t):
        cadres.append('Clerk (UDC/LDC)')

    if re.search(r'\b(?:mts|multi[- ]tasking|attendant|peon)\b', t):
        cadres.append('MTS / Attendant')

    if re.search(r'\b(?:engineer|telecom|instrumentation|draughtsman|workshop)\b', t):
        cadres.append('Engineering / Tech')

    if re.search(r'\b(?:finance|account|accounts|ddo|pao|audit|budget)\b', t):
        cadres.append('Finance & Accounts')

    if not cadres:
        if re.search(r'\b(?:administrative|section\s+officer|steno\w*|ministerial)\b', t):
            return 'Administrative'
        if 'scientist' in t:
            return 'Scientist'
        if 'meteorologist' in t:
            return 'Meteorologist'
        return 'General / All'

    return ' / '.join(cadres)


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
    import requests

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
    # Attach PDF directly (Gemini 2.5 Flash supports inline PDF up to 20MB)
    if pdf_bytes and len(pdf_bytes) <= 18 * 1024 * 1024:
        parts.append({
            "inline_data": {
                "mime_type": "application/pdf",
                "data": base64.b64encode(pdf_bytes).decode("ascii"),
            }
        })
    parts.append({"text": prompt})

    models_to_try = ["gemini-flash-latest", "gemini-3.1-flash-lite", "gemini-2.5-flash-lite"]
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
                resp = requests.post(url, json=payload, headers={"Content-Type": "application/json"}, timeout=30)
                if resp.status_code == 200:
                    data = resp.json()
                    raw_text = data["candidates"][0]["content"]["parts"][0]["text"]
                    parsed = json.loads(raw_text)
                    if isinstance(parsed, dict) and parsed.get("summary_en"):
                        parsed["source"] = model_name.replace("-", "_")
                        return parsed
                elif resp.status_code in [429, 503]:
                    time.sleep(attempt * 4)
                else:
                    print(f"[!] Gemini ({model_name}) HTTP {resp.status_code}: {resp.text[:200]}", flush=True)
                    break
            except Exception as e:
                print(f"[!] Gemini ({model_name}) attempt {attempt} error: {e}", flush=True)
                time.sleep(attempt * 2)

    return analyze_with_rules(title, section, text)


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


def process_issue_payload(payload_str: str) -> dict:
    match = re.search(r'```json\s*(.*?)\s*```', payload_str, re.DOTALL)
    raw_json = match.group(1) if match else payload_str.strip()

    data = json.loads(raw_json)
    title = data.get("title", "").strip()
    url = data.get("url", "").strip()
    date = data.get("date", "").strip()
    section = data.get("section", "").strip()
    extracted_text = data.get("extracted_text", "").strip()
    inbox_pdf_rel = data.get("inbox_pdf_path", "").strip()

    if not title:
        raise ValueError("Missing title in payload")

    is_valid_domain = "metnet.imd.gov.in" in url or url.startswith("/") or url.startswith("http")
    if not is_valid_domain:
        raise ValueError(f"Invalid URL domain: {url}")

    pdf_path = _safe_inbox_path(inbox_pdf_rel)
    pdf_bytes = None
    try:
        if pdf_path and os.path.exists(pdf_path):
            with open(pdf_path, "rb") as pf:
                pdf_bytes = pf.read()
            print(f"[i] Loaded inbox PDF ({len(pdf_bytes)} bytes): {inbox_pdf_rel}")

        cid = hashlib.sha256(f"{url}::{title}".encode("utf-8")).hexdigest()[:16]
        gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()

        if gemini_key:
            analysis = analyze_with_gemini(title, section, date, extracted_text, gemini_key, pdf_bytes=pdf_bytes)
        else:
            print("[!] GEMINI_API_KEY not set in secrets; using rules_fallback.")
            analysis = analyze_with_rules(title, section, extracted_text)

        entry = {
            "id": cid,
            "title": title,
            "url": url,
            "date": date,
            "section": section,
            **analysis,
            "indexed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

        index = load_index()
        index.setdefault("circulars", {})[cid] = entry
        save_index(index)
        return entry
    finally:
        # Always delete temporary inbox PDF so it is never kept in the public repo
        if pdf_path and os.path.exists(pdf_path):
            try:
                os.remove(pdf_path)
                print(f"[✓] Deleted temporary PDF: {inbox_pdf_rel}")
            except Exception as e:
                print(f"[!] Failed to delete {inbox_pdf_rel}: {e}")


def _build_inbox_history_map() -> dict[str, str]:
    import subprocess
    mapping: dict[str, str] = {}
    try:
        res = subprocess.run(
            ["git", "log", "--diff-filter=A", "--name-only", "--pretty=format:COMMIT:%H", "--", "inbox/"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=15,
        )
        cur_commit = ""
        for line in res.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            if line.startswith("COMMIT:"):
                cur_commit = line[7:]
            elif line.startswith("inbox/") and cur_commit and line not in mapping:
                mapping[line] = cur_commit
    except Exception:
        pass
    return mapping


def _load_pdf_from_git_commit(commit_hash: str, rel_path: str) -> bytes | None:
    import subprocess
    try:
        blob = subprocess.run(
            ["git", "show", f"{commit_hash}:{rel_path}"],
            cwd=REPO_ROOT,
            capture_output=True,
            timeout=15,
        )
        if blob.returncode == 0 and blob.stdout.startswith(b"%PDF-"):
            return blob.stdout
    except Exception:
        pass
    return None


def reprocess_fallback_entries(max_items: int = 5):
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not gemini_key:
        print("[!] GEMINI_API_KEY not set; skipping reprocess.")
        return
    index = load_index()
    circulars = index.get("circulars", {})
    history_map = _build_inbox_history_map()
    print(f"[i] Found {len(history_map)} historical inbox PDFs.")
    updated = 0
    for cid, entry in list(circulars.items()):
        if entry.get("source") != "rules_fallback":
            continue
        if updated >= max_items:
            break
        title = entry.get("title", "")
        date = entry.get("date", "")
        section = entry.get("section", "")
        rel_path = f"inbox/{cid}.pdf"
        commit_hash = history_map.get(rel_path)
        pdf_bytes = _load_pdf_from_git_commit(commit_hash, rel_path) if commit_hash else None
        analysis = analyze_with_gemini(title, section, date, "", gemini_key, pdf_bytes=pdf_bytes)
        if analysis.get("source", "").startswith("gemini"):
            circulars[cid] = {
                **entry,
                **analysis,
                "indexed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            updated += 1
            print(f"[✓] Upgraded '{title}' via {analysis['source']} (pdf={'yes' if pdf_bytes else 'no'})", flush=True)
            time.sleep(2)
    if updated > 0:
        save_index(index)
    else:
        print("[i] No rules_fallback entries upgraded.")


def diagnose_gemini():
    import requests
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key:
        print("[!] GEMINI_API_KEY not set")
        return
    try:
        r = requests.get(f"https://generativelanguage.googleapis.com/v1beta/models?key={api_key}", timeout=15)
        print("MODELS_STATUS:", r.status_code, flush=True)
        if r.status_code == 200:
            models = [
                m.get("name")
                for m in r.json().get("models", [])
                if "generateContent" in m.get("supportedGenerationMethods", []) and "gemini" in m.get("name", "")
            ]
            print("AVAILABLE_MODELS:", models[:20], flush=True)
        else:
            print("MODELS_ERR:", r.text[:300], flush=True)
    except Exception as e:
        print("MODELS_EXC:", e, flush=True)


def main():
    if len(sys.argv) < 2:
        print("Usage: process_circular.py <path_to_issue_body_file | --reprocess-fallback | --diagnose>")
        sys.exit(0)

    if sys.argv[1] == "--diagnose":
        diagnose_gemini()
        sys.exit(0)

    if sys.argv[1] == "--reprocess-fallback":
        reprocess_fallback_entries()
        sys.exit(0)

    issue_file = sys.argv[1]
    if not os.path.exists(issue_file):
        print(f"File not found: {issue_file}")
        sys.exit(0)

    with open(issue_file, "r", encoding="utf-8") as f:
        payload = f.read()

    try:
        entry = process_issue_payload(payload)
        print(f"SUCCESS: Indexed '{entry['title']}' via {entry.get('source')} -> {entry.get('target_cadre')}")
    except Exception as e:
        print(f"Error processing issue: {e}")
        sys.exit(0)


if __name__ == "__main__":
    main()
