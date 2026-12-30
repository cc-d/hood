from __future__ import annotations

import argparse
import json
import math
import os
import select
import shutil
import sqlite3
import subprocess
import sys
import termios
import threading
import time
import tty
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ANSI = {
    "reset": "\033[0m",
    "bold": "\033[1m",
    "dim": "\033[2m",
    "green": "\033[92m",
    "blue": "\033[94m",
    "teal": "\033[36m",
    "yellow": "\033[93m",
    "red": "\033[91m",
    "magenta": "\033[95m",
    "cyan": "\033[96m",
    "white": "\033[97m",
}


def trigger_audio_alert(
    mode: str,
    message: str = "",
    sound_file: Path | None = None,
    tts: bool = False,
) -> None:
    """Fire a non-blocking audio alert (macOS afplay/say -> BEL fallback)."""
    if mode == "none":
        return

    def _worker() -> None:
        if sound_file and sound_file.exists() and shutil.which("afplay"):
            subprocess.run(
                ["afplay", str(sound_file)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
            return
        if sys.platform == "darwin":
            sys_sound = (
                "/System/Library/Sounds/Glass.aiff"
                if mode == "buy"
                else "/System/Library/Sounds/Sosumi.aiff"
            )
            if os.path.exists(sys_sound) and shutil.which("afplay"):
                subprocess.run(
                    ["afplay", sys_sound],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            if tts and message and shutil.which("say"):
                subprocess.run(
                    ["say", "-r", "210", message],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
                return
        try:
            sys.stdout.write("\a")
            sys.stdout.flush()
        except Exception:
            pass

    threading.Thread(target=_worker, daemon=True).start()


class RawTerminalKeys:
    """Non-blocking single-key reader for POSIX terminals."""

    def __init__(self, enabled: bool) -> None:
        self.enabled = enabled and sys.stdin.isatty()
        self.fd = sys.stdin.fileno() if self.enabled else -1
        self.old_attrs: list[Any] | None = None

    def __enter__(self) -> "RawTerminalKeys":
        if self.enabled:
            self.old_attrs = termios.tcgetattr(self.fd)
            tty.setcbreak(self.fd)
        return self

    def __exit__(self, *_: Any) -> None:
        if self.enabled and self.old_attrs is not None:
            termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old_attrs)

    def poll_keys(self) -> list[str]:
        if not self.enabled:
            return []
        keys: list[str] = []
        while True:
            rlist, _, _ = select.select([self.fd], [], [], 0.0)
            if not rlist:
                break
            ch = os_read_char(self.fd)
            if not ch:
                break
            keys.append(ch)
        return keys

    def prompt_line(self, prompt: str) -> str:
        """Temporarily restore normal line editing to read a short value (e.g. price)."""
        if not self.enabled:
            return input(prompt).strip()
        assert self.old_attrs is not None
        termios.tcsetattr(self.fd, termios.TCSADRAIN, self.old_attrs)
        try:
            return input(prompt).strip()
        finally:
            tty.setcbreak(self.fd)


def os_read_char(fd: int) -> str:
    try:
        data = os.read(fd, 1)
        return data.decode("utf-8", errors="ignore")
    except OSError:
        return ""


def parse_price_input(raw: str) -> float | None:
    s = raw.strip().replace("$", "").replace("¢", "")
    if not s:
        return None
    try:
        val = float(s)
    except ValueError:
        return None
    if not math.isfinite(val) or val <= 0:
        return None
    if val >= 1.0:
        val /= 100.0
    if val <= 0.005 or val >= 0.995:
        return None
    return round(val, 4)


def parse_ts(val: Any) -> float | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        x = float(val)
        return x / 1000.0 if x > 1e12 else x
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return None
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            return datetime.fromisoformat(s).astimezone(timezone.utc).timestamp()
        except ValueError:
            try:
                x = float(s)
                return x / 1000.0 if x > 1e12 else x
            except ValueError:
                return None
    return None


def parse_countdown_elapsed_s(countdown: str | None, window_s: float = 900.0) -> float | None:
    if not countdown or ":" not in countdown:
        return None
    parts = countdown.strip().split(":")
    if len(parts) != 2:
        return None
    try:
        rem = int(parts[0]) * 60 + int(parts[1])
        if 0 <= rem <= window_s:
            return float(window_s - rem)
    except ValueError:
        return None
    return None


def norm_prob(val: Any, allow_extreme: bool = False) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str):
        cleaned = "".join(ch for ch in val if ch.isdigit() or ch == ".")
        if not cleaned:
            return None
        val = cleaned
    try:
        x = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(x) or x < 0:
        return None
    if x > 1.0:
        x /= 100.0
    if allow_extreme:
        return max(0.0, min(1.0, x))
    if x <= 0.01 or x >= 0.99:
        return None
    return x


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(r["name"]) for r in rows}
    except Exception:
        return set()


def _summarize_orders(orders: list[dict[str, Any]]) -> tuple[str, float | None, float, float]:
    """Return (dominant_side, weighted_avg_entry, total_contracts, total_stake) for FILL orders."""
    fills = [o for o in orders if o.get("kind", "FILL") == "FILL" and float(o.get("qty", 0)) > 0]
    if not fills:
        return "NONE", None, 0.0, 0.0
    by_side: dict[str, tuple[float, float]] = {}
    for o in fills:
        side = str(o["side"]).upper()
        qty = float(o["qty"])
        px = float(o["px"])
        prev_q, prev_cost = by_side.get(side, (0.0, 0.0))
        by_side[side] = (prev_q + qty, prev_cost + qty * px)
    dom_side, (dom_q, dom_cost) = max(by_side.items(), key=lambda kv: kv[1][0])
    avg_entry = dom_cost / dom_q if dom_q > 0 else None
    return dom_side, avg_entry, dom_q, round(dom_cost, 2)


def load_historical_benchmarks(
    conn: sqlite3.Connection,
    fee_rate: float,
    slippage: float,
    limit_rows: int = 2000,
) -> dict[str, float]:
    """Continuous/unbucketed historical expectancy summary across recent completed windows."""
    base_sql = """
        SELECT captured_at, window_label, up_cents, down_cents, target_price, current_price
        FROM html_ticks
        ORDER BY id DESC
    """
    if limit_rows and limit_rows > 0:
        rows = conn.execute(base_sql + " LIMIT ?", (limit_rows,)).fetchall()
    else:
        rows = conn.execute(base_sql).fetchall()
    rows = list(reversed(rows))
    grouped: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        ts = parse_ts(r["captured_at"])
        if ts is None:
            continue
        win = str(r["window_label"] or int(ts // 900))
        grouped.setdefault(win, []).append(
            {
                "ts": ts,
                "up": norm_prob(r["up_cents"]),
                "dn": norm_prob(r["down_cents"]),
                "tgt": float(r["target_price"]) if r["target_price"] is not None else None,
                "cur": float(r["current_price"]) if r["current_price"] is not None else None,
            }
        )
    pnls: list[float] = []
    wins: list[int] = []
    for items in grouped.values():
        last_cur = next((x["cur"] for x in reversed(items) if x["cur"] is not None), None)
        last_tgt = next((x["tgt"] for x in reversed(items) if x["tgt"] is not None), None)
        if last_cur is None or last_tgt is None:
            continue
        outcome_up = 1 if last_cur >= last_tgt else 0
        quoted = [x for x in items if x["up"] is not None and x["dn"] is not None]
        if not quoted:
            continue
        step = max(1, len(quoted) // 8)
        for x in quoted[::step]:
            side_up = x["up"] >= 0.5
            px = min(0.99, (x["up"] if side_up else x["dn"]) + slippage)
            won = (outcome_up == 1) if side_up else (outcome_up == 0)
            pnl = ((1.0 - fee_rate) / px - 1.0) if won else -1.0
            pnls.append(pnl)
            wins.append(1 if won else 0)
    if not pnls:
        return {}
    return {
        "n": float(len(pnls)),
        "avg_pnl": sum(pnls) / len(pnls),
        "wr": (sum(wins) / len(wins)) * 100.0,
    }


def fetch_latest_state(
    conn: sqlite3.Connection,
    target_fallback: float | None,
    cached_spot: tuple[float, float] | None = None,
) -> dict[str, Any] | None:
    cols = _table_columns(conn, "html_ticks")
    optional_cols = [
        c
        for c in (
            "bid_cents",
            "ask_cents",
            "buy_cents",
            "sell_cents",
            "position_side",
            "placed_orders_count",
            "parsed_json",
        )
        if c in cols
    ]
    select_cols = [
        "id",
        "captured_at",
        "window_label",
        "countdown",
        "up_cents",
        "down_cents",
        "target_price",
        "current_price",
        *optional_cols,
    ]
    row = conn.execute(
        f"""
        SELECT {", ".join(select_cols)}
        FROM html_ticks
        ORDER BY id DESC
        LIMIT 1
        """
    ).fetchone()
    if not row:
        return None

    extra: dict[str, Any] = {}
    if "parsed_json" in cols and row["parsed_json"]:
        try:
            extra = json.loads(row["parsed_json"]) or {}
        except Exception:
            extra = {}

    now_ts = time.time()
    cap_ts = parse_ts(row["captured_at"]) or now_ts
    quote_age_s = max(0.0, now_ts - cap_ts)

    up_px = norm_prob(row["up_cents"], allow_extreme=True)
    down_px = norm_prob(row["down_cents"], allow_extreme=True)
    bid_px = norm_prob(row["bid_cents"] if "bid_cents" in cols else extra.get("bid_cents"), allow_extreme=True)
    ask_px = norm_prob(row["ask_cents"] if "ask_cents" in cols else extra.get("ask_cents"), allow_extreme=True)
    buy_px = norm_prob(row["buy_cents"] if "buy_cents" in cols else extra.get("buy_cents"), allow_extreme=True)
    sell_px = norm_prob(row["sell_cents"] if "sell_cents" in cols else extra.get("sell_cents"), allow_extreme=True)
    pos_side_ui = (
        (row["position_side"] if "position_side" in cols else extra.get("position_side")) or ""
    ).upper()
    placed_orders_count = int(
        (row["placed_orders_count"] if "placed_orders_count" in cols else extra.get("placed_orders_count")) or 0
    )

    target = float(row["target_price"]) if row["target_price"] is not None else target_fallback
    elapsed_s = parse_countdown_elapsed_s(row["countdown"])
    quote_source = "LIVE"

    if up_px is None or down_px is None:
        recent_rows = conn.execute(
            """
            SELECT id, captured_at, window_label, countdown, up_cents, down_cents, target_price, current_price
            FROM html_ticks
            ORDER BY id DESC
            LIMIT 12
            """
        ).fetchall()
        for rr in recent_rows:
            r_up = norm_prob(rr["up_cents"], allow_extreme=True)
            r_dn = norm_prob(rr["down_cents"], allow_extreme=True)
            r_ts = parse_ts(rr["captured_at"]) or cap_ts
            if (cap_ts - r_ts) <= 25.0:
                if up_px is None and r_up is not None:
                    up_px = r_up
                    quote_source = "RECENT"
                if down_px is None and r_dn is not None:
                    down_px = r_dn
                    quote_source = "RECENT"
                if target is None and rr["target_price"] is not None:
                    target = float(rr["target_price"])
                if up_px is not None and down_px is not None:
                    break

    mid_px: float | None = None
    if bid_px is not None and ask_px is not None:
        mid_px = round((bid_px + ask_px) / 2.0, 4)
    elif bid_px is not None:
        mid_px = bid_px
    elif ask_px is not None:
        mid_px = ask_px

    if up_px is None and mid_px is not None:
        if pos_side_ui in ("NO", "DOWN"):
            down_px = down_px if down_px is not None else mid_px
            up_px = round(max(0.0, min(1.0, 1.0 - down_px)), 4)
        else:
            up_px = mid_px
            down_px = down_px if down_px is not None else round(max(0.0, min(1.0, 1.0 - up_px)), 4)

    disp_up_px = up_px
    disp_down_px = down_px
    quote_inferred = False
    if disp_up_px is None and disp_down_px is not None:
        disp_up_px = round(max(0.0, min(1.0, 1.0 - disp_down_px)), 4)
        quote_inferred = True
    elif disp_down_px is None and disp_up_px is not None:
        disp_down_px = round(max(0.0, min(1.0, 1.0 - disp_up_px)), 4)
        quote_inferred = True

    # Keep eval-safe quotes (allow extreme only if explicitly present on both sides)
    eval_up_px = disp_up_px
    eval_down_px = disp_down_px
    if eval_up_px is not None and (eval_up_px <= 0.01 or eval_up_px >= 0.99):
        eval_up_px = None
    if eval_down_px is not None and (eval_down_px <= 0.01 or eval_down_px >= 0.99):
        eval_down_px = None

    if buy_px is None:
        buy_px = ask_px if ask_px is not None else disp_up_px
    if sell_px is None:
        sell_px = bid_px if bid_px is not None else (
            round(max(0.0, min(1.0, 1.0 - buy_px)), 4) if buy_px is not None else None
        )

    spot: float | None = None
    spot_age_s: float | None = None
    if cached_spot is not None and (now_ts - cached_spot[1]) < 1.5:
        spot = cached_spot[0]
        spot_age_s = max(0.0, now_ts - cached_spot[1])
    else:
        net_rows = conn.execute(
            """
            SELECT captured_at, body_json
            FROM net_captures
            WHERE resp_url LIKE '%/marketdata/indexes/values/v1/%'
            ORDER BY id DESC
            LIMIT 3
            """
        ).fetchall()
        for nr in net_rows:
            try:
                payload = json.loads(nr["body_json"] or "{}")
                items = payload.get("data") or []
                if isinstance(items, list) and items:
                    d = (items[0] or {}).get("data") or {}
                    val = d.get("value")
                    if val is not None:
                        px = float(val)
                        if math.isfinite(px) and px > 1000:
                            spot = px
                            upd = parse_ts(d.get("updated_at")) or parse_ts(nr["captured_at"]) or cap_ts
                            spot_age_s = max(0.0, now_ts - upd)
                            break
            except Exception:
                continue
    if spot is None and row["current_price"] is not None:
        px = float(row["current_price"])
        if math.isfinite(px) and px > 1000:
            spot = px
            spot_age_s = max(0.0, now_ts - cap_ts)

    return {
        "tick_id": row["id"],
        "window_label": row["window_label"],
        "countdown": row["countdown"],
        "elapsed_s": elapsed_s,
        "up_px": eval_up_px,
        "down_px": eval_down_px,
        "disp_up_px": disp_up_px,
        "disp_down_px": disp_down_px,
        "quote_age_s": quote_age_s,
        "bid_px": bid_px,
        "ask_px": ask_px,
        "buy_px": buy_px,
        "sell_px": sell_px,
        "placed_orders_count": placed_orders_count,
        "quote_source": quote_source,
        "quote_inferred": quote_inferred,
        "target": target,
        "spot": spot,
        "spot_age_s": spot_age_s,
    }


def _abs_ev_band(
    q: float,
    px: float,
    fee_rate: float,
    slip_min: float,
    slip_max: float,
    mkt_q: float | None = None,
    min_entry_px: float = 0.05,
) -> tuple[float, float, float]:
    if px <= 0.0 or not math.isfinite(px):
        return (-1.0, -1.0, -1.0)

    slip_mid = 0.5 * (slip_min + slip_max)
    if px < min_entry_px:
        tail_mult = 2.5
    elif px < 0.20 or px > 0.85:
        tail_mult = 1.5
    else:
        tail_mult = 1.0

    prop_floor = px * 0.15 if px < 0.15 else 0.0
    s_lo = max(slip_max * tail_mult, prop_floor * 1.25)
    s_mid = max(slip_mid * tail_mult, prop_floor)
    s_hi = max(slip_min * tail_mult, prop_floor * 0.75)

    c_lo = min(0.99, max(px, px + s_lo))
    c_mid = min(0.99, max(px, px + s_mid))
    c_hi = min(0.99, max(px, px + s_hi))

    anchor = mkt_q if mkt_q is not None else q
    extreme_weight = 1.0 - min(1.0, abs(px - 0.5) * 2.0)
    q_eff = max(0.005, min(0.995, extreme_weight * q + (1.0 - extreme_weight) * anchor))
    band = 0.02 + 0.04 * extreme_weight

    q_lo = max(0.005, q_eff - band)
    q_hi = min(0.995, q_eff + band)

    net = 1.0 - fee_rate
    ev_lo = (q_lo * net) / c_lo - 1.0
    ev_mid = (q_eff * net) / c_mid - 1.0
    ev_hi = (q_hi * net) / c_hi - 1.0

    # Keep a real spread on <5c quotes instead of collapsing to [-0.05..-0.05]
    if px < min_entry_px:
        ev_hi = min(ev_hi, -0.25)
        ev_mid = min(ev_mid, -0.65)
        ev_lo = min(ev_lo, -0.95)

    vals = sorted((ev_lo, ev_mid, ev_hi))
    return (vals[0], vals[1], vals[2])
def _blended_entry(
    pos_side: str,
    pos_entry: float | None,
    pos_contracts: float,
    side: str,
    add_px: float,
    add_qty: int,
) -> tuple[float, float]:
    """Return (avg_entry_px, total_contracts) if adding to same side, else (add_px, add_qty)."""
    if pos_side == side and pos_entry and pos_entry > 0 and pos_contracts > 0 and add_qty > 0:
        tot_q = pos_contracts + add_qty
        avg_px = (pos_entry * pos_contracts + add_px * add_qty) / tot_q
        return avg_px, tot_q
    return add_px, float(max(1, add_qty))


def evaluate_ev(
    state: dict[str, Any],
    hist: dict[str, float],
    fee_rate: float,
    slippage_min: float,
    slippage_max: float,
    min_ev: float,
    max_price: float,
    bankroll: float,
    kelly_frac: float,
    max_stake_frac: float,
    stale_s: float,
    min_hist_n: int,
    min_hist_avg: float,
    require_hist_gate: bool,
    pos_side: str = "NONE",
    pos_entry: float | None = None,
    pos_contracts: float = 0.0,
    draft_qty: int = 1,
    add_ev_buffer: float = 0.0,
) -> dict[str, Any]:
    up_px = state["up_px"] if state["up_px"] is not None else state.get("disp_up_px")
    down_px = state["down_px"] if state["down_px"] is not None else state.get("disp_down_px")
    spot = state["spot"]
    target = state["target"]
    elapsed_s = state["elapsed_s"] if state["elapsed_s"] is not None else 450.0
    age_s = state["spot_age_s"]
    quote_age_s = state.get("quote_age_s")

    hist_ok = True
    hist_reason = ""
    if hist:
        if hist["n"] < min_hist_n:
            hist_ok = False
            hist_reason = f"HIST_N<{min_hist_n}"
        elif hist["avg_pnl"] < min_hist_avg:
            hist_ok = False
            hist_reason = f"HIST_AVG<{min_hist_avg:+.2f}"

    def base_result(action: str, side: str, reason: str, conf: float = 0.0) -> dict[str, Any]:
        return {
            "action": action,
            "side": side,
            "reason": reason,
            "stake": 0.0,
            "rec_qty": 0,
            "confidence": conf,
            "ev_range": (0.0, 0.0, 0.0),
            "avg_ev_range": (0.0, 0.0, 0.0),
            "avg_entry": None,
            "is_avg_down": False,
            "u_mid": 0.0,
            "d_mid": 0.0,
            "q_up": 0.5,
            "q_down": 0.5,
            "elapsed_s": elapsed_s,
            "gap_to_buy": None,
            "hist_ok": hist_ok,
            "px": None,
        }

    if up_px is None or down_px is None:
        return base_result("PASS", "NONE", "NO_QUOTES", 0.0)
    if quote_age_s is not None and quote_age_s > max(stale_s * 3.0, 30.0):
        return base_result("PASS", "NONE", f"QUOTE_STALE_{quote_age_s:.0f}S", 0.05)

    overround = up_px + down_px
    if overround <= 0.05 or overround > 1.15:
        return base_result("PASS", "NONE", f"WIDE_OV_{overround:.2f}", 0.1)

    mkt_q_up = up_px / overround
    spot_fresh = age_s is None or age_s <= stale_s
    if spot is not None and target is not None and target > 0 and spot_fresh:
        tau_frac = max(0.08, (900.0 - elapsed_s) / 900.0)
        dist_pct = (spot - target) / target
        spot_q_up = 1.0 / (1.0 + math.exp(-dist_pct * (160.0 / math.sqrt(tau_frac))))
        q_up = 0.65 * mkt_q_up + 0.35 * spot_q_up
        disagree = abs(spot_q_up - mkt_q_up)
    else:
        q_up = mkt_q_up
        disagree = 0.15 if not spot_fresh else 0.05
    q_up = max(0.01, min(0.99, q_up))
    q_down = 1.0 - q_up

    u_lo, u_mid, u_hi = _abs_ev_band(q_up, up_px, fee_rate, slippage_min, slippage_max)
    d_lo, d_mid, d_hi = _abs_ev_band(q_down, down_px, fee_rate, slippage_min, slippage_max)

    fresh_score = 1.0 if age_s is None else max(0.0, min(1.0, 1.0 - age_s / max(1.0, stale_s)))
    ov_pen = max(0.0, overround - 1.0) * 4.0
    agree_score = max(0.0, 1.0 - disagree * 2.5)
    edge_score = max(0.0, min(1.0, (max(u_mid, d_mid) + 0.05) / 0.15))
    hist_pen = 0.0 if hist_ok else 0.15
    confidence = round(
        max(
            0.05,
            min(0.75, 0.35 * fresh_score + 0.30 * agree_score + 0.25 * edge_score - ov_pen - hist_pen),
        ),
        2,
    )

    if u_mid >= d_mid:
        side = "UP"
        best_rng = (u_lo, u_mid, u_hi)
        best_q, best_px = q_up, up_px
    else:
        side = "DOWN"
        best_rng = (d_lo, d_mid, d_hi)
        best_q, best_px = q_down, down_px

    is_same_side = pos_side == side and pos_entry is not None and pos_entry > 0 and pos_contracts > 0
    is_avg_down = bool(is_same_side and best_px < pos_entry)
    avg_entry, _ = _blended_entry(pos_side, pos_entry, pos_contracts, side, best_px, max(1, draft_qty))
    avg_rng = (
        _abs_ev_band(best_q, avg_entry, fee_rate, slippage_min, slippage_max)
        if is_same_side
        else best_rng
    )
    eval_mid = max(best_rng[1], avg_rng[1]) if is_avg_down else best_rng[1]
    effective_min_ev = min_ev + (add_ev_buffer if is_same_side else 0.0)
    gap_to_buy = round(max(0.0, effective_min_ev - eval_mid), 3)

    slip_mid = 0.5 * (slippage_min + slippage_max)
    tail_mult = 1.25 if best_px < 0.20 or best_px > 0.85 else 1.0
    cost = min(0.99, best_px + slip_mid * tail_mult)
    edge = best_q * (1.0 - fee_rate) - cost
    full_k = edge / max(0.01, cost) if edge > 0 else 0.0
    hist_scale = 1.0 if hist_ok else 0.5
    budget = bankroll * min(max_stake_frac, max(0.0, full_k * kelly_frac * confidence * hist_scale))
    qty = int(budget // best_px) if (bankroll > 0 and best_px > 0.0) else 0
    if qty == 0 and bankroll >= best_px and eval_mid >= effective_min_ev:
        qty = 1
    stake = round(qty * best_px, 2)

    if (
        eval_mid >= effective_min_ev
        and best_px <= max_price
        and disagree <= 0.22
        and (hist_ok or not require_hist_gate)
    ):
        action = f"BUY_{side}"
        reason = "AVG_DOWN" if is_avg_down else ("OK" if hist_ok else "HIST_WARN")
    else:
        action = "PASS"
        stake, qty = 0.0, 0
        reasons = []
        if eval_mid < effective_min_ev:
            reasons.append("EV")
        if best_px > max_price:
            reasons.append(f"PX>{max_price:.2f}")
        if disagree > 0.22:
            reasons.append("DISAGREE")
        if require_hist_gate and not hist_ok:
            reasons.append(hist_reason)
        reason = ",".join(reasons) if reasons else "FILTERED"

    return {
        "action": action,
        "side": side,
        "reason": reason,
        "stake": stake,
        "rec_qty": qty,
        "confidence": confidence,
        "ev_range": (round(best_rng[0], 3), round(best_rng[1], 3), round(best_rng[2], 3)),
        "avg_ev_range": (round(avg_rng[0], 3), round(avg_rng[1], 3), round(avg_rng[2], 3)),
        "avg_entry": round(avg_entry, 4) if is_same_side else None,
        "is_avg_down": is_avg_down,
        "u_mid": u_mid,
        "d_mid": d_mid,
        "q_up": q_up,
        "q_down": q_down,
        "elapsed_s": elapsed_s,
        "gap_to_buy": gap_to_buy,
        "hist_ok": hist_ok,
        "px": best_px,
    }


def evaluate_orders_ev(
    orders: list[dict[str, Any]],
    q_up: float,
    q_down: float,
    fee_rate: float,
    slippage_min: float,
    slippage_max: float,
) -> dict[str, Any]:
    """Evaluate expected value for each priced order/lot and the blended portfolio."""
    legs: list[dict[str, Any]] = []
    tot_cost = 0.0
    tot_ev_dollars = 0.0
    for o in orders:
        side = str(o.get("side", "UP")).upper()
        qty = float(o.get("qty", 0.0))
        px = float(o.get("px", 0.0))
        kind = str(o.get("kind", "FILL")).upper()
        if qty <= 0 or px <= 0:
            continue
        q = q_up if side == "UP" else q_down
        _, ev_mid, _ = _abs_ev_band(q, px, fee_rate, slippage_min, slippage_max)
        cost = qty * px
        ev_dollars = cost * ev_mid
        tot_cost += cost
        tot_ev_dollars += ev_dollars
        legs.append(
            {
                "kind": kind,
                "side": side,
                "qty": qty,
                "px": px,
                "ev_mid": ev_mid,
                "ev_dollars": ev_dollars,
            }
        )
    blended_ev = (tot_ev_dollars / tot_cost) if tot_cost > 0 else 0.0
    return {
        "legs": legs,
        "total_cost": round(tot_cost, 2),
        "total_ev_dollars": round(tot_ev_dollars, 2),
        "blended_ev": round(blended_ev, 4),
    }


def evaluate_exit(
    state: dict[str, Any],
    pos_side: str,
    pos_entry: float | None,
    fee_rate: float,
    slippage_min: float,
    slippage_max: float,
    tp_cents: float,
    sl_cents: float,
    exit_min_px: float,
    u_mid: float,
    d_mid: float,
    pos_contracts: float = 0.0,
    pos_stake: float = 0.0,
) -> dict[str, Any] | None:
    if pos_side not in ("UP", "DOWN") or pos_entry is None or pos_entry <= 0:
        return None
    up_px = state["up_px"] if state["up_px"] is not None else state.get("disp_up_px")
    down_px = state["down_px"] if state["down_px"] is not None else state.get("disp_down_px")
    elapsed_s = state["elapsed_s"] if state["elapsed_s"] is not None else 450.0
    rem_s = max(0.0, 900.0 - elapsed_s)
    held_px = up_px if pos_side == "UP" else down_px
    opp_px = down_px if pos_side == "UP" else up_px
    inferred_exit = False
    if held_px is None and opp_px is not None:
        held_px = max(0.01, min(0.99, 1.0 - opp_px))
        inferred_exit = True
    held_ev = u_mid if pos_side == "UP" else d_mid
    opp_ev = d_mid if pos_side == "UP" else u_mid
    if held_px is None:
        return {
            "action": "HOLD",
            "reason": "NO_QUOTES",
            "exit_px": None,
            "net_pnl_est": None,
            "inferred": False,
        }
    tail_mult = 1.25 if held_px < 0.20 or held_px > 0.85 else 1.0
    slip_mid = 0.5 * (slippage_min + slippage_max) * tail_mult
    exit_px = max(0.01, held_px - slip_mid)
    contracts = (
        pos_contracts
        if pos_contracts > 0
        else ((pos_stake / pos_entry) if (pos_stake and pos_stake > 0) else 1.0)
    )
    net_exit_per_sh = exit_px * (1.0 - fee_rate)
    net_pnl_per_sh = net_exit_per_sh - pos_entry
    net_pnl_est = net_pnl_per_sh * contracts
    suffix = "_INFERRED" if inferred_exit else ""
    if (held_px - pos_entry) >= tp_cents or (rem_s <= 90.0 and held_px >= 0.85 and net_pnl_per_sh > 0):
        return {
            "action": f"SELL_{pos_side}",
            "reason": f"TAKE_PROFIT{suffix}",
            "exit_px": exit_px,
            "net_pnl_est": net_pnl_est,
            "inferred": inferred_exit,
        }
    if opp_px is not None and (opp_ev - held_ev) >= 0.05 and net_pnl_per_sh > 0.0:
        return {
            "action": f"SELL_{pos_side}",
            "reason": f"EV_FLIP{suffix}",
            "exit_px": exit_px,
            "net_pnl_est": net_pnl_est,
            "inferred": inferred_exit,
        }
    if (pos_entry - held_px) >= sl_cents and rem_s > 30.0:
        base_reason = "STOP_LOSS_LOW_LIQ" if held_px < exit_min_px else "STOP_LOSS"
        return {
            "action": f"SELL_{pos_side}",
            "reason": f"{base_reason}{suffix}",
            "exit_px": exit_px,
            "net_pnl_est": net_pnl_est,
            "inferred": inferred_exit,
        }
    return {
        "action": "HOLD",
        "reason": f"KEEP{suffix}",
        "exit_px": exit_px,
        "net_pnl_est": net_pnl_est,
        "inferred": inferred_exit,
    }


def format_orders_summary(orders_ev: dict[str, Any]) -> str:
    legs = orders_ev.get("legs") or []
    if not legs:
        return ""
    parts = [
        f"{l['side']}:{l['qty']:g}@{l['px']*100:.0f}¢(EV{l['ev_mid']:+.2f})"
        for l in legs[:4]
    ]
    extra = f"+{len(legs)-4}" if len(legs) > 4 else ""
    return (
        f"ord[{','.join(parts)}{extra} "
        f"ΣEV:{orders_ev['total_ev_dollars']:+.2f}/{orders_ev['blended_ev']:+.2f}]"
    )


def format_telemetry_line(
    state: dict[str, Any],
    ev: dict[str, Any],
    exit_sig: dict[str, Any] | None,
    hist: dict[str, float],
    pos_side: str,
    pos_entry: float | None,
    pos_contracts: float,
    draft_side: str,
    draft_qty: int,
    bankroll: float,
    min_ev: float,
    muted: bool,
    use_color: bool,
    compact: bool = False,
    orders_ev: dict[str, Any] | None = None,
) -> str:
    def c(code: str, text: str) -> str:
        return f"{code}{text}{ANSI['reset']}" if use_color else text

    cd = state.get("countdown") or "--:--"
    reason = ev.get("reason", "")
    exit_action = exit_sig["action"] if exit_sig else "NONE"
    exit_reason = exit_sig["reason"] if exit_sig else ""

    if exit_action.startswith("SELL_"):
        act = c(ANSI["red"] + ANSI["bold"], f"SELL {pos_side} ({exit_reason})")
    elif ev["action"].startswith("BUY_"):
        act = c(ANSI["green"] + ANSI["bold"], f"BUY {ev['side']} ${ev['stake']:.2f}")
    elif reason == "NO_QUOTES":
        act = c(ANSI["dim"], "WAIT (no quotes)")
    elif reason.startswith("QUOTE_STALE"):
        act = c(ANSI["yellow"], f"WAIT ({reason})")
    else:
        act = c(ANSI["cyan"], f"WATCH {ev['side']}")

    u = f"{state['disp_up_px']*100:.0f}¢" if state.get("disp_up_px") is not None else "--"
    d = f"{state['disp_down_px']*100:.0f}¢" if state.get("disp_down_px") is not None else "--"
    spot = state.get("spot")
    tgt = state.get("target")
    spot_txt = f"{(spot-tgt):+.0f}" if (spot is not None and tgt) else "--"

    if reason == "NO_QUOTES" or ev.get("px") is None:
        ev_txt = "EV:--"
    else:
        lo, mid, hi = ev["ev_range"]
        ev_raw = f"EV:{mid:+.2f} [{lo:+.2f}..{hi:+.2f}]"
        if ev.get("is_avg_down") and ev.get("avg_entry") is not None:
            _, avg_mid, _ = ev["avg_ev_range"]
            ev_raw = f"{ev_raw} avg→{ev['avg_entry']*100:.0f}¢({avg_mid:+.2f})"
        ev_col = ANSI["green"] if ev["action"].startswith("BUY_") else ANSI["dim"]
        ev_txt = c(ev_col, ev_raw)

    if pos_side in ("UP", "DOWN") and pos_contracts > 0 and pos_entry:
        pnl = exit_sig.get("net_pnl_est") if exit_sig else None
        pnl_txt = f"{pnl:+.2f}" if pnl is not None else "--"
        pos_txt = f"{pos_side} {pos_contracts:g}@{pos_entry*100:.0f}¢ ({pnl_txt})"
    else:
        pos_txt = f"flat ${bankroll:.2f}"

    ord_txt = ""
    if orders_ev and not compact:
        summary = format_orders_summary(orders_ev)
        if summary:
            ord_txt = f" | {c(ANSI['yellow'], summary)}"

    mute = " MUTE" if muted else ""
    return f"{cd} | {act} | U:{u} D:{d} Δ{spot_txt} | {ev_txt} | {pos_txt}{ord_txt}{mute}"


def main() -> None:
    p = argparse.ArgumentParser(description="Continuous-time EV + exit daemon with stop-loss")
    p.add_argument("--db", type=Path, default=Path("data/robinhood_ui.sqlite"))
    p.add_argument("--target", type=float, default=None)
    p.add_argument("--poll-s", type=float, default=1.0)
    p.add_argument("--stale-s", type=float, default=12.0)
    p.add_argument("--fee-rate", type=float, default=0.01)
    p.add_argument("--slippage-min", type=float, default=0.015)
    p.add_argument("--slippage-max", type=float, default=0.03)
    p.add_argument("--min-ev", type=float, default=0.045)
    p.add_argument("--max-price", type=float, default=0.80)
    p.add_argument("--bankroll", type=float, default=19.00)
    p.add_argument("--kelly-frac", type=float, default=0.10)
    p.add_argument("--max-stake-frac", type=float, default=0.05)
    p.add_argument("--hist-limit", type=int, default=2000)
    p.add_argument("--min-hist-n", type=int, default=12)
    p.add_argument("--min-hist-avg", type=float, default=-0.05)
    p.add_argument("--require-hist-gate", action="store_true")
    p.add_argument("--pos-side", choices=["NONE", "UP", "DOWN"], default="NONE")
    p.add_argument("--pos-entry", type=float, default=None)
    p.add_argument("--pos-stake", type=float, default=0.0)
    p.add_argument("--pos-contracts", type=float, default=0.0)
    p.add_argument("--default-qty", type=int, default=1)
    p.add_argument("--tp-cents", type=float, default=0.14)
    p.add_argument("--sl-cents", type=float, default=0.08)
    p.add_argument("--exit-min-px", type=float, default=0.12)
    p.add_argument("--add-ev-buffer", type=float, default=0.0)
    p.add_argument("--no-color", action="store_true")
    p.add_argument("--compact", action="store_true")
    p.add_argument("--no-keys", action="store_true")
    p.add_argument("--no-sound", action="store_true")
    p.add_argument("--sound-file", type=Path, default=None)
    p.add_argument("--alert-cooldown-s", type=float, default=20.0)
    p.add_argument("--alert-on-sell", action="store_true")
    p.add_argument("--tts", action="store_true")
    p.add_argument("--show-pass-changes", action="store_true")
    p.add_argument("--heartbeat-s", type=float, default=1.0)
    args = p.parse_args()

    bankroll = float(args.bankroll)
    draft_side = "UP" if args.pos_side == "NONE" else args.pos_side
    draft_qty = max(1, int(args.default_qty))
    pos_side = args.pos_side
    pos_entry = args.pos_entry
    pos_stake = float(args.pos_stake)
    pos_contracts = float(args.pos_contracts)

    orders: list[dict[str, Any]] = []
    if pos_side in ("UP", "DOWN") and pos_contracts > 0 and pos_entry:
        orders.append({"kind": "FILL", "side": pos_side, "qty": pos_contracts, "px": pos_entry})

    last_trade: dict[str, Any] | None = None
    muted = bool(args.no_sound)
    conn = sqlite3.connect(f"file:{args.db.resolve()}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row

    print("[ev] loading historical benchmarks...", flush=True)
    hist = load_historical_benchmarks(
        conn,
        args.fee_rate,
        0.5 * (args.slippage_min + args.slippage_max),
        limit_rows=args.hist_limit,
    )

    use_color = not args.no_color and sys.stdout.isatty()
    last_sig: tuple[Any, ...] | None = None
    last_tick_id: int | None = None
    last_print_ts = 0.0
    last_state: dict[str, Any] | None = None
    cached_spot: tuple[float, float] | None = None
    last_alert_key: tuple[str, str] | None = None
    last_alert_ts = 0.0
    last_sell_alert: str | None = None

    if not args.no_keys and sys.stdin.isatty():
        print(
            "[keys] u=UP d=DOWN +/-=qty b=BUY o=LIMIT_ORDER s=SELL p=override_px f=FLAT m=mute h=help q=quit | "
            f"bankroll=${bankroll:.2f} draft={draft_side}x{draft_qty}",
            flush=True,
        )

    def current_side_px(st: dict[str, Any] | None, side: str, is_sell: bool = False) -> float | None:
        if not st:
            return None
        if is_sell and st.get("sell_px") is not None:
            return st["sell_px"]
        if not is_sell and st.get("buy_px") is not None and side == "UP":
            return st["buy_px"]
        return st["disp_up_px"] if side == "UP" else st["disp_down_px"]

    def log_hotkey(msg: str) -> None:
        nonlocal last_sig
        last_sig = None
        print(f"{ANSI['cyan']}[KEY] {msg}{ANSI['reset']}" if use_color else f"[KEY] {msg}", flush=True)

    try:
        with RawTerminalKeys(enabled=not args.no_keys) as keys:
            while True:
                for ch in keys.poll_keys():
                    c = ch.lower()
                    if c == "h":
                        log_hotkey("u=UP d=DOWN +=qty+1 -=qty-1 b=BUY o=LIMIT s=SELL p=set_last_px f=FLAT m=mute q=quit")
                    elif c == "m":
                        muted = not muted
                        log_hotkey(f"audio {'MUTED' if muted else 'UNMUTED'}")
                    elif c == "u":
                        draft_side = "UP"
                        log_hotkey(f"draft side -> {draft_side}x{draft_qty}")
                    elif c == "d":
                        draft_side = "DOWN"
                        log_hotkey(f"draft side -> {draft_side}x{draft_qty}")
                    elif c in ("+", "="):
                        draft_qty += 1
                        log_hotkey(f"draft qty -> {draft_qty}")
                    elif c in ("-", "_"):
                        draft_qty = max(1, draft_qty - 1)
                        log_hotkey(f"draft qty -> {draft_qty}")
                    elif c == "o":
                        raw = keys.prompt_line(f"LIMIT {draft_side} px (e.g. 53 or 0.53): ")
                        px = parse_price_input(raw)
                        if px is None:
                            log_hotkey("limit order cancelled")
                            continue
                        orders.append({"kind": "LIMIT", "side": draft_side, "qty": float(draft_qty), "px": px})
                        log_hotkey(f"queued LIMIT {draft_qty} {draft_side} @ {px:.2f} (total orders={len(orders)})")
                    elif c == "f":
                        pos_side = "NONE"
                        pos_entry = None
                        pos_contracts = 0.0
                        pos_stake = 0.0
                        orders.clear()
                        log_hotkey(f"flattened -> NONE | bankroll=${bankroll:.2f}")
                    elif c == "b":
                        px = current_side_px(last_state, draft_side, is_sell=False)
                        if px is None:
                            raw = keys.prompt_line("BUY fill px (e.g. 19 or 0.19): ")
                            px = parse_price_input(raw) or 0.0
                        if px <= 0:
                            log_hotkey("BUY cancelled (invalid price)")
                            continue
                        cost = round(px * draft_qty, 2)
                        orders.append({"kind": "FILL", "side": draft_side, "qty": float(draft_qty), "px": px})
                        pos_side, pos_entry, pos_contracts, pos_stake = _summarize_orders(orders)
                        bankroll = round(bankroll - cost, 2)
                        last_trade = {"type": "BUY", "side": draft_side, "qty": draft_qty, "px": px}
                        log_hotkey(
                            f"BOUGHT {draft_qty} {draft_side} @ {px:.2f} (avg={pos_entry or px:.2f}, "
                            f"tot={pos_contracts:g}, orders={len(orders)}) | bankroll=${bankroll:.2f}"
                        )
                    elif c == "s":
                        if pos_side not in ("UP", "DOWN") or not pos_entry or pos_contracts <= 0:
                            log_hotkey("SELL ignored (no open position)")
                            continue
                        px = current_side_px(last_state, pos_side, is_sell=True)
                        if px is None:
                            raw = keys.prompt_line("SELL fill px (e.g. 55 or 0.55): ")
                            px = parse_price_input(raw) or 0.0
                        if px <= 0:
                            log_hotkey("SELL cancelled (invalid price)")
                            continue
                        gross_proceeds = px * pos_contracts
                        fee = gross_proceeds * args.fee_rate
                        net_proceeds = gross_proceeds - fee
                        pnl = net_proceeds - pos_stake
                        bankroll = round(bankroll + net_proceeds, 2)
                        sold_qty = pos_contracts
                        sold_side = pos_side
                        last_trade = {"type": "SELL", "side": sold_side, "qty": sold_qty, "px": px, "pnl": pnl}
                        pos_side = "NONE"
                        pos_entry = None
                        pos_contracts = 0.0
                        pos_stake = 0.0
                        orders = [o for o in orders if o.get("kind") == "LIMIT" and o.get("side") != sold_side]
                        log_hotkey(
                            f"SOLD {sold_qty:g} {sold_side} @ {px:.2f} | pnl={pnl:+.2f} "
                            f"(fee=-{fee:.2f}) | bankroll=${bankroll:.2f}"
                        )
                    elif c == "p":
                        raw = keys.prompt_line("Override last fill px (e.g. 19, 55, 3, 2): ")
                        px = parse_price_input(raw)
                        if px is None:
                            log_hotkey("override cancelled")
                            continue
                        if last_trade and last_trade["type"] == "SELL":
                            qty = float(last_trade["qty"])
                            prev_pnl = float(last_trade["pnl"])
                            prev_gross = float(last_trade["px"]) * qty
                            prev_net = prev_gross * (1.0 - args.fee_rate)
                            new_gross = px * qty
                            new_net = new_gross * (1.0 - args.fee_rate)
                            bankroll = round(bankroll - prev_net + new_net, 2)
                            new_pnl = prev_pnl - prev_net + new_net
                            last_trade["px"] = px
                            last_trade["pnl"] = new_pnl
                            log_hotkey(f"updated SELL px -> {px:.2f} | pnl={new_pnl:+.2f} | bankroll=${bankroll:.2f}")
                        elif orders:
                            orders[-1]["px"] = px
                            pos_side, pos_entry, pos_contracts, pos_stake = _summarize_orders(orders)
                            log_hotkey(f"updated last order px -> {px:.2f} (avg={pos_entry or px:.2f})")
                        else:
                            log_hotkey("nothing to override")
                    elif c == "q":
                        raise KeyboardInterrupt

                state = fetch_latest_state(conn, args.target, cached_spot=cached_spot)
                if state is not None:
                    last_state = state
                    if state["spot"] is not None and (state["spot_age_s"] is None or state["spot_age_s"] < 1.5):
                        cached_spot = (state["spot"], time.time())

                    ev = evaluate_ev(
                        state,
                        hist=hist,
                        fee_rate=args.fee_rate,
                        slippage_min=args.slippage_min,
                        slippage_max=args.slippage_max,
                        min_ev=args.min_ev,
                        max_price=args.max_price,
                        bankroll=bankroll,
                        kelly_frac=args.kelly_frac,
                        max_stake_frac=args.max_stake_frac,
                        stale_s=args.stale_s,
                        min_hist_n=args.min_hist_n,
                        min_hist_avg=args.min_hist_avg,
                        require_hist_gate=args.require_hist_gate,
                        pos_side=pos_side,
                        pos_entry=pos_entry,
                        pos_contracts=pos_contracts,
                        draft_qty=draft_qty,
                        add_ev_buffer=args.add_ev_buffer,
                    )

                    orders_ev = evaluate_orders_ev(
                        orders=orders,
                        q_up=ev["q_up"],
                        q_down=ev["q_down"],
                        fee_rate=args.fee_rate,
                        slippage_min=args.slippage_min,
                        slippage_max=args.slippage_max,
                    )

                    exit_sig = evaluate_exit(
                        state,
                        pos_side=pos_side,
                        pos_entry=pos_entry,
                        fee_rate=args.fee_rate,
                        slippage_min=args.slippage_min,
                        slippage_max=args.slippage_max,
                        tp_cents=args.tp_cents,
                        sl_cents=args.sl_cents,
                        exit_min_px=args.exit_min_px,
                        u_mid=ev["u_mid"],
                        d_mid=ev["d_mid"],
                        pos_contracts=pos_contracts,
                        pos_stake=pos_stake,
                    )

                    action = ev["action"]
                    _, mid, _ = ev["ev_range"]
                    exit_action = exit_sig["action"] if exit_sig else "NONE"
                    exit_reason = exit_sig["reason"] if exit_sig else ""
                    now = time.time()

                    ev_crossed = action in ("BUY_UP", "BUY_DOWN")
                    sell_alert = exit_action.startswith("SELL_") and args.alert_on_sell

                    if not muted:
                        alert_key = (action, ev["side"]) if ev_crossed else None
                        if ev_crossed and (
                            alert_key != last_alert_key or (now - last_alert_ts) >= args.alert_cooldown_s
                        ):
                            last_alert_key = alert_key
                            last_alert_ts = now
                            trigger_audio_alert(
                                "buy",
                                message=f"Buy {ev['side']} EV {mid:.2f}",
                                sound_file=args.sound_file,
                                tts=args.tts,
                            )
                        elif not ev_crossed:
                            last_alert_key = None

                        if sell_alert and exit_action != last_sell_alert:
                            last_sell_alert = exit_action
                            trigger_audio_alert(
                                "sell",
                                message=f"Sell {pos_side} {exit_reason}",
                                sound_file=args.sound_file,
                                tts=args.tts,
                            )
                        elif not exit_action.startswith("SELL_"):
                            last_sell_alert = None

                    sig = (
                        state["window_label"],
                        pos_side,
                        pos_entry,
                        pos_contracts,
                        len(orders),
                        orders_ev["total_ev_dollars"],
                        round(bankroll, 2),
                        action,
                        exit_action,
                        exit_reason,
                        ev["side"],
                        ev["reason"],
                        round(mid, 2),
                        round(ev["avg_ev_range"][1], 2),
                        ev["stake"],
                        ev["rec_qty"],
                        ev["gap_to_buy"],
                    )

                    tick_changed = state["tick_id"] != last_tick_id
                    is_no_quotes = ev["reason"] in ("NO_QUOTES",) or ev["reason"].startswith("QUOTE_STALE")
                    effective_hb = max(args.heartbeat_s, 15.0) if is_no_quotes else args.heartbeat_s
                    should_print = (
                        (exit_action.startswith("SELL_") and sig != last_sig)
                        or (action in ("BUY_UP", "BUY_DOWN") and sig != last_sig)
                        or (is_no_quotes and sig != last_sig)
                        or (args.show_pass_changes and not is_no_quotes and (sig != last_sig or tick_changed))
                        or (effective_hb > 0 and (now - last_print_ts) >= effective_hb)
                    )

                    if should_print:
                        last_tick_id = state["tick_id"]
                        last_sig = sig
                        last_print_ts = now
                        line = format_telemetry_line(
                            state=state,
                            ev=ev,
                            exit_sig=exit_sig,
                            hist=hist,
                            pos_side=pos_side,
                            pos_entry=pos_entry,
                            pos_contracts=pos_contracts,
                            draft_side=draft_side,
                            draft_qty=draft_qty,
                            bankroll=bankroll,
                            min_ev=args.min_ev,
                            muted=muted,
                            use_color=use_color,
                            compact=args.compact,
                            orders_ev=orders_ev,
                        )
                        print(line, flush=True)

                time.sleep(max(0.1, float(args.poll_s)))
    except KeyboardInterrupt:
        print(f"\n[ev] stopped. final bankroll=${bankroll:.2f} pos={pos_side} {pos_contracts:g}@{pos_entry}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
