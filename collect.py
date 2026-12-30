from __future__ import annotations

import hashlib
import json
import random
import re
import sqlite3
import time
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

POLL_SECONDS = 0.8
HTML_FRAME_EVERY_N = 20
MAX_NET_BODY_BYTES = 512_000

ROLLOVER_COOLDOWN_S = 8.0
MAX_ROLLOVER_CLICKS_PER_EVENT = 2
HUB_COOLDOWN_S = 6.0
HUB_SETTLE_WAIT_S = 5.0
EVENT_TIMER_GRACE_S = 8.0
HUB_STUCK_TICKS_LIMIT = 5
ZERO_QUOTE_STREAK_LIMIT = 30
STALE_QUOTE_STREAK_LIMIT = 40
WINDOW_EXPIRY_GRACE_S = 15.0
MISSING_TIMER_CONFIRM_TICKS = 5
NO_TIMER_COOLDOWN_S = 15.0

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
TIMER_TOKEN_RE = re.compile(r"\b(\d{1,2}:\d{2}(?::\d{2})?)\b")
SETTLED_BANNER_RE = re.compile(
    r"(?:this event is closed and no longer tradable|final payouts are available|"
    r"this contract expired\.?\s*this contract is in the process of resolution|"
    r"in the process of resolution\s*\.)",
    re.IGNORECASE,
)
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
    if "/events/" in u:
        return False
    return "/prediction-markets" in u or u.rstrip("/").endswith("/predict") or "/predict?" in u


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
        cdp.send(
            "Input.dispatchMouseEvent",
            {"type": "mousePressed", "button": "left", "x": jitter_x, "y": jitter_y, "clickCount": 1},
        )
        cdp.send(
            "Input.dispatchMouseEvent",
            {"type": "mouseReleased", "button": "left", "x": jitter_x, "y": jitter_y, "clickCount": 1},
        )


def click_robinhood_top_left(page: Page, debug: bool = True) -> bool:
    old_url = page.url
    try:
        page.evaluate("() => window.scrollTo({ top: 0, behavior: 'instant' })")
    except Exception:
        pass
    time.sleep(0.2)

    selectors = (
        "header a[href='/']",
        "header a[href*='robinhood.com']",
        "nav a[href='/']",
        "header a",
    )
    for sel in selectors:
        try:
            locs = page.locator(sel)
            count = locs.count()
            for idx in range(min(count, 6)):
                el = locs.nth(idx)
                box = el.bounding_box(timeout=600)
                if not box:
                    continue
                if box["x"] < 300 and box["y"] < 140 and box["width"] > 12 and box["height"] > 12:
                    cx = box["x"] + box["width"] / 2
                    cy = box["y"] + box["height"] / 2
                    if debug:
                        print(f"[top-left] clicking Robinhood brand at ({cx:.1f}, {cy:.1f})", flush=True)
                    _human_move_and_click(page, cx, cy)
                    deadline = time.monotonic() + 2.5
                    while time.monotonic() < deadline:
                        if page.url != old_url:
                            return True
                        time.sleep(0.15)
                    return True
        except Exception:
            continue

    if debug:
        print("[top-left] fallback click at (96.0, 48.0)", flush=True)
    _human_move_and_click(page, 96.0, 48.0)
    time.sleep(1.0)
    return page.url != old_url


