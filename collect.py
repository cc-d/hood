from __future__ import annotations

import hashlib
import json
import math
import random
import re
import sqlite3
import time
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from playwright.sync_api import Page, Response, WebSocket, sync_playwright

CDP_URL = "http://127.0.0.1:9222"
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "data" / "robinhood_ui.sqlite"
OUT_JSONL = BASE_DIR / "data" / "robinhood_full_ticks.jsonl"

POLL_SECONDS = 0.8               # Gentler cadence to reduce DOM/CDP bot signals
HTML_FRAME_EVERY_N = 20          # Save zlib-compressed HTML every N *changed* ticks (0 = off)
MAX_NET_BODY_BYTES = 512_000

ROLLOVER_COOLDOWN_S = 8.0
MAX_ROLLOVER_CLICKS_PER_EVENT = 2
HUB_COOLDOWN_S = 15.0
HUB_SETTLE_WAIT_S = 2.5
ZERO_QUOTE_STREAK_LIMIT = 30     # ~24s at 0.8s poll
STALE_QUOTE_STREAK_LIMIT = 40    # ~32s at 0.8s poll
WINDOW_EXPIRY_GRACE_S = 15.0

PREDICT_HUB_URL = "https://robinhood.com/us/en/prediction-markets/"
UUID_EVENT_BASE_URL = "https://robinhood.com/events"
ET_TZ = ZoneInfo("America/New_York")

UUID_RE = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.IGNORECASE)
SLUG_EVENT_PATH_RE = re.compile(r"/prediction-markets/crypto/events/", re.IGNORECASE)
BAD_PAGE_MARKERS = ("page not found", "not all those who wander are lost")
NOISE_FRAME_HOSTS = ("usercentrics.eu", "stripe.com", "stripe.network")

TARGET_RE = re.compile(
    r"(?:Target\s*price[:\s]*\$?\s*([0-9,]+(?:\.[0-9]+)?)|\$([0-9,]+(?:\.[0-9]+)?)\s+or\s+above)",
    re.IGNORECASE,
)
SOURCE_RE = re.compile(r"Source:\s*([A-Z0-9_-]+)", re.IGNORECASE)
PCT_RE = re.compile(r"([+-]\d+(?:\.\d+)?)%")
WINDOW_RE = re.compile(
    r"(\d{1,2}:\d{2}\s*[–-]\s*\d{1,2}:\d{2}\s*(?:AM|PM)\s*(?:EST|EDT|ET|CST|CDT|CT|PST|PDT|PT|[A-Z]{2,4}))"
)
WINDOW_END_RE = re.compile(
    r"(\d{1,2}:\d{2})\s*[–-]\s*(\d{1,2}:\d{2})\s*(AM|PM)\s*(EST|EDT|ET)",
    re.IGNORECASE,
)
SLUG_WINDOW_RE = re.compile(
    r"-(\d{1,2})-(\d{2})-(am|pm)-(\d{1,2})-(\d{2})-(am|pm)-(est|edt|et)-([a-z]+)-(\d{1,2})-(\d{4})",
    re.IGNORECASE,
)
COUNTDOWN_RE = re.compile(r"\b(\d{1,2}:\d{2})\b")
SIDE_CENTS_RE = re.compile(
    r"\b(?:(Up|Down)|(Yes|No))\s*[·•\-–—\s]*(\d{1,3}|--)\s*¢",
    re.IGNORECASE,
)
BID_ASK_RE = re.compile(r"Bid\s*(\d{1,3})\s*¢\s*[·•·]?\s*Ask\s*(\d{1,3})\s*¢", re.IGNORECASE)
CONTRACT_CENTS_RE = re.compile(r"or\s+above\s*(\d{1,3})\s*¢", re.IGNORECASE)
ALL_DOLLARS_RE = re.compile(r"\$[0-9][0-9,]*(?:\.[0-9]+)?")
ALL_CENTS_RE = re.compile(r"\b\d{1,3}\s*¢")
ALL_PCT_RE = re.compile(r"[+-]?\d+(?:\.\d+)?%")


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha16(payload: str | bytes) -> str:
    data = payload.encode("utf-8") if isinstance(payload, str) else payload
    return hashlib.sha256(data).hexdigest()[:16]


def _parse_float(s: str | None) -> float | None:
    if not s:
        return None
    s_clean = s.strip()
    if s_clean == "--":
        return None
    try:
        return float(s_clean.replace(",", "").replace("¢", "").strip())
    except ValueError:
        return None


def _extract_uuid(value: str | None) -> str | None:
    if not value:
        return None
    m = UUID_RE.search(value)
    return m.group(0).lower() if m else None


def _is_slug_event_url(url: str) -> bool:
    return bool(SLUG_EVENT_PATH_RE.search(url or ""))


def _is_uuid_event_url(url: str) -> bool:
    if not url or _is_slug_event_url(url):
        return False
    parsed = urlparse(url)
    parts = [p for p in parsed.path.split("/") if p]
    if "events" not in parts:
        return False
    i = parts.index("events")
    if i + 1 >= len(parts):
        return False
    return _extract_uuid(parts[i + 1]) is not None


def _canonical_uuid_event_url(event_uuid: str, expired_banner: bool = False) -> str:
    base = f"{UUID_EVENT_BASE_URL}/{event_uuid.lower()}"
    return f"{base}?source=expired_settled_banner" if expired_banner else base


