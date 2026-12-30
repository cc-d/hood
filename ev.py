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
    "teal": "\033[36m",
    "yellow": "\033[93m",
    "red": "\033[91m",
    "magenta": "\033[95m",
    "cyan": "\033[96m",
    "white": "\033[97m",
    "bg_green": "\033[42m",
    "bg_red": "\033[41m",
    "bg_yellow": "\033[43m",
    "bg_blue": "\033[44m",
    "bg_cyan": "\033[46m",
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


def norm_prob(val: Any) -> float | None:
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
    if not math.isfinite(x) or x <= 0:
        return None
    if x > 1.0:
        x /= 100.0
    if x <= 0.01 or x >= 0.99:
        return None
    return x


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
    row = conn.execute(
        """
        SELECT id, captured_at, window_label, countdown, up_cents, down_cents, target_price, current_price
        FROM html_ticks
        ORDER BY id DESC
        LIMIT 1
        """
    ).fetchone()
    if not row:
        return None

    cap_ts = parse_ts(row["captured_at"]) or time.time()
    up_px = norm_prob(row["up_cents"])
    down_px = norm_prob(row["down_cents"])
    target = float(row["target_price"]) if row["target_price"] is not None else target_fallback
    elapsed_s = parse_countdown_elapsed_s(row["countdown"])
    quote_source = "LIVE"

    if up_px is None or down_px is None:
        recent_rows = conn.execute(
            """
            SELECT id, captured_at, window_label, countdown, up_cents, down_cents, target_price, current_price
            FROM html_ticks
            ORDER BY id DESC
            LIMIT 6
            """
        ).fetchall()
        for rr in recent_rows:
            r_up = norm_prob(rr["up_cents"])
            r_dn = norm_prob(rr["down_cents"])
            r_ts = parse_ts(rr["captured_at"]) or cap_ts
            if r_up is not None and r_dn is not None and (cap_ts - r_ts) <= 10.0:
                up_px, down_px = r_up, r_dn
                quote_source = "RECENT"
                if target is None and rr["target_price"] is not None:
                    target = float(rr["target_price"])
                break

    # Display-only complement hint; never used for EV or exit decisions.
    disp_up_px = up_px
    disp_down_px = down_px
    quote_inferred = False
    if disp_up_px is None and disp_down_px is not None:
        disp_up_px = round(max(0.01, min(0.99, 1.0 - disp_down_px)), 4)
        quote_inferred = True
    elif disp_down_px is None and disp_up_px is not None:
        disp_down_px = round(max(0.01, min(0.99, 1.0 - disp_up_px)), 4)
        quote_inferred = True

    spot: float | None = None
    spot_age_s: float | None = None
    now_ts = time.time()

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
        "up_px": up_px,
        "down_px": down_px,
        "disp_up_px": disp_up_px,
        "disp_down_px": disp_down_px,
        "quote_source": quote_source,
        "quote_inferred": quote_inferred,
        "target": target,
        "spot": spot,
        "spot_age_s": spot_age_s,
    }


