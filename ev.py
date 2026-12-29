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
    limit_rows: int = 0,
) -> dict[str, float]:
    """Continuous/unbucketed historical expectancy summary across all completed windows."""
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

    if up_px is None or down_px is None:
        recent_rows = conn.execute(
            """
            SELECT id, captured_at, window_label, countdown, up_cents, down_cents, target_price, current_price
            FROM html_ticks
            ORDER BY id DESC
            LIMIT 10
            """
        ).fetchall()
        for rr in recent_rows:
            r_up = norm_prob(rr["up_cents"])
            r_dn = norm_prob(rr["down_cents"])
            r_ts = parse_ts(rr["captured_at"]) or cap_ts
            if r_up is not None and r_dn is not None and (cap_ts - r_ts) <= 10.0:
                up_px, down_px = r_up, r_dn
                if target is None and rr["target_price"] is not None:
                    target = float(rr["target_price"])
                break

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

    def base_result(
        action: str,
        side: str,
        reason: str,
        conf: float = 0.0,
        u_mid: float = 0.0,
        d_mid: float = 0.0,
    ) -> dict[str, Any]:
        return {
            "action": action,
            "side": side,
            "reason": reason,
            "stake": 0.0,
            "confidence": conf,
            "ev_range": (0.0, 0.0, 0.0),
            "u_mid": u_mid,
            "d_mid": d_mid,
            "elapsed_s": elapsed_s,
            "gap_to_buy": None,
            "hist_ok": hist_ok,
            "px": None,
        }

    if up_px is None or down_px is None:
        return base_result("PASS", "NONE", "NO_QUOTES", 0.0)
    if age_s is not None and age_s > stale_s:
        return base_result("PASS", "NONE", f"STALE_{age_s:.0f}S", 0.1)

    overround = up_px + down_px
    if overround > 1.08:
        return base_result("PASS", "NONE", f"WIDE_OV_{overround:.2f}", 0.1)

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

    slip_mid = 0.5 * (slippage_min + slippage_max)

    def band(q: float, px: float) -> tuple[float, float, float]:
        tail_mult = 1.25 if px < 0.20 or px > 0.85 else 1.0
        c_mid = min(0.99, px + slip_mid * tail_mult)
        c_lo = min(0.99, px + slippage_max * tail_mult)
        c_hi = min(0.99, px + slippage_min * tail_mult)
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

    best_mid = best_rng[1]
    gap_to_buy = round(max(0.0, min_ev - best_mid), 3)

    price_ok = best_px <= max_price
    agree_ok = disagree <= 0.22

    def stake_for(q: float, px: float) -> float:
        tail_mult = 1.25 if px < 0.20 or px > 0.85 else 1.0
        cost = min(0.99, px + slip_mid * tail_mult)
        edge = q - cost - fee_rate
        if edge <= 0:
            return 0.0
        full_k = edge / max(0.01, 1.0 - cost)
        hist_scale = 1.0 if hist_ok else 0.5
        raw = bankroll * min(max_stake_frac, max(0.0, full_k * kelly_frac * confidence * hist_scale))
        return round(raw, 2)

    effective_min_ev = min_ev + 0.03 if (pos_side in ("UP", "DOWN") and side == pos_side) else min_ev

    if best_mid >= effective_min_ev and price_ok and agree_ok and (hist_ok or not require_hist_gate):
        action = f"BUY_{side}"
        stake = stake_for(best_q, best_px)
        reason = "OK" if hist_ok else "HIST_WARN"
    else:
        action = "PASS"
        stake = 0.0
        reasons = []
        if best_mid < effective_min_ev:
            reasons.append("EV")
        if not price_ok:
            reasons.append(f"PX>{max_price:.2f}")
        if not agree_ok:
            reasons.append("DISAGREE")
        if require_hist_gate and not hist_ok:
            reasons.append(hist_reason)
        reason = ",".join(reasons) if reasons else "FILTERED"

    return {
        "action": action,
        "side": side,
        "reason": reason,
        "stake": stake,
        "confidence": confidence,
        "ev_range": (round(best_rng[0], 3), round(best_rng[1], 3), round(best_rng[2], 3)),
        "u_mid": u_mid,
        "d_mid": d_mid,
        "elapsed_s": elapsed_s,
        "gap_to_buy": gap_to_buy,
        "hist_ok": hist_ok,
        "px": best_px,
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
) -> dict[str, Any] | None:
    if pos_side not in ("UP", "DOWN") or pos_entry is None:
        return None
    up_px, down_px = state["up_px"], state["down_px"]
    elapsed_s = state["elapsed_s"] if state["elapsed_s"] is not None else 450.0
    rem_s = max(0.0, 900.0 - elapsed_s)

    held_px = up_px if pos_side == "UP" else down_px
    opp_px = down_px if pos_side == "UP" else up_px
    held_ev = u_mid if pos_side == "UP" else d_mid
    opp_ev = d_mid if pos_side == "UP" else u_mid
    if held_px is None or opp_px is None:
        return {"action": "HOLD", "reason": "NO_QUOTES", "exit_px": None, "net_pnl_est": None}

    slip_mid = 0.5 * (slippage_min + slippage_max)
    exit_px = max(0.01, held_px - slip_mid)
    net_pnl_est = (exit_px * (1.0 - fee_rate)) - pos_entry

    if (held_px - pos_entry) >= tp_cents or (rem_s <= 90.0 and held_px >= 0.85 and net_pnl_est > 0):
        return {"action": f"SELL_{pos_side}", "reason": "TAKE_PROFIT", "exit_px": exit_px, "net_pnl_est": net_pnl_est}

    if (opp_ev - held_ev) >= 0.05 and held_px >= exit_min_px:
        return {"action": f"SELL_{pos_side}", "reason": "EV_FLIP", "exit_px": exit_px, "net_pnl_est": net_pnl_est}

    if (pos_entry - held_px) >= sl_cents and held_px >= exit_min_px and rem_s > 45.0:
        return {"action": f"SELL_{pos_side}", "reason": "STOP_LOSS", "exit_px": exit_px, "net_pnl_est": net_pnl_est}

    return {"action": "HOLD", "reason": "KEEP", "exit_px": exit_px, "net_pnl_est": net_pnl_est}