def _event_key(url: str) -> str:
    parsed = urlparse(url)
    parts = [p for p in parsed.path.split("/") if p]
    if "events" in parts:
        i = parts.index("events")
        if i + 1 < len(parts):
            uid = _extract_uuid(parts[i + 1])
            return uid or parts[i + 1]
    return parsed.path


def _is_prediction_hub(url: str) -> bool:
    u = (url or "").lower()
    return "/prediction-markets" in u and "/events/" not in u


def _is_noise_frame(url: str | None) -> bool:
    u = (url or "").lower()
    if not u:
        return True
    if any(host in u for host in NOISE_FRAME_HOSTS):
        return True
    return "robinhood.com" not in u and not u.startswith("about:")


def _is_404_page(page: Page) -> bool:
    try:
        txt = (page.inner_text("body") or "").lower()
        return any(m in txt for m in BAD_PAGE_MARKERS)
    except Exception:
        return False


def _human_move_and_click(page: Page, x: float, y: float, cdp: Any | None = None) -> None:
    jitter_x = x + random.uniform(-4.0, 4.0)
    jitter_y = y + random.uniform(-3.0, 3.0)
    steps = random.randint(6, 14)
    try:
        page.mouse.move(jitter_x, jitter_y, steps=steps)
        time.sleep(random.uniform(0.06, 0.18))
        page.mouse.down()
        time.sleep(random.uniform(0.04, 0.12))
        page.mouse.up()
        return
    except Exception:
        pass
    if cdp is not None:
        cdp.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": jitter_x, "y": jitter_y})
        cdp.send("Input.dispatchMouseEvent", {"type": "mousePressed", "button": "left", "x": jitter_x, "y": jitter_y, "clickCount": 1})
        cdp.send("Input.dispatchMouseEvent", {"type": "mouseReleased", "button": "left", "x": jitter_x, "y": jitter_y, "clickCount": 1})


