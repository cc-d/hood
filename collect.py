from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from playwright.sync_api import sync_playwright

CDP_URL = "http://127.0.0.1:9222"
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "data" / "robinhood_ui.sqlite"
OUT_JSONL = BASE_DIR / "data" / "robinhood_html_ticks.jsonl"

POLL_SECONDS = 0.5          # ~4 Hz polling; lower to 0.1 if CPU/CDP keeps up
RAW_HTML_EVERY_N = 120       # Save full HTML sample every N *changed* ticks (0 to disable)
MAX_REEL_DIGITS = 12

TARGET_RE = re.compile(r"Target\s*price[:\s]*\$([0-9,]+(?:\.[0-9]+)?)", re.IGNORECASE)
SOURCE_RE = re.compile(r"Source:\s*([A-Z0-9_-]+)", re.IGNORECASE)
PCT_RE = re.compile(r"([+-]\d+(?:\.\d+)?)%")
WINDOW_RE = re.compile(r"(\d{1,2}:\d{2}\s*[–-]\s*\d{1,2}:\d{2}\s*(?:AM|PM)\s*[A-Z]{2,4})")
COUNTDOWN_RE = re.compile(r"\b(\d{1,2}:\d{2})\b")
SIDE_CENTS_RE = re.compile(r"\b(Up|Down)\s*[·•\-–]?\s*(\d{1,3})\s*¢", re.IGNORECASE)
CONTRACT_CENTS_RE = re.compile(r"or above\s*(\d{1,3})\s*¢", re.IGNORECASE)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute("PRAGMA temp_store=MEMORY;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS html_ticks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            captured_at TEXT NOT NULL,
            page_url TEXT NOT NULL,
            tick_hash TEXT NOT NULL,
            event_title TEXT,
            window_label TEXT,
            countdown TEXT,
            source_index TEXT,
            target_price REAL,
            delta_pct REAL,
            up_cents REAL,
            down_cents REAL,
            contract_cents REAL,
            spot_guess REAL,
            parsed_json TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_html_ticks_ts ON html_ticks (captured_at, event_title)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS raw_html_samples (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            captured_at TEXT NOT NULL,
            page_url TEXT NOT NULL,
            tick_hash TEXT NOT NULL,
            html_gzip_or_text TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def _parse_float(s: str | None) -> float | None:
    if not s:
        return None
    try:
        return float(s.replace(",", "").strip())
    except ValueError:
        return None


def extract_from_dom(page: Any) -> dict[str, Any]:
    """Pull structured text + reel-free fields straight from the live DOM."""
    dom_data: dict[str, Any] = page.evaluate(
        """() => {
            const url = location.href;
            const title = document.title || '';
            const main = document.querySelector('main') || document.body;

            // Grab short leaf/component texts without huge reel spam
            const lines = [];
            const walker = document.createTreeWalker(main, NodeFilter.SHOW_TEXT);
            let node;
            while ((node = walker.nextNode())) {
                const t = node.nodeValue.replace(/\\s+/g, ' ').trim();
                if (!t) continue;
                const parent = node.parentElement;
                if (!parent) continue;
                const rect = parent.getBoundingClientRect();
                if (rect.width === 0 && rect.height === 0) continue;
                lines.push(t);
            }

            // Look for aria-labels or data-* attributes that sometimes hold exact prices
            const labeled = [];
            for (const el of main.querySelectorAll('[aria-label], [data-testid]')) {
                const al = el.getAttribute('aria-label');
                const dt = el.getAttribute('data-testid');
                if (al && (al.includes('$') || al.includes('¢') || al.toLowerCase().includes('target') || al.toLowerCase().includes('up') || al.toLowerCase().includes('down'))) {
                    labeled.push(`${dt || ''}:${al}`);
                }
            }

            return {
                url,
                title,
                text: lines.join('\\n'),
                labeled: labeled.slice(0, 80),
                html_len: document.documentElement.outerHTML.length,
            };
        }"""
    )

    text: str = dom_data.get("text", "")
    # Collapse isolated single-char reel runs like "4 \n 8 \n , \n 1" only if short
    compact_lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    joined = " ".join(compact_lines)

    target_m = TARGET_RE.search(joined)
    source_m = SOURCE_RE.search(joined)
    window_m = WINDOW_RE.search(joined)
    contract_m = CONTRACT_CENTS_RE.search(joined)

    up_cents: float | None = None
    down_cents: float | None = None
    for side, cents in SIDE_CENTS_RE.findall(joined):
        val = _parse_float(cents)
        if side.lower() == "up":
            up_cents = val
        elif side.lower() == "down":
            down_cents = val

    # Find percentage near BRTI/Source if present, else first reasonable delta
    delta_pct: float | None = None
    src_idx = joined.find("Source:")
    search_slice = joined[max(0, src_idx - 120) : src_idx + 120] if src_idx != -1 else joined[:1000]
    pct_m = PCT_RE.search(search_slice)
    if pct_m:
        delta_pct = _parse_float(pct_m.group(1))

    # Countdown near window label
    countdown: str | None = None
    if window_m:
        after_win = joined[window_m.end() : window_m.end() + 40]
        cd_m = COUNTDOWN_RE.search(after_win)
        if cd_m:
            countdown = cd_m.group(1)

    # Event title heuristic from URL slug or headings
    event_title = None
    path_parts = [p for p in dom_data.get("url", "").split("?")[0].split("/") if p]
    if "events" in path_parts:
        idx = path_parts.index("events")
        if idx + 1 < len(path_parts):
            event_title = path_parts[idx + 1]

    # Best-effort spot estimate from target + delta_pct (only when both exist)
    target_price = _parse_float(target_m.group(1)) if target_m else None
    spot_guess = None
    if target_price is not None and delta_pct is not None and abs(delta_pct) < 25:
        # Note: delta_pct on page may be relative to window open, not target; keep as rough check
        spot_guess = round(target_price * (1.0 + delta_pct / 100.0), 4)

    contract_cents = _parse_float(contract_m.group(1)) if contract_m else up_cents

    parsed = {
        "event_title": event_title,
        "window_label": window_m.group(1) if window_m else None,
        "countdown": countdown,
        "source_index": source_m.group(1).upper() if source_m else None,
        "target_price": target_price,
        "delta_pct": delta_pct,
        "up_cents": up_cents,
        "down_cents": down_cents,
        "contract_cents": contract_cents,
        "spot_guess": spot_guess,
        "labeled": dom_data.get("labeled", []),
        "html_len": dom_data.get("html_len", 0),
    }

    # Hash only the fields that matter so CSS reel animations don't flood duplicates
    sig_obj = {
        "url": dom_data.get("url"),
        "window": parsed["window_label"],
        "countdown": parsed["countdown"],
        "target": parsed["target_price"],
        "delta": parsed["delta_pct"],
        "up": parsed["up_cents"],
        "down": parsed["down_cents"],
        "contract": parsed["contract_cents"],
    }
    tick_hash = hashlib.sha256(json.dumps(sig_obj, sort_keys=True).encode()).hexdigest()[:16]

    return {
        "page_url": dom_data.get("url", ""),
        "tick_hash": tick_hash,
        "parsed": parsed,
    }


def append_jsonl(record: dict[str, Any]) -> None:
    OUT_JSONL.parent.mkdir(parents=True, exist_ok=True)
    with OUT_JSONL.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, separators=(",", ":")) + "\n")


