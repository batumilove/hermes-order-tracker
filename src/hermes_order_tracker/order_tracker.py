#!/usr/bin/env python3
"""Quiet order/shipment change monitor for Hermes cron.

State lives under ~/.hermes/state/order_tracker/ by default.
- orders.json: user-editable ledger
- state.json: fingerprints from previous checks
- email_candidates.json: optional receipt/tracking candidates if Himalaya is enabled

The script prints exactly one of:
- ALERT ...      user-visible Telegram markdown when something changed
- NO_CHANGES ... quiet cron output
- SETUP_NEEDED ... first-run guidance, quiet by default
- ERROR ...      user-visible failure report
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

BASE_DIR = Path(os.environ.get("ORDER_TRACKER_STATE_DIR", Path.home() / ".hermes" / "state" / "order_tracker")).expanduser()
LEDGER_PATH = BASE_DIR / "orders.json"
STATE_PATH = BASE_DIR / "state.json"
EMAIL_CANDIDATES_PATH = BASE_DIR / "email_candidates.json"
DEFAULT_TIMEOUT = 25
DEFAULT_MAX_BYTES = 250_000

STATUS_PATTERNS: List[Tuple[str, List[str]]] = [
    ("delivered", [r"\bdelivered\b", r"package was delivered", r"shipment delivered"]),
    ("out for delivery", [r"out for delivery", r"courier.*delivery today"]),
    ("delivery exception", [r"exception", r"failed delivery", r"delivery attempt", r"unable to deliver", r"held at"]),
    ("available for pickup", [r"available for pickup", r"ready for pickup", r"pick up"]),
    ("delayed", [r"delayed", r"delay", r"running late"]),
    ("in transit", [r"in transit", r"on the way", r"departed", r"arrived at", r"processed at", r"moving through"]),
    ("shipped", [r"\bshipped\b", r"shipment information", r"carrier has received", r"dispatched"]),
    ("label created", [r"label created", r"shipping label", r"pre-shipment", r"awaiting item"]),
    ("processing", [r"processing", r"preparing", r"being prepared", r"confirmed", r"paid"]),
    ("cancelled", [r"cancelled", r"canceled", r"voided"]),
    ("returned", [r"returned", r"return to sender", r"refunded"]),
]

MONTHS = "jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec|january|february|march|april|june|july|august|september|october|november|december"
ETA_PATTERNS = [
    re.compile(rf"\b(?:arrives?|arrival|delivers?|delivery|estimated(?: delivery)?|eta)[:\s]*(?:on|by|between)?\s*([A-Z][a-z]+\s+\d{{1,2}}(?:,\s*\d{{4}})?(?:\s*(?:-|to|–)\s*[A-Z][a-z]+\s+\d{{1,2}}(?:,\s*\d{{4}})?)?)", re.I),
    re.compile(r"\b(?:arrives?|delivery|eta)[:\s]*(?:on|by)?\s*(\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?)", re.I),
    re.compile(rf"\b((?:{MONTHS})\.?\s+\d{{1,2}}(?:,\s*\d{{4}})?)\b", re.I),
]
TRACKING_RE = re.compile(r"\b(?:tracking(?: number| #| no\.?| code)?|track(?:ing)?)[:#\s-]*([A-Z0-9][A-Z0-9 -]{7,35}[A-Z0-9])\b", re.I)
ORDER_RE = re.compile(r"\b(?:order(?: number| #| no\.?| id)?|order)[:#\s-]*([A-Z0-9][A-Z0-9._-]{3,30})\b", re.I)
URL_RE = re.compile(r"https?://[^\s<>'\")]+", re.I)

SENSITIVE_QUERY_KEYS = {
    "token", "key", "auth", "signature", "sig", "email", "phone", "address", "addr", "zip", "postal",
    "code", "session", "customer", "contact", "name", "tel", "jwt", "access_token",
}


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def atomic_write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise RuntimeError(f"Could not parse {path}: {exc}")


def default_ledger() -> Dict[str, Any]:
    return {
        "schema_version": 1,
        "settings": {
            "notify_on_first_seen": False,
            "email_scan": False,
            "email_scan_page_size": 50,
            "fetch_timeout_seconds": DEFAULT_TIMEOUT,
            "max_page_bytes": DEFAULT_MAX_BYTES,
        },
        "orders": [],
        "examples": [
            {
                "id": "merchant-2026-0001",
                "merchant": "Example Store",
                "order_number": "ORDER123",
                "status_url": "https://example.com/orders/ORDER123/status",
                "tracking": [
                    {"carrier": "ups", "number": "1Z...", "url": ""}
                ],
                "watch_full_text": False,
                "notes": "Set watch_full_text=true only for static status pages; dynamic pages may cause noisy alerts.",
            }
        ],
    }


def ensure_files() -> None:
    BASE_DIR.mkdir(parents=True, exist_ok=True)
    if not LEDGER_PATH.exists():
        atomic_write_json(LEDGER_PATH, default_ledger())
    if not STATE_PATH.exists():
        atomic_write_json(STATE_PATH, {"schema_version": 1, "sources": {}, "updated_at": now_iso()})


class TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: List[str] = []
        self.title_parts: List[str] = []
        self.links: List[str] = []
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        tag = tag.lower()
        if tag in {"script", "style", "noscript", "svg"}:
            self._skip += 1
        if tag == "title":
            self._in_title = True
        if tag == "a":
            for key, value in attrs:
                if key.lower() == "href" and value and value.startswith(("http://", "https://")):
                    self.links.append(value)
        if tag in {"br", "p", "div", "li", "tr", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style", "noscript", "svg"} and self._skip:
            self._skip -= 1
        if tag == "title":
            self._in_title = False
        if tag in {"p", "div", "li", "tr", "h1", "h2", "h3"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        if self._in_title:
            self.title_parts.append(data)
        self.parts.append(data)


def normalize_text(text: str) -> str:
    text = html.unescape(text)
    text = re.sub(r"[\t\r\f\v]+", " ", text)
    text = re.sub(r" *\n+ *", "\n", text)
    text = re.sub(r"[ ]{2,}", " ", text)
    return text.strip()


def redact_text(text: str) -> str:
    text = re.sub(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", "[email]", text, flags=re.I)
    text = re.sub(r"\b\+?\d[\d\s().-]{8,}\d\b", "[phone/long-number]", text)
    text = re.sub(r"\b(?:\d[ -]*?){13,19}\b", "[card-like-number]", text)
    return text


def scrub_url(url: str) -> str:
    try:
        parsed = urllib.parse.urlsplit(url)
        kept = []
        for key, value in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True):
            if key.lower() in SENSITIVE_QUERY_KEYS:
                kept.append((key, "[redacted]"))
            else:
                kept.append((key, value))
        return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urllib.parse.urlencode(kept), ""))
    except Exception:
        return url


def fetch_url(url: str, timeout: int, max_bytes: int) -> Dict[str, Any]:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X) HermesOrderTracker/1.0",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,text/plain;q=0.8,*/*;q=0.7",
        },
    )
    started = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(max_bytes + 1)
            truncated = len(raw) > max_bytes
            raw = raw[:max_bytes]
            content_type = resp.headers.get("content-type", "")
            charset = resp.headers.get_content_charset() or "utf-8"
            body = raw.decode(charset, errors="replace")
            status_code = getattr(resp, "status", None)
    except urllib.error.HTTPError as exc:
        raw = exc.read(min(max_bytes, 50_000))
        body = raw.decode("utf-8", errors="replace")
        return {
            "ok": False,
            "status_code": exc.code,
            "error": f"HTTP {exc.code}: {exc.reason}",
            "text": normalize_text(body),
            "title": "",
            "links": [],
            "elapsed_ms": int((time.time() - started) * 1000),
        }
    except Exception as exc:
        return {
            "ok": False,
            "status_code": None,
            "error": str(exc),
            "text": "",
            "title": "",
            "links": [],
            "elapsed_ms": int((time.time() - started) * 1000),
        }

    if "html" in content_type.lower() or "<html" in body[:1000].lower():
        parser = TextExtractor()
        try:
            parser.feed(body)
            text = normalize_text(" ".join(parser.parts))
            title = normalize_text(" ".join(parser.title_parts))
            links = parser.links
        except Exception:
            text = normalize_text(re.sub(r"<[^>]+>", " ", body))
            title = ""
            links = URL_RE.findall(body)
    else:
        text = normalize_text(body)
        title = ""
        links = URL_RE.findall(body)

    return {
        "ok": True,
        "status_code": status_code,
        "error": "",
        "text": redact_text(text),
        "title": redact_text(title),
        "links": [scrub_url(x) for x in links[:30]],
        "truncated": truncated,
        "elapsed_ms": int((time.time() - started) * 1000),
    }


def detect_status(text: str) -> str:
    low = text.lower()
    for label, patterns in STATUS_PATTERNS:
        for pat in patterns:
            if re.search(pat, low, re.I):
                return label
    return "unknown"


def detect_eta(text: str) -> str:
    compact = re.sub(r"\s+", " ", text)
    for pat in ETA_PATTERNS:
        match = pat.search(compact)
        if match:
            return match.group(1).strip()
    return ""


def salient_lines(text: str, order_number: str = "", tracking_number: str = "", max_lines: int = 16) -> List[str]:
    needles = [order_number.lower(), tracking_number.lower()]
    status_words = [p for _, pats in STATUS_PATTERNS for p in pats]
    lines: List[str] = []
    # Split on newlines and sentence-ish boundaries while preserving useful short snippets.
    chunks = re.split(r"(?:\n+|(?<=[.!?])\s+)", text)
    for raw in chunks:
        line = re.sub(r"\s+", " ", raw).strip()
        if not line or len(line) < 4:
            continue
        low = line.lower()
        hit = any(n and n in low for n in needles)
        hit = hit or any(re.search(pat, low, re.I) for pat in status_words)
        hit = hit or bool(detect_eta(line))
        if hit:
            # Keep snippets useful but private-ish.
            if len(line) > 220:
                line = line[:217] + "..."
            if line not in lines:
                lines.append(line)
        if len(lines) >= max_lines:
            break
    return lines


def sha256_json(data: Any) -> str:
    payload = json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def infer_tracking_url(carrier: str, number: str) -> str:
    c = (carrier or "").strip().lower()
    n = urllib.parse.quote((number or "").replace(" ", ""))
    if not n:
        return ""
    if c in {"ups"}:
        return f"https://www.ups.com/track?tracknum={n}"
    if c in {"fedex", "fed ex"}:
        return f"https://www.fedex.com/fedextrack/?trknbr={n}"
    if c in {"usps", "postal"}:
        return f"https://tools.usps.com/go/TrackConfirmAction?tLabels={n}"
    if c in {"dhl", "dhl express"}:
        return f"https://www.dhl.com/global-en/home/tracking/tracking-express.html?submit=1&tracking-id={n}"
    if c in {"ontrac"}:
        return f"https://www.ontrac.com/tracking/?number={n}"
    if c in {"lasership"}:
        return f"https://www.lasership.com/track/{n}"
    return ""


def source_key(order_id: str, kind: str, url_or_number: str) -> str:
    return sha256_json([order_id, kind, url_or_number])[:20]


def build_sources(order: Dict[str, Any]) -> List[Dict[str, Any]]:
    sources: List[Dict[str, Any]] = []
    order_id = str(order.get("id") or order.get("order_number") or order.get("merchant") or "unknown")
    if order.get("status_url"):
        sources.append({
            "kind": "order-status",
            "label": "order status page",
            "url": str(order["status_url"]),
            "key": source_key(order_id, "status_url", str(order["status_url"])),
            "watch_full_text": bool(order.get("watch_full_text", False)),
            "tracking_number": "",
        })
    for idx, trk in enumerate(order.get("tracking") or []):
        if isinstance(trk, str):
            trk = {"number": trk}
        number = str(trk.get("number", "")).strip()
        carrier = str(trk.get("carrier", "")).strip()
        url = str(trk.get("url") or infer_tracking_url(carrier, number) or "").strip()
        if url:
            label = f"{carrier.upper() + ' ' if carrier else ''}tracking {number}".strip()
            sources.append({
                "kind": "tracking",
                "label": label,
                "url": url,
                "key": source_key(order_id, "tracking", f"{carrier}:{number}:{idx}"),
                "watch_full_text": bool(trk.get("watch_full_text", order.get("watch_full_text", False))),
                "tracking_number": number,
            })
    return sources


def check_source(order: Dict[str, Any], source: Dict[str, Any], settings: Dict[str, Any]) -> Dict[str, Any]:
    timeout = int(settings.get("fetch_timeout_seconds", DEFAULT_TIMEOUT))
    max_bytes = int(settings.get("max_page_bytes", DEFAULT_MAX_BYTES))
    fetched = fetch_url(source["url"], timeout=timeout, max_bytes=max_bytes)
    text = fetched.get("text") or fetched.get("error") or ""
    order_number = str(order.get("order_number", ""))
    tracking_number = str(source.get("tracking_number", ""))
    status = detect_status(text)
    eta = detect_eta(text)
    lines = salient_lines(text, order_number=order_number, tracking_number=tracking_number)
    snapshot: Dict[str, Any] = {
        "ok": bool(fetched.get("ok")),
        "status_code": fetched.get("status_code"),
        "status": status,
        "eta": eta,
        "title": fetched.get("title", "")[:180],
        "salient_lines": lines,
        "error": fetched.get("error", "")[:200],
    }
    if source.get("watch_full_text"):
        snapshot["full_text_hash"] = hashlib.sha256((text[:20_000]).encode("utf-8", errors="ignore")).hexdigest()
    return {
        "source": source,
        "snapshot": snapshot,
        "fingerprint": sha256_json(snapshot),
        "checked_at": now_iso(),
        "elapsed_ms": fetched.get("elapsed_ms"),
        "url": scrub_url(source["url"]),
    }


def format_order_label(order: Dict[str, Any]) -> str:
    merchant = str(order.get("merchant") or "Unknown merchant")
    number = str(order.get("order_number") or order.get("id") or "")
    return f"{merchant}" + (f" `{number}`" if number else "")


def format_change(order: Dict[str, Any], source_result: Dict[str, Any], previous: Optional[Dict[str, Any]]) -> str:
    snap = source_result["snapshot"]
    source = source_result["source"]
    prev_snap = (previous or {}).get("snapshot") or {}
    bits = [f"- **{format_order_label(order)}** — {source.get('label', source.get('kind'))}"]
    if snap.get("status") and snap.get("status") != "unknown":
        if prev_snap.get("status") and prev_snap.get("status") != snap.get("status"):
            bits.append(f"  - Status: `{prev_snap.get('status')}` → `{snap.get('status')}`")
        else:
            bits.append(f"  - Status: `{snap.get('status')}`")
    if snap.get("eta"):
        if prev_snap.get("eta") and prev_snap.get("eta") != snap.get("eta"):
            bits.append(f"  - ETA: `{prev_snap.get('eta')}` → `{snap.get('eta')}`")
        else:
            bits.append(f"  - ETA: `{snap.get('eta')}`")
    if snap.get("error"):
        bits.append(f"  - Fetch issue: `{snap.get('error')}`")
    elif snap.get("title"):
        bits.append(f"  - Page: `{snap.get('title')}`")
    for line in (snap.get("salient_lines") or [])[:3]:
        bits.append(f"  - {line}")
    bits.append(f"  - Link: {scrub_url(source_result['url'])}")
    return "\n".join(bits)


def himalaya_available() -> bool:
    return shutil.which("himalaya") is not None and (Path.home() / ".config" / "himalaya" / "config.toml").exists()


def scan_email_candidates(settings: Dict[str, Any], previous_candidates: Dict[str, Any]) -> Tuple[List[str], Dict[str, Any]]:
    """Best-effort, disabled by default. Does not read attachments or modify mail."""
    if not settings.get("email_scan"):
        return [], previous_candidates
    if not himalaya_available():
        return ["Email scan enabled but `himalaya` or `~/.config/himalaya/config.toml` is missing."], previous_candidates

    page_size = int(settings.get("email_scan_page_size", 50))
    cmd = ["himalaya", "envelope", "list", "--page-size", str(page_size), "--output", "json"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
    except Exception as exc:
        return [f"Email scan failed to run Himalaya: {exc}"], previous_candidates
    if proc.returncode != 0:
        return ["Email scan failed: " + (proc.stderr.strip() or proc.stdout.strip())[:300]], previous_candidates
    try:
        envelopes = json.loads(proc.stdout)
    except Exception:
        return ["Email scan could not parse Himalaya JSON output."], previous_candidates
    if isinstance(envelopes, dict):
        # Himalaya versions differ; try common wrappers.
        envelopes = envelopes.get("envelopes") or envelopes.get("items") or envelopes.get("data") or []
    new_candidates: List[str] = []
    candidates = dict(previous_candidates or {})
    receipt_words = re.compile(r"\b(order|receipt|shipped|shipping|tracking|delivered|delivery|invoice|confirmation)\b", re.I)
    for env in envelopes if isinstance(envelopes, list) else []:
        subject = str(env.get("subject") or env.get("Subject") or "")
        sender = str(env.get("sender") or env.get("from") or env.get("From") or "")
        date = str(env.get("date") or env.get("Date") or "")
        msg_id = str(env.get("id") or env.get("message_id") or env.get("uid") or sha256_json([subject, sender, date]))
        if not receipt_words.search(subject):
            continue
        key = sha256_json([subject, sender, date])[:20]
        if key not in candidates:
            candidates[key] = {"subject": subject[:200], "from": sender[:120], "date": date, "message_id": msg_id, "seen_at": now_iso()}
            new_candidates.append(f"`{subject[:120]}` from `{sender[:80]}`")
    return new_candidates, candidates


def add_order(args: argparse.Namespace) -> None:
    ensure_files()
    ledger = load_json(LEDGER_PATH, default_ledger())
    orders = ledger.setdefault("orders", [])
    order_id = args.id or re.sub(r"[^a-zA-Z0-9._-]+", "-", f"{args.merchant}-{args.order_number or int(time.time())}").strip("-").lower()
    tracking: List[Dict[str, str]] = []
    for raw in args.tracking or []:
        # carrier:number or just number
        if ":" in raw:
            carrier, number = raw.split(":", 1)
        else:
            carrier, number = "", raw
        tracking.append({"carrier": carrier.strip(), "number": number.strip(), "url": ""})
    if args.tracking_url:
        if tracking:
            tracking[0]["url"] = args.tracking_url
        else:
            tracking.append({"carrier": args.carrier or "", "number": args.tracking_number or "", "url": args.tracking_url})
    elif args.tracking_number:
        tracking.append({"carrier": args.carrier or "", "number": args.tracking_number, "url": ""})
    new_order = {
        "id": order_id,
        "merchant": args.merchant,
        "order_number": args.order_number or "",
        "status_url": args.status_url or "",
        "tracking": tracking,
        "watch_full_text": bool(args.watch_full_text),
        "notes": args.notes or "",
    }
    # Upsert by id.
    for idx, existing in enumerate(orders):
        if existing.get("id") == order_id:
            orders[idx] = new_order
            break
    else:
        orders.append(new_order)
    atomic_write_json(LEDGER_PATH, ledger)
    print(f"Added/updated `{order_id}` in `{LEDGER_PATH}`")


def check_orders() -> str:
    ensure_files()
    ledger = load_json(LEDGER_PATH, default_ledger())
    state = load_json(STATE_PATH, {"schema_version": 1, "sources": {}, "updated_at": now_iso()})
    settings = ledger.get("settings") or {}
    orders = [o for o in (ledger.get("orders") or []) if not o.get("disabled")]
    previous_sources = state.setdefault("sources", {})
    changes: List[str] = []
    source_count = 0
    first_seen_count = 0

    for order in orders:
        for source in build_sources(order):
            source_count += 1
            try:
                result = check_source(order, source, settings)
            except Exception as exc:
                result = {
                    "source": source,
                    "snapshot": {"ok": False, "status": "unknown", "eta": "", "title": "", "salient_lines": [], "error": str(exc)[:200]},
                    "fingerprint": sha256_json(["error", str(exc)]),
                    "checked_at": now_iso(),
                    "url": scrub_url(source.get("url", "")),
                }
            key = source["key"]
            prev = previous_sources.get(key)
            current_record = {
                "order_id": order.get("id"),
                "merchant": order.get("merchant"),
                "order_number": order.get("order_number"),
                "source_label": source.get("label"),
                "url": scrub_url(source.get("url", "")),
                "fingerprint": result["fingerprint"],
                "snapshot": result["snapshot"],
                "checked_at": result["checked_at"],
            }
            previous_sources[key] = current_record
            if prev is None:
                first_seen_count += 1
                if settings.get("notify_on_first_seen"):
                    changes.append(format_change(order, result, None))
            elif prev.get("fingerprint") != result["fingerprint"]:
                changes.append(format_change(order, result, prev))

    email_warnings: List[str] = []
    prev_candidates = load_json(EMAIL_CANDIDATES_PATH, {}) if EMAIL_CANDIDATES_PATH.exists() else {}
    new_email_candidates, email_candidates = scan_email_candidates(settings, prev_candidates)
    if isinstance(new_email_candidates, list):
        for candidate in new_email_candidates:
            if candidate.startswith("Email scan"):
                email_warnings.append(candidate)
            else:
                changes.append("- **Possible new order email**\n  - " + candidate + f"\n  - Review candidates: `{EMAIL_CANDIDATES_PATH}`")
    if settings.get("email_scan"):
        atomic_write_json(EMAIL_CANDIDATES_PATH, email_candidates)

    state["updated_at"] = now_iso()
    state["last_run"] = {
        "checked_at": now_iso(),
        "orders": len(orders),
        "sources": source_count,
        "changes": len(changes),
        "first_seen_sources": first_seen_count,
        "email_warnings": email_warnings,
    }
    atomic_write_json(STATE_PATH, state)

    if not orders:
        return (
            f"SETUP_NEEDED Order tracker is installed but no orders are in `{LEDGER_PATH}`.\n"
            "Add one with, for example:\n"
            "`hermes-order-tracker --add --merchant 'Store' --order-number '123' --status-url 'https://...'`"
        )
    if changes:
        header = f"ALERT 📦 Order tracker: `{len(changes)}` change(s) detected at `{dt.datetime.now().strftime('%Y-%m-%d %H:%M')}`"
        footer = f"\nLedger: `{LEDGER_PATH}`"
        if email_warnings:
            footer += "\n" + "\n".join(f"Email: `{w}`" for w in email_warnings[:3])
        return header + "\n" + "\n\n".join(changes) + footer
    return f"NO_CHANGES Order tracker checked `{len(orders)}` order(s), `{source_count}` source(s). Ledger: `{LEDGER_PATH}`"


def main() -> int:
    parser = argparse.ArgumentParser(description="Quiet order/shipment monitor")
    parser.add_argument("--init", action="store_true", help="create default ledger/state files")
    parser.add_argument("--check", action="store_true", help="check all ledger orders now (default)")
    parser.add_argument("--add", action="store_true", help="add or update one order in the ledger")
    parser.add_argument("--id", help="stable order id for ledger upsert")
    parser.add_argument("--merchant", help="merchant/store name")
    parser.add_argument("--order-number", help="merchant order number")
    parser.add_argument("--status-url", help="order status URL")
    parser.add_argument("--tracking", action="append", help="tracking entry, e.g. ups:1Z999 or dhl:123456")
    parser.add_argument("--carrier", help="carrier for --tracking-number")
    parser.add_argument("--tracking-number", help="tracking number")
    parser.add_argument("--tracking-url", help="explicit tracking URL")
    parser.add_argument("--watch-full-text", action="store_true", help="fingerprint larger page text; may be noisy")
    parser.add_argument("--notes", help="private notes stored only in local ledger")
    args = parser.parse_args()

    try:
        if args.init:
            ensure_files()
            print(f"Initialized `{LEDGER_PATH}` and `{STATE_PATH}`")
            return 0
        if args.add:
            if not args.merchant:
                print("ERROR --add requires --merchant", file=sys.stderr)
                return 2
            add_order(args)
            return 0
        print(check_orders())
        return 0
    except Exception as exc:
        print(f"ERROR Order tracker failed: `{exc}`")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