def roam_and_click_predict_nav(page: Page, debug: bool = True) -> bool:
    if _is_prediction_hub(page.url):
        if debug:
            print(f"[roam] already on prediction hub: {page.url}", flush=True)
        return True
    old_url = page.url
    if debug:
        print(f"[roam] browsing page before Predict nav from {old_url}", flush=True)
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
            for idx in range(min(count, 10)):
                el = locs.nth(idx)
                box = el.bounding_box(timeout=800)
                if not box:
                    continue
                if box["y"] > 260 or box["width"] <= 0 or box["height"] <= 0:
                    continue
                href = (el.get_attribute("href") or "").lower()
                if href and not (
                    "prediction-markets" in href
                    or href.rstrip("/").endswith("/predict")
                    or "/predict?" in href
                ):
                    continue
                if debug:
                    print(
                        f"[roam] clicking top nav link at ({box['x'] + box['width']/2:.1f}, {box['y'] + box['height']/2:.1f})",
                        flush=True,
                    )
                _human_move_and_click(page, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    if _is_prediction_hub(page.url) and page.url != old_url:
                        print(f"[roam] navigated via Predict click -> {page.url}", flush=True)
                        return True
                    time.sleep(0.15)
        except Exception:
            continue
    if not _is_prediction_hub(page.url):
        if debug:
            print(f"[roam] no header Predict click moved page; fallback goto {PREDICT_HUB_URL}", flush=True)
        time.sleep(random.uniform(0.6, 1.4))
        page.goto(PREDICT_HUB_URL, wait_until="domcontentloaded")
        time.sleep(HUB_SETTLE_WAIT_S)
    return _is_prediction_hub(page.url)


def hard_refresh_page(page: Page, debug: bool = True) -> None:
    if debug:
        print(f"[refresh] hard refreshing {page.url}", flush=True)
    cdp = None
    try:
        cdp = page.context.new_cdp_session(page)
        cdp.send("Page.reload", {"ignoreCache": True})
    except Exception:
        try:
            page.reload(wait_until="domcontentloaded")
        except Exception:
            pass
    finally:
        if cdp is not None:
            try:
                cdp.detach()
            except Exception:
                pass
    try:
        page.wait_for_load_state("domcontentloaded", timeout=8000)
    except Exception:
        pass
    time.sleep(random.uniform(0.8, 1.5))


def hard_refresh_then_pricing(page: Page, debug: bool = True) -> bool:
    click_robinhood_top_left(page, debug=debug)
    time.sleep(0.5)
    hard_refresh_page(page, debug=debug)
    return roam_and_click_predict_nav(page, debug=debug)


def _valid_countdown_token(token: str) -> bool:
    parts = [int(p) for p in token.split(":")]
    if len(parts) == 2:
        return 0 <= parts[0] <= 59 and 0 <= parts[1] <= 59 and (parts[0] > 0 or parts[1] > 0)
    if len(parts) == 3:
        return any(parts)
    return False


def _extract_countdown(joined: str, window_match: re.Match[str] | None) -> str | None:
    if window_match:
        tail = joined[window_match.end() : window_match.end() + 140]
        tail_clean = re.sub(
            r"^\s*(?:AM|PM|EST|EDT|ET|CST|CDT|CT|PST|PDT|PT)\b", "", tail, flags=re.I
        )
        for m in TIMER_TOKEN_RE.finditer(tail_clean):
            token = m.group(1)
            if _valid_countdown_token(token):
                return token
    header_slice = joined[:600]
    m_hdr = re.search(r"BTC\s*15\s*min", header_slice, re.I)
    if m_hdr:
        sub = header_slice[m_hdr.end() : m_hdr.end() + 180]
        sub_no_ampm = re.sub(r"\b\d{1,2}:\d{2}\s*(?:AM|PM)\b", "", sub, flags=re.I)
        for m in TIMER_TOKEN_RE.finditer(sub_no_ampm):
            token = m.group(1)
            if _valid_countdown_token(token):
                return token
    return None


def _has_active_timer(parsed: dict[str, Any]) -> bool:
    if parsed.get("is_settled"):
        return False
    countdown = (parsed.get("countdown") or "").strip()
    if not countdown:
        return False
    parts = [p for p in countdown.split(":") if p.isdigit()]
    if not parts or all(int(p) == 0 for p in parts):
        return False
    return True


def recover_if_no_active_timer(
    page: Page,
    parsed: dict[str, Any],
    last_no_timer_refresh_at: float,
    event_entered_at: float,
    missing_timer_streak: int = 0,
    confirm_ticks: int = MISSING_TIMER_CONFIRM_TICKS,
    cooldown_s: float = NO_TIMER_COOLDOWN_S,
    debug: bool = True,
) -> tuple[bool, float, int]:
    url = page.url or ""
    if "/events/" not in url:
        return False, last_no_timer_refresh_at, 0
    if _has_active_timer(parsed):
        return False, last_no_timer_refresh_at, 0
    now = time.monotonic()
    if (now - event_entered_at) < EVENT_TIMER_GRACE_S:
        return False, last_no_timer_refresh_at, 0
    streak = missing_timer_streak + 1
    if streak < confirm_ticks:
        if debug:
            print(f"[timer] missing timer streak {streak}/{confirm_ticks} on {url}", flush=True)
        return False, last_no_timer_refresh_at, streak
    if last_no_timer_refresh_at > 0 and (now - last_no_timer_refresh_at) < cooldown_s:
        return False, last_no_timer_refresh_at, streak
    if debug:
        print(
            f"[timer] confirmed no active timer ({streak} ticks, cd={parsed.get('countdown')}, "
            f"settled={parsed.get('is_settled')}) -> top-left & hard refresh",
            flush=True,
        )
    ok = hard_refresh_then_pricing(page, debug=debug)
    return ok, time.monotonic(), 0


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
    return {
        url,
        title,
        text: lines.join('\\n'),
        attrs: attrs.slice(0, 120),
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
        return float(item["value"]), item.get("updated_at") or item.get("venue_timestamp")
    except Exception:
        return None, None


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

    countdown = _extract_countdown(joined, window_m)
    raw_url = raw.get("url", "")
    event_title = None
    parts = [p for p in raw_url.split("?")[0].split("/") if p]
    if "events" in parts:
        i = parts.index("events")
        if i + 1 < len(parts):
            event_title = parts[i + 1]

    joined_l = joined.lower()
    has_live_timer = countdown is not None
    is_settled = bool(SETTLED_BANNER_RE.search(joined)) or (
        "expired_settled_banner" in raw_url.lower() and not has_live_timer
    )

    all_prices = {
        "dollars": sorted(set(ALL_DOLLARS_RE.findall(joined)))[:50],
        "cents": sorted(set(c.replace(" ", "") for c in ALL_CENTS_RE.findall(joined)))[:50],
        "pcts": sorted(set(ALL_PCT_RE.findall(joined)))[:50],
        "sides": sides,
        "bid_cents": bid_cents,
        "ask_cents": ask_cents,
    }

    parsed = {
        "event_title": event_title,
        "event_uuid": _extract_uuid(raw_url),
        "title": raw.get("title"),
        "window_label": window_m.group(1) if window_m else None,
        "countdown": countdown,
        "source_index": source_m.group(1).upper() if source_m else ("BRTI" if "brti" in joined_l else None),
        "current_price": None,
        "spot_source": None,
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
    parsed["has_live_timer"] = _has_active_timer(parsed)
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


def _should_rollover(
    url: str,
    parsed: dict[str, Any],
    zero_quote_streak: int,
    stale_quote_streak: int,
) -> bool:
    if "/events/" not in (url or "").lower():
        return False
    if parsed.get("is_settled"):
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


def _click_hub_filter(page: Page, label_regex: re.Pattern[str], debug: bool = True) -> bool:
    try:
        loc = page.locator("button, a, [role='tab'], [role='button']").filter(has_text=label_regex)
        count = loc.count()
        for i in range(min(count, 6)):
            el = loc.nth(i)
            box = el.bounding_box(timeout=1000)
            if not box or box["width"] <= 0 or box["height"] <= 0:
                continue
            if debug:
                print(f"[hub:dbg] clicking filter {label_regex.pattern}", flush=True)
            _human_move_and_click(page, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
            time.sleep(random.uniform(0.8, 1.4))
            return True
    except Exception as exc:
        if debug:
            print(f"[hub:dbg] filter {label_regex.pattern} err={exc}", flush=True)
    return False


def _find_btc_15m_candidate(page: Page, blocked: set[str]) -> dict[str, Any] | None:
    return page.evaluate(
        """(blockedList) => {
            const blocked = new Set((blockedList || []).map(s => String(s).toLowerCase()));
            const uuidRe = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/i;
            const norm = s => (s || '').replace(/\\s+/g, ' ').trim();
            const candidates = Array.from(document.querySelectorAll('a, [role="link"], button, [role="button"]'));
            const matches = [];
            for (const el of candidates) {
                const txt = norm(el.innerText || el.textContent);
                const link = el.tagName === 'A' ? el : el.closest('a') || el.querySelector('a');
                const href = (link && link.getAttribute('href')) || el.getAttribute('href') || null;
                const isBtc15m = /btc\\s*15\\s*min/i.test(txt) || (href && /btc.*15.*min/i.test(href));
                if (!isBtc15m) continue;
                const r = el.getBoundingClientRect();
                if (r.width <= 0 || r.height <= 0) continue;
                let uuid = null;
                if (href && /\\/events\\//i.test(href)) {
                    const m = href.match(uuidRe);
                    if (m) uuid = m[0].toLowerCase();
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
            const unblocked = matches.filter(m => !m.uuid || !blocked.has(m.uuid));
            const pool = unblocked.length ? unblocked : matches;
            const withHref = pool.filter(m => m.href && /\\/events\\//i.test(m.href));
            return withHref.length ? withHref[withHref.length - 1] : pool[pool.length - 1];
        }""",
        list(blocked),
    )


def enter_current_btc_15m_from_hub(
    page: Page,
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

    _click_hub_filter(page, re.compile(r"^\s*15\s*min\s*$", re.I), debug=debug)
    target = _find_btc_15m_candidate(page, blocked)
    if not target:
        _click_hub_filter(page, re.compile(r"^\s*crypto\s*$", re.I), debug=debug)
        for _ in range(3):
            target = _find_btc_15m_candidate(page, blocked)
            if target:
                break
            try:
                page.mouse.wheel(0, 550)
            except Exception:
                pass
            time.sleep(0.6)

    if not target:
        if debug:
            print("[hub:dbg] no BTC 15 min candidate found on hub", flush=True)
        return False

    if target.get("href") and "/events/" in target["href"]:
        href = target["href"]
        dest_url = href if href.startswith("http") else f"https://robinhood.com{href}"
        if debug:
            print(f"[hub:dbg] navigating to {dest_url}", flush=True)
        page.goto(dest_url, wait_until="domcontentloaded")
    else:
        _human_move_and_click(page, float(target["x"]), float(target["y"]))

    deadline = time.monotonic() + HUB_SETTLE_WAIT_S
    while time.monotonic() < deadline:
        if "/events/" in page.url and page.url != old_url and not _is_404_page(page):
            return True
        time.sleep(0.15)
    return "/events/" in page.url and not _is_404_page(page)


def attach_listeners(page: Page, conn: sqlite3.Connection) -> None:
    def on_response(resp: Response) -> None:
        try:
            url = resp.url or ""
            if "robinhood.com" not in url:
                return
            ct = (resp.headers.get("content-type") or "").lower()
            if "json" not in ct and "marketdata" not in url and "prediction" not in url:
                return
            body = resp.body()
            if not body or len(body) > MAX_NET_BODY_BYTES:
                return
            text = body.decode("utf-8", errors="replace")
            conn.execute(
                """
                INSERT INTO net_captures (captured_at, page_url, resp_url, status, body_hash, body_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (utc_now_iso(), page.url, url, resp.status, sha16(text), text),
            )
            conn.commit()
        except Exception:
            pass

    def on_websocket(ws: WebSocket) -> None:
        ws_url = ws.url or ""

        def on_frame_recv(payload: Any) -> None:
            try:
                s = payload if isinstance(payload, str) else json.dumps(payload, default=str)
                conn.execute(
                    "INSERT INTO ws_frames (captured_at, ws_url, direction, payload) VALUES (?, ?, ?, ?)",
                    (utc_now_iso(), ws_url, "recv", s[:MAX_NET_BODY_BYTES]),
                )
                conn.commit()
            except Exception:
                pass

        ws.on("framereceived", on_frame_recv)

    page.on("response", on_response)
    page.on("websocket", on_websocket)


def _select_robinhood_page(context: Any) -> Page:
    for pg in context.pages:
        try:
            if "robinhood.com" in (pg.url or ""):
                return pg
        except Exception:
            continue
    return context.pages[0] if context.pages else context.new_page()


def main() -> None:
    conn = init_db(DB_PATH)
    OUT_JSONL.parent.mkdir(parents=True, exist_ok=True)

    tick_num = 0
    last_hash: str | None = None
    last_quote_sig: tuple[Any, ...] | None = None
    zero_quote_streak = 0
    stale_quote_streak = 0
    missing_timer_streak = 0
    hub_stuck_ticks = 0
    last_no_timer_refresh_at = 0.0
    event_entered_at = time.monotonic()
    last_hub_at = 0.0
    last_rollover_window_key: str | None = None
    last_event_key: str | None = None
    last_url: str | None = None
    excluded_uuids: set[str] = set()

    with sync_playwright() as p:
        browser = p.chromium.connect_over_cdp(CDP_URL)
        context = browser.contexts[0]
        page = _select_robinhood_page(context)
        attach_listeners(page, conn)

        with OUT_JSONL.open("a", encoding="utf-8") as out_f:
            while True:
                loop_start = time.monotonic()
                try:
                    tick = extract_tick(page)
                    url = tick["page_url"]
                    parsed = tick["parsed"]

                    if url != last_url:
                        last_url = url
                        missing_timer_streak = 0
                        if "/events/" in url:
                            event_entered_at = time.monotonic()

                    cur_event = _event_key(url)
                    if cur_event != last_event_key:
                        last_event_key = cur_event
                        zero_quote_streak = 0
                        stale_quote_streak = 0
                        missing_timer_streak = 0
                        event_entered_at = time.monotonic()

                    recovered, last_no_timer_refresh_at, missing_timer_streak = recover_if_no_active_timer(
                        page,
                        parsed,
                        last_no_timer_refresh_at,
                        event_entered_at=event_entered_at,
                        missing_timer_streak=missing_timer_streak,
                        confirm_ticks=MISSING_TIMER_CONFIRM_TICKS,
                        cooldown_s=NO_TIMER_COOLDOWN_S,
                        debug=True,
                    )
                    if recovered:
                        zero_quote_streak = 0
                        stale_quote_streak = 0
                        hub_stuck_ticks = 0
                        event_entered_at = time.monotonic()
                        continue

                    if "/events/" in url:
                        spot_val, spot_ts = latest_index_spot(conn)
                        spot_src = "net_indexes_values"
                        if spot_val is not None:
                            parsed["current_price"] = spot_val
                            parsed["spot_source"] = spot_src
                            parsed["spot_updated_at"] = spot_ts
                        else:
                            spot_src = parsed.get("spot_source") or "dom"
                    else:
                        spot_src = "hub"

                    quote_sig = (
                        parsed.get("up_cents"),
                        parsed.get("down_cents"),
                        parsed.get("bid_cents"),
                        parsed.get("ask_cents"),
                    )
                    if quote_sig == last_quote_sig:
                        stale_quote_streak += 1
                    else:
                        stale_quote_streak = 0
                        last_quote_sig = quote_sig

                    if parsed.get("up_cents") == 0.0 and parsed.get("bid_cents") in (None, 0.0):
                        zero_quote_streak += 1
                    else:
                        zero_quote_streak = 0

                    tick_num += 1
                    now_iso = utc_now_iso()
                    tick_hash = sha16(json.dumps(parsed, sort_keys=True, default=str))

                    if tick_hash != last_hash:
                        last_hash = tick_hash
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
                                url,
                                tick_hash,
                                parsed.get("event_title"),
                                parsed.get("window_label"),
                                parsed.get("countdown"),
                                parsed.get("source_index"),
                                parsed.get("current_price"),
                                parsed.get("target_price"),
                                parsed.get("delta_pct"),
                                parsed.get("up_cents"),
                                parsed.get("down_cents"),
                                parsed.get("contract_cents"),
                                json.dumps(parsed.get("all_prices"), default=str),
                                json.dumps(parsed, default=str),
                            ),
                        )
                        conn.commit()

                        record = {"captured_at": now_iso, "page_url": url, "tick_hash": tick_hash, "parsed": parsed}
                        out_f.write(json.dumps(record, default=str) + "\n")
                        out_f.flush()

                    print(
                        f"{datetime.now().strftime('%a %b %d %H:%M:%S %Y')}\n"
                        f"[tick #{tick_num}] cur={parsed.get('current_price')} ({spot_src}) "
                        f"tgt={parsed.get('target_price')} up={parsed.get('up_cents')}¢ "
                        f"down={parsed.get('down_cents')}¢ bid={parsed.get('bid_cents')}¢ "
                        f"ask={parsed.get('ask_cents')}¢ cd={parsed.get('countdown')} "
                        f"settled={parsed.get('is_settled')}",
                        flush=True,
                    )

                    if _is_prediction_hub(url):
                        hub_stuck_ticks += 1
                        now_m = time.monotonic()
                        if hub_stuck_ticks >= HUB_STUCK_TICKS_LIMIT and (now_m - last_hub_at) >= HUB_COOLDOWN_S:
                            last_hub_at = now_m
                            entered = enter_current_btc_15m_from_hub(
                                page, exclude_uuids=excluded_uuids, debug=True
                            )
                            if entered:
                                hub_stuck_ticks = 0
                                event_entered_at = time.monotonic()
                        continue
                    hub_stuck_ticks = 0

                    if _should_rollover(url, parsed, zero_quote_streak, stale_quote_streak):
                        now_m = time.monotonic()
                        win_key = f"{cur_event}:{parsed.get('window_label')}"
                        if win_key != last_rollover_window_key and (now_m - last_hub_at) >= HUB_COOLDOWN_S:
                            last_rollover_window_key = win_key
                            last_hub_at = now_m
                            if parsed.get("event_uuid"):
                                excluded_uuids.add(parsed["event_uuid"])
                            click_robinhood_top_left(page, debug=True)
                            time.sleep(0.5)
                            enter_current_btc_15m_from_hub(page, exclude_uuids=excluded_uuids, debug=True)
                except Exception as exc:
                    print(f"[loop] err={exc}", flush=True)

                elapsed = time.monotonic() - loop_start
                sleep_for = max(0.05, POLL_SECONDS - elapsed)
                time.sleep(sleep_for)


if __name__ == "__main__":
    main()