def run_session(conn: sqlite3.Connection) -> None:
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(CDP_URL)
        context = browser.contexts[0]
        page = next(
            (pg for pg in context.pages if "/events/" in pg.url or "prediction-markets" in pg.url),
            next((pg for pg in context.pages if "robinhood.com" in pg.url), context.pages[0]),
        )
        print(f"[cdp] attached to {page.url}", flush=True)

        last_hash: str | None = None
        saved_ticks = 0
        polls = 0
        t_start = time.monotonic()

        while True:
            t0 = time.monotonic()
            polls += 1
            try:
                snap = extract_from_dom(page)
            except Exception as exc:
                # Page navigated or reloaded; let outer retry loop reattach
                raise RuntimeError(f"DOM extract failed: {exc}") from exc

            tick_hash = snap["tick_hash"]
            parsed = snap["parsed"]
            now_iso = utc_now_iso()

            if tick_hash != last_hash:
                last_hash = tick_hash
                saved_ticks += 1

                up_p = (parsed["up_cents"] / 100.0) if parsed["up_cents"] is not None else None
                down_p = (parsed["down_cents"] / 100.0) if parsed["down_cents"] is not None else None
                mid_p = None
                logit_p = None
                if up_p is not None and down_p is not None:
                    mid_p = 0.5 * (up_p + (1.0 - down_p))
                elif up_p is not None:
                    mid_p = up_p
                if mid_p is not None:
                    clipped = min(max(mid_p, 1e-4), 1.0 - 1e-4)
                    logit_p = math.log(clipped / (1.0 - clipped))

                conn.execute(
                    """
                    INSERT INTO html_ticks (
                        captured_at, page_url, tick_hash, event_title, window_label,
                        countdown, source_index, target_price, delta_pct, up_cents,
                        down_cents, contract_cents, spot_guess, parsed_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now_iso,
                        snap["page_url"],
                        tick_hash,
                        parsed["event_title"],
                        parsed["window_label"],
                        parsed["countdown"],
                        parsed["source_index"],
                        parsed["target_price"],
                        parsed["delta_pct"],
                        parsed["up_cents"],
                        parsed["down_cents"],
                        parsed["contract_cents"],
                        parsed["spot_guess"],
                        json.dumps(parsed, separators=(",", ":")),
                    ),
                )

                if RAW_HTML_EVERY_N > 0 and saved_ticks % RAW_HTML_EVERY_N == 1:
                    raw_html = page.content()
                    conn.execute(
                        """
                        INSERT INTO raw_html_samples (captured_at, page_url, tick_hash, html_gzip_or_text)
                        VALUES (?, ?, ?, ?)
                        """,
                        (now_iso, snap["page_url"], tick_hash, raw_html),
                    )

                conn.commit()

                record = {
                    "captured_at": now_iso,
                    "venue": "robinhood_html",
                    "event_title": parsed["event_title"],
                    "window_label": parsed["window_label"],
                    "countdown": parsed["countdown"],
                    "source_index": parsed["source_index"],
                    "target_price": parsed["target_price"],
                    "delta_pct": parsed["delta_pct"],
                    "up_cents": parsed["up_cents"],
                    "down_cents": parsed["down_cents"],
                    "up_prob": up_p,
                    "down_prob": down_p,
                    "mid_prob": mid_p,
                    "logit_prob": logit_p,
                    "tick_hash": tick_hash,
                }
                append_jsonl(record)

                if saved_ticks % 10 == 1 or POLL_SECONDS >= 0.5:
                    elapsed = max(time.monotonic() - t_start, 1e-3)
                    rate = polls / elapsed
                    print(
                        f"[tick #{saved_ticks}] polls={polls} ({rate:.1f}/s) "
                        f"target={parsed['target_price']} up={parsed['up_cents']}¢ "
                        f"down={parsed['down_cents']}¢ cd={parsed['countdown']}",
                        flush=True,
                    )

            dt = time.monotonic() - t0
            sleep_for = max(0.0, POLL_SECONDS - dt)
            if sleep_for > 0:
                time.sleep(sleep_for)


def main() -> None:
    conn = init_db(DB_PATH)
    backoff = 1.0
    try:
        while True:
            try:
                run_session(conn)
                backoff = 1.0
            except KeyboardInterrupt:
                raise
            except Exception as exc:
                print(f"[retry] {type(exc).__name__}: {exc} (sleep {backoff:.1f}s)", flush=True)
                time.sleep(backoff)
                backoff = min(backoff * 1.5, 15.0)
    except KeyboardInterrupt:
        print("\nStopped by user.", flush=True)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