def _abs_ev_band(q: float, px: float, fee_rate: float, slip_min: float, slip_max: float) -> tuple[float, float, float]:
    """Absolute net EV per $1 of cost across [-0.04, +0.04] prob band and slippage."""
    slip_mid = 0.5 * (slip_min + slip_max)
    tail_mult = 1.25 if px < 0.20 or px > 0.85 else 1.0
    c_lo = min(0.99, px + slip_max * tail_mult)
    c_mid = min(0.99, px + slip_mid * tail_mult)
    c_hi = min(0.99, px + slip_min * tail_mult)

    q_lo = max(0.01, q - 0.04)
    q_hi = min(0.99, q + 0.04)

    # Expected payout per $1 spent on binary contract (net of fee on settlement)
    ev_lo = (q_lo * (1.0 - fee_rate)) / c_lo - 1.0
    ev_mid = (q * (1.0 - fee_rate)) / c_mid - 1.0
    ev_hi = (q_hi * (1.0 - fee_rate)) / c_hi - 1.0
    return (ev_lo, ev_mid, ev_hi)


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
) -> dict[str, Any]:
    up_px = state["up_px"]
    down_px = state["down_px"]
    spot = state["spot"]
    target = state["target"]
    elapsed_s = state["elapsed_s"] if state["elapsed_s"] is not None else 450.0
    age_s = state["spot_age_s"]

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
            "blockers": [reason],
            "stake": 0.0,
            "rec_qty": 0,
            "confidence": conf,
            "ev_range": (0.0, 0.0, 0.0),
            "ev_dollars": (0.0, 0.0, 0.0),
            "up_ev": (0.0, 0.0, 0.0),
            "dn_ev": (0.0, 0.0, 0.0),
            "u_mid": 0.0,
            "d_mid": 0.0,
            "elapsed_s": elapsed_s,
            "gap_to_buy": None,
            "overround": None,
            "disagree": None,
            "hist_ok": hist_ok,
            "px": None,
            "mkt_buy_est": None,
            "fair_px": None,
        }

    if up_px is None or down_px is None:
        return base_result("PASS", "NONE", "NO_QUOTES", 0.0)
    if age_s is not None and age_s > stale_s:
        return base_result("PASS", "NONE", f"STALE_{age_s:.0f}S", 0.1)

    overround = up_px + down_px
    mkt_q_up = up_px / overround

    if spot is not None and target is not None and target > 0:
        tau_frac = max(0.08, (900.0 - elapsed_s) / 900.0)
        dist_pct = (spot - target) / target
        spot_q_up = 1.0 / (1.0 + math.exp(-dist_pct * (160.0 / math.sqrt(tau_frac))))
        q_up = 0.65 * mkt_q_up + 0.35 * spot_q_up
        disagree = abs(spot_q_up - mkt_q_up)
    else:
        q_up = mkt_q_up
        disagree = 0.15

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

    slip_mid = 0.5 * (slippage_min + slippage_max)
    tail_mult = 1.25 if best_px < 0.20 or best_px > 0.85 else 1.0
    mkt_buy_est = min(0.99, best_px + slip_mid * tail_mult)
    fair_px = max(0.01, min(0.99, (best_q * (1.0 - fee_rate)) / (1.0 + min_ev)))

    best_mid = best_rng[1]
    gap_to_buy = round(max(0.0, min_ev - best_mid), 3)

    ov_ok = overround <= 1.08
    price_ok = best_px <= max_price
    agree_ok = disagree <= 0.22
    effective_min_ev = min_ev + 0.03 if (pos_side in ("UP", "DOWN") and side == pos_side) else min_ev

    def stake_for(q: float, px: float) -> tuple[float, int]:
        if bankroll <= 0 or px <= 0:
            return 0.0, 0
        tm = 1.25 if px < 0.20 or px > 0.85 else 1.0
        cost = min(0.99, px + slip_mid * tm)
        edge = q * (1.0 - fee_rate) - cost
        if edge <= 0:
            return 0.0, 0
        full_k = edge / max(0.01, cost)
        hist_scale = 1.0 if hist_ok else 0.5
        budget = bankroll * min(max_stake_frac, max(0.0, full_k * kelly_frac * confidence * hist_scale))
        qty = int(budget // px)
        if qty == 0 and bankroll >= px and (best_mid >= effective_min_ev):
            qty = 1
        return round(qty * px, 2), qty

    blockers: list[str] = []
    if not ov_ok:
        blockers.append(f"OV>{1.08:.2f}")
    if best_mid < effective_min_ev:
        blockers.append("EV<MIN")
    if best_rng[0] <= 0.0:
        blockers.append("LO<=0")
    if not price_ok:
        blockers.append(f"PX>{max_price:.2f}")
    if not agree_ok:
        blockers.append("DISAGREE")
    if require_hist_gate and not hist_ok:
        blockers.append(hist_reason or "HIST")

    if not blockers:
        action = f"BUY_{side}"
        stake, rec_qty = stake_for(best_q, best_px)
        reason = "OK" if hist_ok else "HIST_WARN"
    else:
        action = "PASS"
        stake, rec_qty = 0.0, 0
        reason = ",".join(blockers)

    ev_dollars = (
        round(best_rng[0] * stake, 2),
        round(best_rng[1] * stake, 2),
        round(best_rng[2] * stake, 2),
    )

    return {
        "action": action,
        "side": side,
        "reason": reason,
        "blockers": blockers,
        "stake": stake,
        "rec_qty": rec_qty,
        "confidence": confidence,
        "ev_range": (round(best_rng[0], 3), round(best_rng[1], 3), round(best_rng[2], 3)),
        "ev_dollars": ev_dollars,
        "up_ev": (round(u_lo, 3), round(u_mid, 3), round(u_hi, 3)),
        "dn_ev": (round(d_lo, 3), round(d_mid, 3), round(d_hi, 3)),
        "u_mid": u_mid,
        "d_mid": d_mid,
        "elapsed_s": elapsed_s,
        "gap_to_buy": gap_to_buy,
        "overround": round(overround, 3),
        "disagree": round(disagree, 3),
        "hist_ok": hist_ok,
        "px": best_px,
        "mkt_buy_est": round(mkt_buy_est, 4),
        "fair_px": round(fair_px, 4),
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

    up_px, down_px = state["up_px"], state["down_px"]
    elapsed_s = state["elapsed_s"] if state["elapsed_s"] is not None else 450.0
    rem_s = max(0.0, 900.0 - elapsed_s)

    held_px = up_px if pos_side == "UP" else down_px
    held_ev = u_mid if pos_side == "UP" else d_mid
    opp_ev = d_mid if pos_side == "UP" else u_mid

    if held_px is None:
        return {
            "action": "HOLD",
            "reason": "NO_QUOTES",
            "exit_px": None,
            "net_pnl_est": None,
            "sell_ev": None,
            "ev_delta": None,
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

    sell_ev = net_pnl_per_sh / max(0.01, pos_entry)
    ev_delta = sell_ev - held_ev

    if (held_px - pos_entry) >= tp_cents or (rem_s <= 90.0 and held_px >= 0.85 and net_pnl_per_sh > 0):
        return {
            "action": f"SELL_{pos_side}",
            "reason": "TAKE_PROFIT",
            "exit_px": exit_px,
            "net_pnl_est": net_pnl_est,
            "sell_ev": sell_ev,
            "ev_delta": ev_delta,
        }

    if (opp_ev - held_ev) >= 0.10 and ev_delta > 0.0:
        return {
            "action": f"SELL_{pos_side}",
            "reason": "EV_FLIP",
            "exit_px": exit_px,
            "net_pnl_est": net_pnl_est,
            "sell_ev": sell_ev,
            "ev_delta": ev_delta,
        }

    if (pos_entry - held_px) >= sl_cents and rem_s > 30.0:
        reason = "STOP_LOSS_LOW_LIQ" if held_px < exit_min_px else "STOP_LOSS"
        return {
            "action": f"SELL_{pos_side}",
            "reason": reason,
            "exit_px": exit_px,
            "net_pnl_est": net_pnl_est,
            "sell_ev": sell_ev,
            "ev_delta": ev_delta,
        }

    return {
        "action": "HOLD",
        "reason": "KEEP",
        "exit_px": exit_px,
        "net_pnl_est": net_pnl_est,
        "sell_ev": sell_ev,
        "ev_delta": ev_delta,
    }


def format_hist(hist: dict[str, float]) -> str:
    if not hist:
        return "hist=n/a"
    return f"hist:n={int(hist['n'])},wr={hist['wr']:.0f}%,avg={hist['avg_pnl']:+.2f}"


def format_ev_meter(ev: dict[str, Any], min_ev: float, use_color: bool) -> str:
    """Absolute EV range meter: [lo..mid..hi] per $1 stake + % of min_ev hurdle."""
    if ev.get("reason") == "NO_QUOTES" or ev.get("px") is None:
        txt = "EV_ABS:-- (no quotes)"
        return f"{ANSI['dim']}{txt}{ANSI['reset']}" if use_color else txt

    lo, mid, hi = ev["ev_range"]
    u_lo, u_mid, u_hi = ev["up_ev"]
    d_lo, d_mid, d_hi = ev["dn_ev"]

    pct_hurdle = (mid / min_ev * 100.0) if min_ev > 0 else 0.0
    filled = max(0, min(6, int(round((pct_hurdle / 100.0) * 6))))
    bar = "█" * filled + "░" * (6 - filled)

    lo_d, mid_d, hi_d = ev["ev_dollars"]
    dollar_tag = f" ${lo_d:+.2f}/${mid_d:+.2f}/${hi_d:+.2f}" if ev.get("stake", 0.0) > 0 else ""
    fair_px = ev.get("fair_px")
    fair_tag = f" need<={fair_px*100:.0f}¢" if fair_px is not None else ""

    txt = (
        f"EV_ABS:[{lo:+.2f}..{mid:+.3f}..{hi:+.2f}] "
        f"({pct_hurdle:+.0f}% of {min_ev:+.3f} [{bar}]){dollar_tag}{fair_tag} "
        f"| U[{u_lo:+.2f},{u_mid:+.2f},{u_hi:+.2f}] D[{d_lo:+.2f},{d_mid:+.2f},{d_hi:+.2f}]"
    )
    if not use_color:
        return txt
    if ev["action"].startswith("BUY_"):
        col = ANSI["green"] + ANSI["bold"]
    elif mid >= min_ev:
        col = ANSI["yellow"]
    elif mid > 0.0:
        col = ANSI["teal"]
    else:
        col = ANSI["red"]
    return f"{col}{txt}{ANSI['reset']}"


def todo_banner(
    ev: dict[str, Any],
    exit_sig: dict[str, Any] | None,
    pos_side: str,
    pos_contracts: float,
    min_ev: float,
    muted: bool,
    use_color: bool,
) -> str:
    reason = ev.get("reason", "")
    exit_action = exit_sig["action"] if exit_sig else "NONE"
    exit_reason = exit_sig["reason"] if exit_sig else ""
    _, mid, _ = ev["ev_range"]
    side = ev["side"]

    if reason.startswith("STALE") or reason == "NO_QUOTES":
        text = f" NO-GO: WAIT ({reason}) "
        bg = ANSI["bg_red"] + ANSI["white"] + ANSI["bold"]
    elif exit_action.startswith("SELL_"):
        is_tp = exit_reason == "TAKE_PROFIT"
        text = f" ACT [s]: SELL {pos_side} ({exit_reason}) "
        bg = (ANSI["bg_green"] if is_tp else ANSI["bg_red"]) + ANSI["white"] + ANSI["bold"]
    elif ev["action"] in ("BUY_UP", "BUY_DOWN"):
        qty = ev.get("rec_qty") or 1
        stake = ev.get("stake") or 0.0
        text = f" ACT [b]: BUY {qty} {side} (${stake:.2f}, EV {mid:+.3f}) "
        bg = ANSI["bg_green"] + ANSI["white"] + ANSI["bold"]
    elif pos_side in ("UP", "DOWN") and pos_contracts > 0:
        pnl_est = exit_sig.get("net_pnl_est") if exit_sig else None
        text = f" HOLD {pos_side} ({(pnl_est or 0):+.2f}) "
        bg = (ANSI["bg_blue"] if (pnl_est or 0) >= 0 else ANSI["bg_yellow"]) + ANSI["white"] + ANSI["bold"]
    else:
        blk = ",".join(ev.get("blockers") or [reason])
        gap = ev.get("gap_to_buy")
        gap_txt = f"+{gap:.3f}" if gap is not None else "n/a"
        text = f" NO-GO: {side} (gap {gap_txt} | {blk}) "
        bg = ANSI["bg_cyan"] + ANSI["white"] + ANSI["bold"]

    mute_tag = f" {ANSI['yellow']}[MUTE]{ANSI['reset']}" if use_color and muted else (" [MUTE]" if muted else "")
    return (f"{bg}{text}{ANSI['reset']}" if use_color else f"[{text.strip()}]") + mute_tag

ANSI["blue"] = "\033[94m"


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
) -> str:
    cd = state.get("countdown") or "--:--"
    reason = ev.get("reason", "")
    exit_action = exit_sig["action"] if exit_sig else "NONE"
    exit_reason = exit_sig["reason"] if exit_sig else ""
    lo, mid, hi = ev["ev_range"]
    has_quotes = reason != "NO_QUOTES" and ev.get("px") is not None

    # Action classification: only non-gray when action is needed (or urgent risk exit)
    is_sell_tp = exit_action.startswith("SELL_") and exit_reason == "TAKE_PROFIT"
    is_sell_risk = exit_action.startswith("SELL_") and not is_sell_tp
    is_great_buy = (
        has_quotes
        and ev["action"].startswith("BUY_")
        and lo > 0.0
        and mid >= max(min_ev * 1.5, min_ev + 0.03)
    )
    is_buy = has_quotes and ev["action"].startswith("BUY_") and not is_great_buy
    is_hold = pos_side in ("UP", "DOWN") and pos_contracts > 0 and not exit_action.startswith("SELL_")

    if is_sell_risk:
        act_text = f"SELL {pos_side} ({exit_reason})"
        act_style = ANSI["red"] + ANSI["bold"]
    elif is_sell_tp:
        act_text = f"SELL {pos_side} (TP)"
        act_style = ANSI["green"] + ANSI["bold"]
    elif is_great_buy:
        act_text = f"BUY {ev['side']} ${ev['stake']:.2f} ★"
        act_style = ANSI["green"] + ANSI["bold"]
    elif is_buy:
        act_text = f"BUY {ev['side']} ${ev['stake']:.2f}"
        act_style = ANSI["green"]
    elif is_hold:
        pnl = exit_sig.get("net_pnl_est") if exit_sig else None
        pnl_txt = f"{pnl:+.2f}" if pnl is not None else "--"
        act_text = f"HOLD {pos_side} ({pnl_txt})"
        act_style = ANSI["blue"]
    elif reason == "NO_QUOTES":
        act_text = "WAIT (no quotes)"
        act_style = ANSI["dim"]
    else:
        act_text = f"WATCH {ev['side']}"
        act_style = ANSI["dim"]

    def paint(style: str, text: str) -> str:
        return f"{style}{text}{ANSI['reset']}" if use_color else text

    act = paint(act_style, act_text)

    u = f"{state['disp_up_px']*100:.0f}¢" if state.get("disp_up_px") is not None else "--"
    d = f"{state['disp_down_px']*100:.0f}¢" if state.get("disp_down_px") is not None else "--"
    spot = state.get("spot")
    tgt = state.get("target")
    spot_txt = f"{(spot-tgt):+.0f}" if (spot is not None and tgt) else "--"

    if not has_quotes:
        ev_txt = "EV:--"
    else:
        ev_txt = f"EV:{mid:+.2f} [{lo:+.2f}..{hi:+.2f}]"
        if is_great_buy or is_buy:
            ev_txt = paint(act_style, ev_txt)
        elif is_hold and mid >= 0.0:
            ev_txt = paint(ANSI["blue"], ev_txt)
        else:
            ev_txt = paint(ANSI["dim"], ev_txt)

    if pos_side in ("UP", "DOWN") and pos_contracts > 0:
        pnl = exit_sig.get("net_pnl_est") if exit_sig else None
        pnl_txt = f"{pnl:+.2f}" if pnl is not None else "--"
        pos_txt = f"{pos_side} {pos_contracts:g}@{pos_entry*100:.0f}¢ ({pnl_txt})"
        if is_hold:
            pos_txt = paint(ANSI["blue"], pos_txt)
    else:
        pos_txt = f"flat ${bankroll:.2f}"

    body = f"{cd} | {act_text} | U:{u} D:{d} Δ{spot_txt} | EV:{mid:+.2f} [{lo:+.2f}..{hi:+.2f}] | {pos_txt}" if not use_color else (
        f"{ANSI['dim']}{cd} | {ANSI['reset']}"
        f"{act}"
        f"{ANSI['dim']} | U:{u} D:{d} Δ{spot_txt} | {ANSI['reset']}"
        f"{ev_txt}"
        f"{ANSI['dim']} | {ANSI['reset']}"
        f"{pos_txt if is_hold else paint(ANSI['dim'], pos_txt)}"
    )
    mute = " MUTE" if muted else ""
    return f"{body}{mute}"

def main() -> None:
    p = argparse.ArgumentParser(description="Continuous-time EV + exit daemon with absolute EV range meter")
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
    p.add_argument("--hist-limit", type=int, default=2000, help="0 = load all rows (no cap)")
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
    p.add_argument("--no-color", action="store_true")
    p.add_argument("--compact", action="store_true", help="Shorter single-line readout for narrow panes")
    p.add_argument("--no-keys", action="store_true")
    p.add_argument("--no-sound", action="store_true", help="Disable audio alerts")
    p.add_argument("--sound-file", type=Path, default=None, help="Custom .aiff/.wav/.mp3 for afplay")
    p.add_argument("--alert-cooldown-s", type=float, default=20.0, help="Min seconds between EV alerts")
    p.add_argument("--alert-on-sell", action="store_true", help="Also chime on SELL_* exit signals")
    p.add_argument("--tts", action="store_true", help="Speak short alert via macOS `say`")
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
            "[keys] u=UP d=DOWN +/-=qty b=BUY s=SELL p=override_px f=FLAT m=mute h=help q=quit | "
            f"bankroll=${bankroll:.2f} draft={draft_side}x{draft_qty}",
            flush=True,
        )

    def current_side_px(st: dict[str, Any] | None, side: str) -> float | None:
        if not st:
            return None
        return st["up_px"] if side == "UP" else st["down_px"]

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
                        log_hotkey("u=UP d=DOWN +=qty+1 -=qty-1 b=BUY s=SELL p=set_last_px f=FLAT m=mute q=quit")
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
                    elif c == "f":
                        pos_side = "NONE"
                        pos_entry = None
                        pos_contracts = 0.0
                        pos_stake = 0.0
                        log_hotkey(f"flattened -> NONE | bankroll=${bankroll:.2f}")
                    elif c == "b":
                        px = current_side_px(last_state, draft_side)
                        if px is None:
                            raw = keys.prompt_line("BUY fill px (e.g. 19 or 0.19): ")
                            px = parse_price_input(raw) or 0.0
                        if px <= 0:
                            log_hotkey("BUY cancelled (invalid price)")
                            continue
                        cost = px * draft_qty
                        if pos_side == draft_side and pos_entry and pos_contracts > 0:
                            total_c = pos_contracts + draft_qty
                            pos_entry = round((pos_entry * pos_contracts + cost) / total_c, 4)
                            pos_contracts = total_c
                            pos_stake = round(pos_entry * pos_contracts, 2)
                        else:
                            pos_side = draft_side
                            pos_entry = px
                            pos_contracts = float(draft_qty)
                            pos_stake = round(cost, 2)
                        bankroll = round(bankroll - cost, 2)
                        last_trade = {"type": "BUY", "side": pos_side, "qty": draft_qty, "px": px}
                        log_hotkey(
                            f"BOUGHT {draft_qty} {pos_side} @ {px:.2f} (avg={pos_entry:.2f}, "
                            f"tot={pos_contracts:g}) | bankroll=${bankroll:.2f}"
                        )
                    elif c == "s":
                        if pos_side not in ("UP", "DOWN") or not pos_entry or pos_contracts <= 0:
                            log_hotkey("SELL ignored (no open position)")
                            continue
                        px = current_side_px(last_state, pos_side)
                        if px is None:
                            raw = keys.prompt_line("SELL fill px (e.g. 55 or 0.55): ")
                            px = parse_price_input(raw) or 0.0
                        if px <= 0:
                            log_hotkey("SELL cancelled (invalid price)")
                            continue
                        gross_proceeds = px * pos_contracts
                        fee = gross_proceeds * args.fee_rate
                        net_proceeds = gross_proceeds - fee
                        pnl = net_proceeds - (pos_entry * pos_contracts)
                        bankroll = round(bankroll + net_proceeds, 2)
                        sold_qty = pos_contracts
                        sold_side = pos_side
                        last_trade = {"type": "SELL", "side": sold_side, "qty": sold_qty, "px": px, "pnl": pnl}
                        pos_side = "NONE"
                        pos_entry = None
                        pos_contracts = 0.0
                        pos_stake = 0.0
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
                            log_hotkey(
                                f"updated SELL px -> {px:.2f} | pnl={new_pnl:+.2f} | bankroll=${bankroll:.2f}"
                            )
                        elif pos_side in ("UP", "DOWN") and pos_contracts > 0:
                            old_cost = (pos_entry or px) * pos_contracts
                            pos_entry = px
                            new_cost = px * pos_contracts
                            bankroll = round(bankroll + old_cost - new_cost, 2)
                            pos_stake = round(new_cost, 2)
                            log_hotkey(
                                f"updated entry -> {pos_side} {pos_contracts:g} @ {px:.2f} | bankroll=${bankroll:.2f}"
                            )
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
                        round(bankroll, 2),
                        action,
                        exit_action,
                        exit_reason,
                        ev["side"],
                        ev["reason"],
                        round(mid, 2),
                        ev["stake"],
                        ev["rec_qty"],
                        ev["gap_to_buy"],
                    )

                    tick_changed = state["tick_id"] != last_tick_id
                    is_no_quotes = ev["reason"] == "NO_QUOTES"
                    effective_hb = max(args.heartbeat_s, 5.0) if is_no_quotes else args.heartbeat_s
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
                        )
                        if exit_action.startswith("SELL_"):
                            ex_px = exit_sig.get("exit_px") if exit_sig else None
                            pnl_est = exit_sig.get("net_pnl_est") if exit_sig else None
                            ex_txt = f"{ex_px*100:.0f}¢" if ex_px is not None else "--"
                            pnl_txt = f"{pnl_est:+.2f}" if pnl_est is not None else "n/a"
                            print(
                                f"  └─ EXIT TARGET: SELL {pos_side} ~{ex_txt} | est_pnl={pnl_txt} | {exit_reason}",
                                flush=True,
                            )
                        print(line, flush=True)
                time.sleep(args.poll_s)
    except KeyboardInterrupt:
        print(f"\n[ev] stopped. final bankroll=${bankroll:.2f} pos={pos_side} {pos_contracts:g}@{pos_entry}")
    finally:
        conn.close()


if __name__ == "__main__":
    main()