def format_hist(hist: dict[str, float]) -> str:
    if not hist:
        return "hist=n/a"
    return f"hist:n={int(hist['n'])},wr={hist['wr']:.0f}%,avg={hist['avg_pnl']:+.2f}"


def main() -> None:
    p = argparse.ArgumentParser(description="Continuous-time EV + exit daemon for $50 bankroll")
    p.add_argument("--db", type=Path, default=Path("data/robinhood_ui.sqlite"))
    p.add_argument("--target", type=float, default=None)
    p.add_argument("--poll-s", type=float, default=1.5)
    p.add_argument("--stale-s", type=float, default=12.0)
    p.add_argument("--fee-rate", type=float, default=0.01)
    p.add_argument("--slippage-min", type=float, default=0.015)
    p.add_argument("--slippage-max", type=float, default=0.03)
    p.add_argument("--min-ev", type=float, default=0.04)
    p.add_argument("--max-price", type=float, default=0.85)
    p.add_argument("--bankroll", type=float, default=50.0)
    p.add_argument("--kelly-frac", type=float, default=0.10)
    p.add_argument("--max-stake-frac", type=float, default=0.02)
    p.add_argument("--hist-limit", type=int, default=0, help="0 = load all rows (no cap)")
    p.add_argument("--min-hist-n", type=int, default=12)
    p.add_argument("--min-hist-avg", type=float, default=-0.05)
    p.add_argument("--require-hist-gate", action="store_true")
    p.add_argument("--pos-side", choices=["NONE", "UP", "DOWN"], default="NONE")
    p.add_argument("--pos-entry", type=float, default=None)
    p.add_argument("--pos-stake", type=float, default=0.0)
    p.add_argument("--tp-cents", type=float, default=0.22)
    p.add_argument("--sl-cents", type=float, default=0.14)
    p.add_argument("--exit-min-px", type=float, default=0.12)
    p.add_argument("--no-color", action="store_true")
    p.add_argument("--show-pass-changes", action="store_true")
    p.add_argument("--heartbeat-s", type=float, default=10.0)
    args = p.parse_args()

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
    last_print_ts = 0.0

    try:
        while True:
            state = fetch_latest_state(conn, args.target)
            if state is not None:
                ev = evaluate_ev(
                    state,
                    hist=hist,
                    fee_rate=args.fee_rate,
                    slippage_min=args.slippage_min,
                    slippage_max=args.slippage_max,
                    min_ev=args.min_ev,
                    max_price=args.max_price,
                    bankroll=args.bankroll,
                    kelly_frac=args.kelly_frac,
                    max_stake_frac=args.max_stake_frac,
                    stale_s=args.stale_s,
                    min_hist_n=args.min_hist_n,
                    min_hist_avg=args.min_hist_avg,
                    require_hist_gate=args.require_hist_gate,
                    pos_side=args.pos_side,
                )
                exit_sig = evaluate_exit(
                    state,
                    pos_side=args.pos_side,
                    pos_entry=args.pos_entry,
                    fee_rate=args.fee_rate,
                    slippage_min=args.slippage_min,
                    slippage_max=args.slippage_max,
                    tp_cents=args.tp_cents,
                    sl_cents=args.sl_cents,
                    exit_min_px=args.exit_min_px,
                    u_mid=ev["u_mid"],
                    d_mid=ev["d_mid"],
                )

                action = ev["action"]
                lo, mid, hi = ev["ev_range"]
                sure = (
                    action in ("BUY_UP", "BUY_DOWN")
                    and lo > 0.0
                    and mid >= args.min_ev
                    and ev["hist_ok"]
                )
                exit_action = exit_sig["action"] if exit_sig else "NONE"
                exit_reason = exit_sig["reason"] if exit_sig else ""
                sig = (
                    state["window_label"],
                    action,
                    exit_action,
                    exit_reason,
                    ev["side"],
                    ev["reason"],
                    sure,
                    round(mid, 2),
                    ev["stake"],
                    ev["gap_to_buy"],
                )
                now = time.time()

                should_print = False
                if exit_action.startswith("SELL_") and sig != last_sig:
                    should_print = True
                elif action in ("BUY_UP", "BUY_DOWN") and sig != last_sig:
                    should_print = True
                elif args.show_pass_changes and action == "PASS" and sig != last_sig:
                    should_print = True
                elif args.heartbeat_s > 0 and (now - last_print_ts) >= args.heartbeat_s:
                    should_print = True

                if should_print:
                    last_sig = sig
                    last_print_ts = now
                    hist_str = format_hist(hist)
                    label = f"SURE_{action}" if sure else action
                    gap = ev["gap_to_buy"]
                    gap_str = "0.000 (READY)" if gap == 0.0 else (f"+{gap:.3f} EV" if gap is not None else "n/a")
                    px_str = f"{ev['px']:.2f}" if ev.get("px") is not None else "n/a"

                    pos_str = ""
                    if exit_sig is not None:
                        ex_px = f"{exit_sig['exit_px']:.2f}" if exit_sig["exit_px"] is not None else "n/a"
                        pnl_est = (
                            f"{exit_sig['net_pnl_est']:+.2f}"
                            if exit_sig["net_pnl_est"] is not None
                            else "n/a"
                        )
                        pos_str = f" | pos={args.pos_side}@{args.pos_entry} -> {exit_action}({exit_reason}) px={ex_px} pnl~{pnl_est}"

                    line = (
                        f"{label} lean={ev['side']} px={px_str} ${ev['stake']:.2f} "
                        f"EV=[{lo:+.3f},{mid:+.3f},{hi:+.3f}] to_buy={gap_str} "
                        f"conf={ev['confidence']} reason={ev['reason']} cd={state['countdown']}{pos_str} | {hist_str}"
                    )
                    if use_color:
                        if exit_action.startswith("SELL_"):
                            color = ANSI["cyan"] + ANSI["bold"]
                        elif ev["reason"].startswith("STALE") or ev["reason"] == "NO_QUOTES":
                            color = ANSI["red"] + ANSI["bold"]
                        elif sure:
                            color = ANSI["green"] + ANSI["bold"]
                        elif action != "PASS":
                            color = ANSI["yellow"] + ANSI["bold"]
                        else:
                            color = ANSI["dim"]
                        line = f"{color}{line}{ANSI['reset']}"
                    print(line, flush=True)
            time.sleep(args.poll_s)
    except KeyboardInterrupt:
        print("\n[ev] stopped.")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