def roam_and_click_predict_nav(page: Page, debug: bool = True) -> bool:
    """Wander around the page naturally, then click the top Predict / Prediction markets nav link."""
    old_url = page.url
    if debug:
        print(f"[roam] browsing page before Predict nav from {old_url}", flush=True)

    try:
        vp = page.viewport_size or {"width": 1280, "height": 800}
        w, h = float(vp["width"]), float(vp["height"])
        # Gentle scroll down and back up with human mouse drift
        for frac in (0.35, 0.7, 0.25, 0.0):
            target_y = h * frac
            try:
                page.mouse.wheel(0, random.randint(180, 360) if frac < 0.8 else -500)
            except Exception:
                pass
            try:
                page.mouse.move(
                    random.uniform(w * 0.2, w * 0.8),
                    random.uniform(h * 0.2, h * 0.75),
                    steps=random.randint(6, 12),
                )
            except Exception:
                pass
            time.sleep(random.uniform(0.35, 0.85))
            if target_y == 0.0:
                try:
                    page.evaluate("() => window.scrollTo({ top: 0, behavior: 'smooth' })")
                except Exception:
                    pass
                time.sleep(random.uniform(0.4, 0.8))
    except Exception:
        pass

    # Try clicking top nav "Predict" or "Prediction markets" link first
    nav_patterns = (
        re.compile(r"^\s*predict\s*$", re.I),
        re.compile(r"^\s*prediction\s*markets\s*$", re.I),
        re.compile(r"prediction\s*markets", re.I),
    )
    for pat in nav_patterns:
        try:
            locs = page.locator("header a, nav a, header button, nav button, a, button, [role='link']").filter(
                has_text=pat
            )
            count = locs.count()
            for idx in range(min(count, 8)):
                el = locs.nth(idx)
                box = el.bounding_box(timeout=800)
                if not box:
                    continue
                if box["y"] > 220 or box["width"] <= 0 or box["height"] <= 0:
                    continue
                href = (el.get_attribute("href") or "").lower()
                if href and "prediction-markets" not in href and not href.endswith("/predict"):
                    continue
                if debug:
                    print(f"[roam] clicking top nav link at ({box['x'] + box['width']/2:.1f}, {box['y'] + box['height']/2:.1f})", flush=True)
                _human_move_and_click(page, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    if _is_prediction_hub(page.url) and page.url != old_url:
                        print(f"[roam] navigated via Predict click -> {page.url}", flush=True)
                        return True
                    time.sleep(0.15)
        except Exception:
            continue

    # Last-resort fallback to hub URL if no header link responded
    if not _is_prediction_hub(page.url):
        if debug:
            print(f"[roam] no header Predict click moved page; fallback goto {PREDICT_HUB_URL}", flush=True)
        time.sleep(random.uniform(0.6, 1.4))
        page.goto(PREDICT_HUB_URL, wait_until="domcontentloaded")
        time.sleep(HUB_SETTLE_WAIT_S)
    return _is_prediction_hub(page.url)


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
            current_price REAL,
            target_price REAL,
            delta_pct REAL,
            up_cents REAL,
            down_cents REAL,
            contract_cents REAL,
            all_prices_json TEXT,
            parsed_json TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_html_ticks_ts ON html_ticks (captured_at)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS html_frames (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            captured_at TEXT NOT NULL,
            page_url TEXT NOT NULL,
            tick_hash TEXT NOT NULL,
            html_zlib BLOB NOT NULL
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS net_captures (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            captured_at TEXT NOT NULL,
            page_url TEXT NOT NULL,
            resp_url TEXT NOT NULL,
            status INTEGER NOT NULL,
            body_hash TEXT NOT NULL,
            body_json TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_net_captures_hash ON net_captures (body_hash)")

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ws_frames (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            captured_at TEXT NOT NULL,
            ws_url TEXT NOT NULL,
            direction TEXT NOT NULL,
            payload TEXT NOT NULL
        )
        """
    )

    cols = {r[1] for r in conn.execute("PRAGMA table_info(html_ticks)")}
    if "current_price" not in cols:
        conn.execute("ALTER TABLE html_ticks ADD COLUMN current_price REAL;")
    if "all_prices_json" not in cols:
        conn.execute("ALTER TABLE html_ticks ADD COLUMN all_prices_json TEXT;")

    conn.commit()
    return conn


DOM_EXTRACT_JS = """() => {
    const root = document.body;
    const url = location.href;
    const title = document.title || '';

    const lines = [];
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    let node;
    while ((node = walker.nextNode())) {
        const t = node.nodeValue.replace(/\\s+/g, ' ').trim();
        if (!t) continue;
        const parent = node.parentElement;
        if (!parent) continue;
        const r = parent.getBoundingClientRect();
        if (r.width === 0 && r.height === 0) continue;
        lines.push(t);
    }

    const attrs = [];
    for (const el of root.querySelectorAll('[aria-label], [data-testid], [data-value], [title]')) {
        const r = el.getBoundingClientRect();
        if (r.width === 0 && r.height === 0) continue;
        const entry = {
            tag: el.tagName.toLowerCase(),
            testid: el.getAttribute('data-testid') || null,
            aria: el.getAttribute('aria-label') || null,
            val: el.getAttribute('data-value') || null,
            title: el.getAttribute('title') || null,
        };
        if (entry.testid || entry.aria || entry.val) attrs.push(entry);
    }

    const cols = [];
    for (const el of root.querySelectorAll('div, span, ul, ol')) {
        const cs = getComputedStyle(el);
        const r = el.getBoundingClientRect();
        if (r.width < 4 || r.width > 90 || r.height < 14 || r.height > 140) continue;
        const clips = cs.overflowY === 'hidden' || cs.overflowY === 'clip' || cs.overflow === 'hidden';
        if (!clips) continue;

        const digits = new Set();
        const w = document.createTreeWalker(el, NodeFilter.SHOW_TEXT);
        let n;
        while ((n = w.nextNode())) {
            const t = n.nodeValue.trim();
            if (/^[0-9.,$¢£+-]$/.test(t)) digits.add(t);
        }
        if (digits.size >= 4) {
            cols.push({ el, x: r.left, y: r.top, w: r.width, h: r.height, cy: r.top + r.height / 2 });
        }
    }

    let reelPrice = null;
    const reelCandidates = [];
    if (cols.length >= 3) {
        cols.sort((a, b) => a.y - b.y || a.x - b.x);
        const rows = [];
        for (const c of cols) {
            const row = rows.find(r => Math.abs(r[0].y - c.y) < 24);
            if (row) row.push(c);
            else rows.push([c]);
        }
        for (const row of rows) {
            row.sort((a, b) => a.x - b.x);
            const chars = row.map(col => {
                let best = '';
                let bestDist = Infinity;
                const w = document.createTreeWalker(col.el, NodeFilter.SHOW_TEXT);
                let n;
                while ((n = w.nextNode())) {
                    const t = n.nodeValue.trim();
                    if (!t) continue;
                    const range = document.createRange();
                    range.selectNodeContents(n);
                    const rect = range.getBoundingClientRect();
                    if (!rect.height) continue;
                    const dist = Math.abs((rect.top + rect.height / 2) - col.cy);
                    if (dist < bestDist) {
                        bestDist = dist;
                        best = t;
                    }
                }
                return best;
            });
            const rawStr = chars.join('');
            reelCandidates.push(rawStr);
            const cleaned = rawStr.replace(/[^0-9.,]/g, '');
            const m = cleaned.match(/([1-9]\\d{1,2}(?:,\\d{3})*(?:\\.\\d{1,4})?)/);
            if (m && !reelPrice) reelPrice = m[1];
        }
    }

    return {
        url,
        title,
        text: lines.join('\\n'),
        attrs: attrs.slice(0, 120),
        reelPrice,
        reelCandidates,
        htmlLen: document.documentElement.outerHTML.length,
    };
}"""


def latest_index_spot(conn: sqlite3.Connection) -> tuple[float | None, str | None]:
    row = conn.execute(
        """
        SELECT body_json
        FROM net_captures
        WHERE resp_url LIKE '%/marketdata/indexes/values/v1/%'
        ORDER BY id DESC
        LIMIT 1
        """
    ).fetchone()
    if not row:
        return None, None
    try:
        payload = json.loads(row[0])
        item = payload["data"][0]["data"]
        val = float(item["value"])
        ts = item.get("updated_at") or item.get("venue_timestamp")
        return val, ts
    except Exception:
        return None, None


def _find_paired_event_uuid(obj: Any, exclude: set[str], depth: int = 0) -> str | None:
    if depth > 6 or obj is None:
        return None
    if isinstance(obj, dict):
        blob = json.dumps(obj, default=str).lower()
        if "btc" in blob and ("15 min" in blob or "15-min" in blob):
            for key in ("event_id", "eventId", "id", "uuid", "contract_id", "contractId"):
                val = obj.get(key)
                if isinstance(val, str):
                    uid = _extract_uuid(val)
                    if uid and uid not in exclude:
                        return uid
        for v in obj.values():
            found = _find_paired_event_uuid(v, exclude, depth + 1)
            if found:
                return found
    elif isinstance(obj, list):
        for item in obj:
            found = _find_paired_event_uuid(item, exclude, depth + 1)
            if found:
                return found
    return None


def latest_btc_15m_uuid_from_net(conn: sqlite3.Connection, exclude_uuids: set[str] | None = None) -> str | None:
    exclude = {u.lower() for u in (exclude_uuids or set())}
    rows = conn.execute(
        """
        SELECT body_json
        FROM net_captures
        WHERE resp_url LIKE '%prediction%' OR resp_url LIKE '%event%'
        ORDER BY id DESC
        LIMIT 30
        """
    ).fetchall()
    for (body_json,) in rows:
        if not body_json:
            continue
        blob_l = body_json.lower()
        if "btc" not in blob_l or ("15 min" not in blob_l and "15-min" not in blob_l):
            continue
        try:
            payload = json.loads(body_json)
        except Exception:
            continue
        uid = _find_paired_event_uuid(payload, exclude)
        if uid:
            return uid
    return None


def extract_tick(page: Page) -> dict[str, Any]:
    raw = page.evaluate(DOM_EXTRACT_JS)
    text: str = raw.get("text", "")
    joined = " ".join(ln.strip() for ln in text.splitlines() if ln.strip())

    target_m = TARGET_RE.search(joined)
    target_price = _parse_float((target_m.group(1) or target_m.group(2)) if target_m else None)

    source_m = SOURCE_RE.search(joined)
    window_m = WINDOW_RE.search(joined)
    contract_m = CONTRACT_CENTS_RE.search(joined)

    up_cents: float | None = None
    down_cents: float | None = None
    sides: list[dict[str, Any]] = []
    for side_ud, side_yn, cents in SIDE_CENTS_RE.findall(joined):
        val = _parse_float(cents)
        label = (side_ud or side_yn or "").lower()
        sides.append({"side": label, "cents": val})
        if label in ("up", "yes"):
            up_cents = val
        elif label in ("down", "no"):
            down_cents = val

    bid_ask_m = BID_ASK_RE.search(joined)
    bid_cents = _parse_float(bid_ask_m.group(1)) if bid_ask_m else None
    ask_cents = _parse_float(bid_ask_m.group(2)) if bid_ask_m else None
    if up_cents is None and bid_cents is not None:
        up_cents = bid_cents

    src_idx = joined.find("Source:")
    pct_slice = joined[max(0, src_idx - 140) : src_idx + 140] if src_idx != -1 else joined[:1200]
    pct_m = PCT_RE.search(pct_slice)
    delta_pct = _parse_float(pct_m.group(1)) if pct_m else None

    countdown: str | None = None
    if window_m:
        cd_m = COUNTDOWN_RE.search(joined[window_m.end() : window_m.end() + 50])
        if cd_m:
            countdown = cd_m.group(1)

    current_price = _parse_float(raw.get("reelPrice"))
    spot_source = "dom_reel" if current_price is not None else None

    if current_price is None:
        for item in raw.get("attrs", []):
            blob = " ".join(str(v) for v in item.values() if v)
            if "target" in blob.lower():
                continue
            if any(k in blob.lower() for k in ("spot", "index", "price", "current")):
                m = ALL_DOLLARS_RE.search(blob)
                if m:
                    current_price = _parse_float(m.group(0)[1:])
                    spot_source = "dom_attr"
                    break

    raw_url = raw.get("url", "")
    event_title = None
    parts = [p for p in raw_url.split("?")[0].split("/") if p]
    if "events" in parts:
        i = parts.index("events")
        if i + 1 < len(parts):
            event_title = parts[i + 1]

    joined_l = joined.lower()
    has_live_timer = countdown is not None and (
        up_cents not in (None, 0.0) or down_cents not in (None, 0.0)
    )
    is_settled = (
        "this event is closed and no longer tradable" in joined_l
        or "final payouts are available" in joined_l
        or "process of resolution" in joined_l
        or ("expired_settled_banner" in raw_url.lower() and not has_live_timer)
    )

    all_prices = {
        "dollars": sorted(set(ALL_DOLLARS_RE.findall(joined)))[:50],
        "cents": sorted(set(c.replace(" ", "") for c in ALL_CENTS_RE.findall(joined)))[:50],
        "pcts": sorted(set(ALL_PCT_RE.findall(joined)))[:50],
        "sides": sides,
        "bid_cents": bid_cents,
        "ask_cents": ask_cents,
        "reel_candidates": raw.get("reelCandidates", []),
    }

    parsed = {
        "event_title": event_title,
        "event_uuid": _extract_uuid(raw_url),
        "title": raw.get("title"),
        "window_label": window_m.group(1) if window_m else None,
        "countdown": countdown,
        "source_index": source_m.group(1).upper() if source_m else ("BRTI" if "brti" in joined_l else None),
        "current_price": current_price,
        "spot_source": spot_source,
        "spot_updated_at": None,
        "target_price": target_price,
        "delta_pct": delta_pct,
        "up_cents": up_cents,
        "down_cents": down_cents,
        "bid_cents": bid_cents,
        "ask_cents": ask_cents,
        "contract_cents": _parse_float(contract_m.group(1)) if contract_m else up_cents,
        "is_settled": is_settled,
        "all_prices": all_prices,
        "attrs": raw.get("attrs", []),
        "html_len": raw.get("htmlLen", 0),
    }

    return {"page_url": raw_url, "parsed": parsed}


def _parse_window_end_et(url: str, window_label: str | None, now_et: datetime) -> datetime | None:
    candidates: list[tuple[int, int, str]] = []
    if window_label:
        m = WINDOW_END_RE.search(window_label)
        if m:
            h, mi = map(int, m.group(2).split(":"))
            candidates.append((h, mi, m.group(3).upper()))
    m_slug = SLUG_WINDOW_RE.search(url)
    if m_slug:
        candidates.append((int(m_slug.group(4)), int(m_slug.group(5)), m_slug.group(6).upper()))

    for h, mi, ampm in candidates:
        if ampm == "PM" and h != 12:
            h += 12
        elif ampm == "AM" and h == 12:
            h = 0
        end_dt = now_et.replace(hour=h, minute=mi, second=0, microsecond=0)
        if now_et.hour == 0 and h >= 22:
            end_dt -= timedelta(days=1)
        return end_dt
    return None


def _window_expired(url: str, window_label: str | None, grace_s: float = WINDOW_EXPIRY_GRACE_S) -> bool:
    now_et = datetime.now(ET_TZ)
    end_dt = _parse_window_end_et(url, window_label, now_et)
    if end_dt is None:
        return False
    return now_et > (end_dt + timedelta(seconds=grace_s))


def _is_settled_page(url: str, parsed: dict[str, Any]) -> bool:
    if "/events/" not in url:
        return False
    return bool(parsed.get("is_settled"))


def _should_rollover(
    url: str,
    parsed: dict[str, Any],
    zero_quote_streak: int,
    stale_quote_streak: int,
) -> bool:
    if "/events/" not in url:
        return False
    if _is_settled_page(url, parsed):
        return True
    if _window_expired(url, parsed.get("window_label")):
        return True
    if (
        parsed.get("up_cents") == 0.0
        and parsed.get("bid_cents") in (None, 0.0)
        and parsed.get("ask_cents") in (None, 0.0)
        and zero_quote_streak >= ZERO_QUOTE_STREAK_LIMIT
    ):
        return True
    if stale_quote_streak >= STALE_QUOTE_STREAK_LIMIT and _parse_window_end_et(
        url, parsed.get("window_label"), datetime.now(ET_TZ)
    ) is None:
        return True
    return False


def rollover_via_cdp_click(page: Page, debug: bool = True) -> tuple[bool, str | None]:
    old_url = page.url
    old_event = _event_key(old_url)
    cdp = None

    try:
        cdp = page.context.new_cdp_session(page)
    except Exception:
        cdp = None

    try:
        for frame_idx, frame in enumerate(page.frames):
            if _is_noise_frame(frame.url):
                continue
            try:
                info = frame.evaluate(
                    """() => {
                        const norm = s => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                        const uuidRe = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;
                        const spans = Array.from(document.querySelectorAll('span, button, a, [role="button"]'))
                            .filter(el => norm(el.textContent) === 'view current event');

                        const seenEls = new Set();
                        const targets = [];
                        for (const el of spans) {
                            const btn = el.closest('button, a, [role="button"]') || el;
                            for (const node of [btn, el]) {
                                if (!node || seenEls.has(node)) continue;
                                seenEls.add(node);
                                const r = node.getBoundingClientRect();
                                if (r.width <= 0 || r.height <= 0) continue;
                                if (node.disabled || node.getAttribute('aria-disabled') === 'true') continue;
                                targets.push(node);
                            }
                        }

                        const debugInfo = {
                            href: location.href,
                            matchedCount: spans.length,
                            targetCount: targets.length,
                        };
                        if (!targets.length) return { ok: false, debug: debugInfo };

                        let foundEventId = null;
                        let navTarget = null;
                        for (const node of targets) {
                            const rawHref = node.getAttribute('href') || node.getAttribute('data-href') || null;
                            if (rawHref && /\\/events\\//i.test(rawHref)) {
                                navTarget = rawHref;
                                const m = rawHref.match(uuidRe);
                                if (m) foundEventId = m[0].toLowerCase();
                            }
                        }

                        const primary = targets[0];
                        primary.scrollIntoView({ block: 'center', inline: 'nearest' });
                        const r2 = primary.getBoundingClientRect();
                        return {
                            ok: true,
                            x: r2.left + r2.width / 2,
                            y: r2.top + r2.height / 2,
                            foundEventId,
                            navTarget,
                            debug: debugInfo,
                        };
                    }"""
                )
                if not info:
                    continue

                if debug:
                    print(
                        f"[rollover:dbg] frame={frame_idx} ok={info.get('ok')} "
                        f"pt=({info.get('x')},{info.get('y')}) navTarget={info.get('navTarget')} "
                        f"eventId={info.get('foundEventId')}",
                        flush=True,
                    )

                if not info.get("ok"):
                    continue

                _human_move_and_click(page, float(info["x"]), float(info["y"]), cdp=cdp)

                deadline = time.monotonic() + 2.5
                while time.monotonic() < deadline:
                    if page.url != old_url and _event_key(page.url) != old_event and not _is_404_page(page):
                        print(f"[rollover] moved {old_url} -> {page.url}", flush=True)
                        return True, page.url
                    time.sleep(0.15)

                return False, page.url
            except Exception as exc:
                if debug:
                    print(f"[rollover:dbg] frame={frame_idx} err={exc}", flush=True)
        return False, None
    finally:
        if cdp is not None:
            try:
                cdp.detach()
            except Exception:
                pass


def enter_current_btc_15m_from_hub(
    page: Page,
    conn: sqlite3.Connection | None = None,
    exclude_uuids: set[str] | None = None,
    debug: bool = True,
) -> bool:
    old_url = page.url
    old_uuid = _extract_uuid(old_url)
    blocked = {u.lower() for u in (exclude_uuids or set())}
    if old_uuid:
        blocked.add(old_uuid)

    if not _is_prediction_hub(page.url):
        if not roam_and_click_predict_nav(page, debug=debug):
            return False

    try:
        tab_15m = page.locator("button, a, [role='tab'], [role='button']").filter(
            has_text=re.compile(r"^\s*15\s*min\s*$", re.I)
        ).first
        if tab_15m.count() > 0:
            box = tab_15m.bounding_box(timeout=1200)
            if box:
                _human_move_and_click(page, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                time.sleep(random.uniform(0.7, 1.3))
    except Exception as exc:
        if debug:
            print(f"[hub:dbg] 15 min filter err={exc}", flush=True)

    target = page.evaluate(
        """(blockedList) => {
            const blocked = new Set((blockedList || []).map(s => String(s).toLowerCase()));
            const uuidRe = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;
            const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
            const candidates = Array.from(document.querySelectorAll('a, [role="link"], button, [role="button"]'));
            const matches = [];
            for (const el of candidates) {
                const txt = norm(el.innerText || el.textContent);
                if (!/btc\\s*15\\s*min/i.test(txt)) continue;
                const r = el.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) continue;
                const href = el.getAttribute('href') || el.querySelector('a')?.getAttribute('href') || null;
                let uuid = null;
                if (href && /\\/events\\//i.test(href)) {
                    const m = href.match(uuidRe);
                    if (m && !blocked.has(m[0].toLowerCase())) uuid = m[0].toLowerCase();
                }
                matches.push({
                    txt: txt.slice(0, 120),
                    href,
                    uuid,
                    x: r.left + r.width / 2,
                    y: r.top + r.height / 2,
                });
            }
            if (!matches.length) return null;
            const withHref = matches.filter(m => m.href && /\\/events\\//i.test(m.href));
            return withHref.length ? withHref[withHref.length - 1] : matches[matches.length - 1];
        }""",
        list(blocked),
    )

    if not target:
        if conn is not None:
            paired_uuid = latest_btc_15m_uuid_from_net(conn, exclude_uuids=blocked)
            if paired_uuid:
                dest_url = _canonical_uuid_event_url(paired_uuid)
                if debug:
                    print(f"[hub:dbg] paired net uuid={paired_uuid} -> {dest_url}", flush=True)
                page.goto(dest_url, wait_until="domcontentloaded")
                if _is_404_page(page):
                    blocked.add(paired_uuid)
                    roam_and_click_predict_nav(page, debug=debug)
                    return False
                return "/events/" in page.url
        if debug:
            print("[hub:dbg] no BTC 15 min card found", flush=True)
        return False

    if debug:
        print(f"[hub:dbg] selecting BTC 15 min: {target}", flush=True)

    _human_move_and_click(page, float(target["x"]), float(target["y"]))

    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        if "/events/" in page.url and page.url != old_url:
            break
        time.sleep(0.15)

    href = target.get("href")
    if "/events/" not in page.url and href and "/events/" in href:
        dest_url = href if href.startswith("http") else f"https://robinhood.com{href}"
        time.sleep(random.uniform(0.5, 1.2))
        page.goto(dest_url, wait_until="domcontentloaded")

    try:
        page.wait_for_load_state("domcontentloaded", timeout=4000)
    except Exception:
        pass
    time.sleep(random.uniform(0.4, 0.9))

    if _is_404_page(page):
        uid = _extract_uuid(page.url) or _extract_uuid(href)
        if uid:
            blocked.add(uid)
        if debug:
            print(f"[hub:dbg] 404 on {page.url}; roaming back to Predict", flush=True)
        roam_and_click_predict_nav(page, debug=debug)
        return False

    if "/events/" in page.url:
        print(f"[hub] entered {page.url}", flush=True)
        return True
    return False


def compute_tick_hash(url: str, parsed: dict[str, Any]) -> str:
    sig = {
        "url": url,
        "window": parsed["window_label"],
        "countdown": parsed["countdown"],
        "current": parsed["current_price"],
        "target": parsed["target_price"],
        "delta": parsed["delta_pct"],
        "up": parsed["up_cents"],
        "down": parsed["down_cents"],
        "bid": parsed["bid_cents"],
        "ask": parsed["ask_cents"],
        "settled": parsed["is_settled"],
        "cents_all": parsed["all_prices"]["cents"],
        "dollars_all": parsed["all_prices"]["dollars"],
    }
    return sha16(json.dumps(sig, sort_keys=True))


def attach_network_listeners(page: Page, conn: sqlite3.Connection) -> None:
    seen_hashes: set[str] = set()

    def on_response(resp: Response) -> None:
        if resp.status != 200:
            return
        ct = (resp.headers.get("content-type") or "").lower()
        if "json" not in ct:
            return
        url_l = resp.url.lower()
        if not any(k in url_l for k in ("prediction", "event", "contract", "marketdata", "quote", "index")):
            return
        try:
            body_bytes = resp.body()
            if len(body_bytes) > MAX_NET_BODY_BYTES:
                return
            body_hash = sha16(body_bytes)
            if body_hash in seen_hashes:
                return
            seen_hashes.add(body_hash)
            if len(seen_hashes) > 50_000:
                seen_hashes.clear()
            conn.execute(
                """
                INSERT INTO net_captures (captured_at, page_url, resp_url, status, body_hash, body_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (utc_now_iso(), page.url, resp.url, resp.status, body_hash, body_bytes.decode("utf-8", errors="replace")),
            )
            conn.commit()
        except Exception:
            pass

    def on_ws(ws: WebSocket) -> None:
        ws.on(
            "framereceived",
            lambda payload: conn.execute(
                "INSERT INTO ws_frames (captured_at, ws_url, direction, payload) VALUES (?, ?, 'in', ?)",
                (utc_now_iso(), ws.url, str(payload)[:200_000]),
            ),
        )
        ws.on(
            "framesent",
            lambda payload: conn.execute(
                "INSERT INTO ws_frames (captured_at, ws_url, direction, payload) VALUES (?, ?, 'out', ?)",
                (utc_now_iso(), ws.url, str(payload)[:200_000]),
            ),
        )

    page.on("response", on_response)
    page.on("websocket", on_ws)


def append_jsonl(record: dict[str, Any]) -> None:
    OUT_JSONL.parent.mkdir(parents=True, exist_ok=True)
    with OUT_JSONL.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, separators=(",", ":")) + "\n")


def _pick_page(context: Any) -> Page:
    return next(
        (pg for pg in context.pages if "/events/" in pg.url or "prediction-markets" in pg.url),
        next((pg for pg in context.pages if "robinhood.com" in pg.url), context.pages[0]),
    )


def run_session(conn: sqlite3.Connection) -> None:
    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(CDP_URL)
        context = browser.contexts[0]
        page = _pick_page(context)
        attached_id = id(page)
        print(f"[cdp] attached to {page.url}", flush=True)
        attach_network_listeners(page, conn)

        last_hash: str | None = None
        last_event: str | None = _event_key(page.url)
        last_quote_sig: tuple[Any, ...] | None = None
        saved_ticks = 0
        polls = 0
        t0_run = time.monotonic()
        last_rollover_ts = 0.0
        last_hub_ts = 0.0
        zero_quote_streak = 0
        stale_quote_streak = 0
        rollover_attempts: dict[str, int] = {}
        retired_uuids: set[str] = set()

        while True:
            print(time.ctime())
            t0 = time.monotonic()
            polls += 1

            if page.is_closed():
                page = _pick_page(context)
                if id(page) != attached_id:
                    attached_id = id(page)
                    attach_network_listeners(page, conn)
                    print(f"[cdp] reattached to {page.url}", flush=True)

            if _is_404_page(page):
                uid = _extract_uuid(page.url)
                if uid:
                    retired_uuids.add(uid)
                now_m = time.monotonic()
                if now_m - last_hub_ts >= HUB_COOLDOWN_S:
                    last_hub_ts = now_m
                    print(f"[guard] 404 detected on {page.url}; roaming back to Predict", flush=True)
                    roam_and_click_predict_nav(page, debug=True)
                    enter_current_btc_15m_from_hub(page, conn=conn, exclude_uuids=retired_uuids, debug=True)
                    attach_network_listeners(page, conn)
                    last_hash = None
                    zero_quote_streak = 0
                    stale_quote_streak = 0
                    last_quote_sig = None
                    continue

            snap = extract_tick(page)
            parsed = snap["parsed"]

            cur_event = _event_key(page.url)
            if cur_event != last_event:
                print(f"[event] {last_event} -> {cur_event} ({page.url})", flush=True)
                rollover_attempts.pop(last_event or "", None)
                last_event = cur_event
                last_hash = None
                zero_quote_streak = 0
                stale_quote_streak = 0
                last_quote_sig = None

            if parsed["up_cents"] == 0.0 and parsed["bid_cents"] in (None, 0.0) and parsed["ask_cents"] in (None, 0.0):
                zero_quote_streak += 1
            else:
                zero_quote_streak = 0

            quote_sig = (
                parsed.get("up_cents"),
                parsed.get("down_cents"),
                parsed.get("bid_cents"),
                parsed.get("ask_cents"),
            )
            if quote_sig == last_quote_sig and any(v is not None for v in quote_sig):
                stale_quote_streak += 1
            else:
                last_quote_sig = quote_sig
                stale_quote_streak = 0

            if parsed["current_price"] is None:
                spot_val, spot_ts = latest_index_spot(conn)
                if spot_val is not None:
                    parsed["current_price"] = spot_val
                    parsed["spot_source"] = "net_indexes_values"
                    parsed["spot_updated_at"] = spot_ts

            if _is_prediction_hub(page.url):
                now_m = time.monotonic()
                if now_m - last_hub_ts >= HUB_COOLDOWN_S:
                    last_hub_ts = now_m
                    if enter_current_btc_15m_from_hub(page, conn=conn, exclude_uuids=retired_uuids, debug=True):
                        attach_network_listeners(page, conn)
                        last_hash = None
                        zero_quote_streak = 0
                        stale_quote_streak = 0
                        last_quote_sig = None
                        continue

            if _should_rollover(page.url, parsed, zero_quote_streak, stale_quote_streak):
                ev_key = _event_key(page.url)
                cur_uuid = _extract_uuid(page.url)
                now_m = time.monotonic()
                if now_m - last_rollover_ts >= ROLLOVER_COOLDOWN_S:
                    attempts = rollover_attempts.get(ev_key, 0)
                    if attempts < MAX_ROLLOVER_CLICKS_PER_EVENT:
                        rollover_attempts[ev_key] = attempts + 1
                        last_rollover_ts = now_m
                        moved, _ = rollover_via_cdp_click(page, debug=True)
                        if moved and _event_key(page.url) != ev_key:
                            if cur_uuid:
                                retired_uuids.add(cur_uuid)
                            attach_network_listeners(page, conn)
                            last_hash = None
                            zero_quote_streak = 0
                            stale_quote_streak = 0
                            last_quote_sig = None
                            continue
                    else:
                        if cur_uuid:
                            retired_uuids.add(cur_uuid)
                        print(f"[rollover] cap reached for {ev_key}; roaming to Predict nav", flush=True)
                        rollover_attempts[ev_key] = 0
                        last_rollover_ts = now_m
                        last_hub_ts = now_m
                        roam_and_click_predict_nav(page, debug=True)
                        enter_current_btc_15m_from_hub(page, conn=conn, exclude_uuids=retired_uuids, debug=True)
                        attach_network_listeners(page, conn)
                        last_hash = None
                        zero_quote_streak = 0
                        stale_quote_streak = 0
                        last_quote_sig = None
                        continue

            tick_hash = compute_tick_hash(snap["page_url"], parsed)

            if tick_hash != last_hash:
                last_hash = tick_hash
                saved_ticks += 1
                now_iso = utc_now_iso()

                up_p = (parsed["up_cents"] / 100.0) if parsed["up_cents"] is not None else None
                down_p = (parsed["down_cents"] / 100.0) if parsed["down_cents"] is not None else None
                mid_p = 0.5 * (up_p + (1.0 - down_p)) if (up_p is not None and down_p is not None) else up_p
                logit_p = None
                if mid_p is not None:
                    clipped = min(max(mid_p, 1e-4), 1.0 - 1e-4)
                    logit_p = math.log(clipped / (1.0 - clipped))

                conn.execute(
                    """
                    INSERT INTO html_ticks (
                        captured_at, page_url, tick_hash, event_title, window_label,
                        countdown, source_index, current_price, target_price, delta_pct,
                        up_cents, down_cents, contract_cents, all_prices_json, parsed_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now_iso,
                        snap["page_url"],
                        tick_hash,
                        parsed["event_title"],
                        parsed["window_label"],
                        parsed["countdown"],
                        parsed["source_index"],
                        parsed["current_price"],
                        parsed["target_price"],
                        parsed["delta_pct"],
                        parsed["up_cents"],
                        parsed["down_cents"],
                        parsed["contract_cents"],
                        json.dumps(parsed["all_prices"], separators=(",", ":")),
                        json.dumps(parsed, separators=(",", ":")),
                    ),
                )

                if HTML_FRAME_EVERY_N > 0 and saved_ticks % HTML_FRAME_EVERY_N == 1:
                    compressed = zlib.compress(page.content().encode("utf-8"), level=6)
                    conn.execute(
                        "INSERT INTO html_frames (captured_at, page_url, tick_hash, html_zlib) VALUES (?, ?, ?, ?)",
                        (now_iso, snap["page_url"], tick_hash, compressed),
                    )

                conn.commit()

                append_jsonl(
                    {
                        "captured_at": now_iso,
                        "venue": "robinhood_predict_full",
                        "event_title": parsed["event_title"],
                        "event_uuid": parsed["event_uuid"],
                        "window_label": parsed["window_label"],
                        "countdown": parsed["countdown"],
                        "source_index": parsed["source_index"],
                        "current_price": parsed["current_price"],
                        "spot_source": parsed["spot_source"],
                        "spot_updated_at": parsed["spot_updated_at"],
                        "target_price": parsed["target_price"],
                        "delta_pct": parsed["delta_pct"],
                        "up_cents": parsed["up_cents"],
                        "down_cents": parsed["down_cents"],
                        "bid_cents": parsed["bid_cents"],
                        "ask_cents": parsed["ask_cents"],
                        "up_prob": up_p,
                        "down_prob": down_p,
                        "mid_prob": mid_p,
                        "logit_prob": logit_p,
                        "is_settled": parsed["is_settled"],
                        "all_prices": parsed["all_prices"],
                        "tick_hash": tick_hash,
                    }
                )

                if saved_ticks <= 3 or saved_ticks % 10 == 1 or POLL_SECONDS >= 0.5:
                    rate = polls / max(time.monotonic() - t0_run, 1e-3)
                    print(
                        f"[tick #{saved_ticks}] {rate:.1f}Hz cur={parsed['current_price']} "
                        f"({parsed['spot_source']}) tgt={parsed['target_price']} "
                        f"up={parsed['up_cents']}¢ down={parsed['down_cents']}¢ "
                        f"bid={parsed['bid_cents']}¢ ask={parsed['ask_cents']}¢ "
                        f"cd={parsed['countdown']} settled={parsed['is_settled']}",
                        flush
                        =True,
                    )

            sleep_for = max(0.0, POLL_SECONDS - (time.monotonic() - t0))
            if sleep_for > 0:
                time.sleep(sleep_for + random.uniform(0.0, 0.25))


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