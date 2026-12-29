from __future__ import annotations

import argparse
import json
import math
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ANSI = {
    "reset": "\033[0m",
    "bold": "\033[1m",
    "dim": "\033[2m",
    "green": "\033[92m",
    "yellow": "\033[93m",
    "red": "\033[91m",
    "cyan": "\033[96m",
}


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


def load_historical_benchmarks(conn: sqlite3.Connection, fee_rate: float, slippage: float) -> dict[int, dict[str, float]]:
    rows = conn.execute(
        """
        SELECT captured_at, window_label, up_cents, down_cents, target_price, current_price
        FROM html_ticks
        ORDER BY id ASC
        """
    ).fetchall()

    grouped: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        ts = parse_ts(r["captured_at"])
        if ts is None:
            continue
        win = str(r["window_label"] or int(ts // 900))
        grouped.setdefault(win, []).append({
            "ts": ts,
            "up": norm_prob(r["up_cents"]),
            "dn": norm_prob(r["down_cents"]),
            "tgt": float(r["target_price"]) if r["target_price"] is not None else None,
            "cur": float(r["current_price"]) if r["current_price"] is not None else None,
        })

    checkpoints = [120, 240, 360, 480, 600, 720, 810]
    stats: dict[int, list[float]] = {cp: [] for cp in checkpoints}
    wins: dict[int, list[int]] = {cp: [] for cp in checkpoints}

    for items in grouped.values():
        start_ts = items[0]["ts"]
        last_cur = next((x["cur"] for x in reversed(items) if x["cur"] is not None), None)
        last_tgt = next((x["tgt"] for x in reversed(items) if x["tgt"] is not None), None)
        if last_cur is None or last_tgt is None:
            continue
        outcome_up = 1 if last_cur >= last_tgt else 0

        for cp in checkpoints:
            cands = [x for x in items if x["up"] is not None and x["dn"] is not None and abs((x["ts"] - start_ts) - cp) <= 60.0]
            if not cands:
                continue
            nt = min(cands, key=lambda x: abs((x["ts"] - start_ts) - cp))
            side_up = (nt["up"] >= 0.5)
            px = min(0.99, (nt["up"] if side_up else nt["dn"]) + slippage)
            won = (outcome_up == 1) if side_up else (outcome_up == 0)
            pnl = ((1.0 - fee_rate) / px - 1.0) if won else -1.0
            stats[cp].append(pnl)
            wins[cp].append(1 if won else 0)

    out: dict[int, dict[str, float]] = {}
    for cp in checkpoints:
        pnls = stats[cp]
        ws = wins[cp]
        if pnls:
            out[cp] = {
                "n": float(len(pnls)),
                "avg_pnl": sum(pnls) / len(pnls),
                "wr": (sum(ws) / len(ws)) * 100.0,
            }
    return out


def fetch_latest_state(conn: sqlite3.Connection, target_fallback: float | None) -> dict[str, Any] | None:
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

    spot: float | None = None
    spot_age_s: float | None = None
    net_rows = conn.execute(
        """
        SELECT captured_at, body_json
        FROM net_captures
        WHERE resp_url LIKE '%/marketdata/indexes/values/v1/%'
        ORDER BY id DESC
        LIMIT 5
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
                        spot_age_s = max(0.0, time.time() - upd)
                        break
        except Exception:
            continue

    if spot is None and row["current_price"] is not None:
        px = float(row["current_price"])
        if math.isfinite(px) and px > 1000:
            spot = px
            spot_age_s = max(0.0, time.time() - cap_ts)

    return {
        "tick_id": row["id"],
        "window_label": row["window_label"],
        "countdown": row["countdown"],
        "elapsed_s": elapsed_s,
        "up_px": up_px,
        "down_px": down_px,
        "target": target,
        "spot": spot,
        "spot_age_s": spot_age_s,
    }


def evaluate_ev(
    state: dict[str, Any],
    fee_rate: float,
    slippage_min: float,
    slippage_max: float,
    min_ev: float,
    bankroll: float,
    kelly_frac: float,
    max_stake_frac: float,
    stale_s: float,
) -> dict[str, Any]:
    up_px = state["up_px"]
    down_px = state["down_px"]
    spot = state["spot"]
    target = state["target"]
    elapsed_s = state["elapsed_s"] if state["elapsed_s"] is not None else 450.0
    age_s = state["spot_age_s"]

    if up_px is None or down_px is None:
        return {"action": "PASS", "reason": "NO_QUOTES", "stake": 0.0, "confidence": 0.0}
    if age_s is not None and age_s > stale_s:
        return {"action": "PASS", "reason": f"STALE_{age_s:.0f}S", "stake": 0.0, "confidence": 0.1}

    overround = up_px + down_px
    mkt_q_up = up_px / overround

    if spot is not None and target is not None and target > 0:
        tau_frac = max(0.05, (900.0 - elapsed_s) / 900.0)
        dist_pct = (spot - target) / target
        spot_q_up = 1.0 / (1.0 + math.exp(-dist_pct * (250.0 / math.sqrt(tau_frac))))
        q_up = 0.55 * mkt_q_up + 0.45 * spot_q_up
        disagree = abs(spot_q_up - mkt_q_up)
    else:
        q_up = mkt_q_up
        disagree = 0.15

    q_up = max(0.01, min(0.99, q_up))
    q_down = 1.0 - q_up

    def band(q: float, px: float) -> tuple[float, float, float]:
        c_mid = min(0.99, px + 0.5 * (slippage_min + slippage_max))
        c_lo = min(0.99, px + slippage_max)
        c_hi = min(0.99, px + slippage_min)
        return (
            max(0.01, q - 0.04) * (1.0 - fee_rate) - c_lo,
            q * (1.0 - fee_rate) - c_mid,
            min(0.99, q + 0.04) * (1.0 - fee_rate) - c_hi,
        )

    u_lo, u_mid, u_hi = band(q_up, up_px)
    d_lo, d_mid, d_hi = band(q_down, down_px)

    fresh_score = 1.0 if age_s is None else max(0.0, min(1.0, 1.0 - age_s / max(1.0, stale_s)))
    ov_pen = max(0.0, overround - 1.0) * 4.0
    agree_score = max(0.0, 1.0 - disagree * 2.5)
    edge_score = max(0.0, min(1.0, (max(u_mid, d_mid) + 0.05) / 0.15))
    confidence = round(max(0.05, min(0.75, 0.35 * fresh_score + 0.30 * agree_score + 0.25 * edge_score - ov_pen)), 2)

    def stake_for(q: float, px: float) -> float:
        cost = min(0.99, px + 0.5 * (slippage_min + slippage_max))
        edge = q - cost - fee_rate
        if edge <= 0:
            return 0.0
        full_k = edge / max(0.01, 1.0 - cost)
        return round(bankroll * min(max_stake_frac, max(0.0, full_k * kelly_frac * confidence)), 2)

    if u_mid >= d_mid and u_mid >= min_ev:
        action, stake, rng = "BUY_UP", stake_for(q_up, up_px), (u_lo, u_mid, u_hi)
    elif d_mid > u_mid and d_mid >= min_ev:
        action, stake, rng = "BUY_DOWN", stake_for(q_down, down_px), (d_lo, d_mid, d_hi)
    else:
        action, stake, rng = "PASS", 0.0, (max(u_lo, d_lo), max(u_mid, d_mid), max(u_hi, d_hi))

    return {
        "action": action,
        "stake": stake,
        "confidence": confidence,
        "ev_range": (round(rng[0], 3), round(rng[1], 3), round(rng[2], 3)),
        "elapsed_s": elapsed_s,
    }


def nearest_hist(hist: dict[int, dict[str, float]], elapsed_s: float | None) -> str:
    if not hist or elapsed_s is None:
        return "hist=n/a"
    cp = min(hist.keys(), key=lambda k: abs(k - elapsed_s))
    h = hist[cp]
    return f"hist@{cp}s:n={int(h['n'])},wr={h['wr']:.0f}%,avg={h['avg_pnl']:+.2f}"


def main() -> None:
    p = argparse.ArgumentParser(description="Print live action suggestions only, compared against historical checkpoints")
    p.add_argument("--db", type=Path, default=Path("data/robinhood_ui.sqlite"))
    p.add_argument("--target", type=float, default=None)
    p.add_argument("--poll-s", type=float, default=2.0)
    p.add_argument("--stale-s", type=float, default=30.0)
    p.add_argument("--fee-rate", type=float, default=0.01)
    p.add_argument("--slippage-min", type=float, default=0.005)
    p.add_argument("--slippage-max", type=float, default=0.02)
    p.add_argument("--min-ev", type=float, default=0.02)
    p.add_argument("--bankroll", type=float, default=0.11)
    p.add_argument("--kelly-frac", type=float, default=0.25)
    p.add_argument("--max-stake-frac", type=float, default=0.05)
    p.add_argument("--no-color", action="store_true")
    p.add_argument("--show-pass-changes", action="store_true", help="Also print once when action flips to PASS")
    args = p.parse_args()

    conn = sqlite3.connect(f"file:{args.db.resolve()}?mode=ro", uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    hist = load_historical_benchmarks(conn, args.fee_rate, 0.5 * (args.slippage_min + args.slippage_max))
    use_color = not args.no_color and sys.stdout.isatty()
    last_sig: tuple[Any, ...] | None = None

    try:
        while True:
            state = fetch_latest_state(conn, args.target)
            if state is not None:
                ev = evaluate_ev(
                    state,
                    fee_rate=args.fee_rate,
                    slippage_min=args.slippage_min,
                    slippage_max=args.slippage_max,
                    min_ev=args.min_ev,
                    bankroll=args.bankroll,
                    kelly_frac=args.kelly_frac,
                    max_stake_frac=args.max_stake_frac,
                    stale_s=args.stale_s,
                )
                action = ev["action"]
                lo, mid, hi = ev["ev_range"]
                sure = action in ("BUY_UP", "BUY_DOWN") and lo > 0.0 and mid >= args.min_ev
                sig = (state["window_label"], action, sure, round(mid, 2), ev["stake"])

                should_print = False
                if action in ("BUY_UP", "BUY_DOWN") and sig != last_sig:
                    should_print = True
                elif args.show_pass_changes and action == "PASS" and sig != last_sig:
                    should_print = True

                if should_print:
                    last_sig = sig
                    hist_str = nearest_hist(hist, ev["elapsed_s"])
                    label = f"SURE_{action}" if sure else action
                    line = (
                        f"{label} ${ev['stake']:.2f} "
                        f"EV=[{lo:+.3f},{mid:+.3f},{hi:+.3f}] conf={ev['confidence']} "
                        f"cd={state['countdown']} | {hist_str}"
                    )
                    if use_color:
                        color = (ANSI["green"] + ANSI["bold"]) if sure else (ANSI["yellow"] if action != "PASS" else ANSI["dim"])
                        line = f"{color}{line}{ANSI['reset']}"
                    print(line, flush=True)
            time.sleep(args.poll_s)
    except KeyboardInterrupt:
        print("\n[ev] stopped.")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
