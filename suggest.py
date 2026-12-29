from __future__ import annotations

import argparse
import json
import math
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass
class Tick:
    ts: float
    event_id: str
    window_start: float
    up_price: float | None
    down_price: float | None
    spot: float | None
    target: float | None
    outcome_up: int | None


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


def norm_prob(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, str):
        s = val.strip().replace("¢", "").replace("$", "")
        if not s or s == "--" or s.lower() in {"none", "null", "nan"}:
            return None
        val = s
    try:
        x = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(x) or x <= 0:
        return None
    if x > 1.0:
        x = x / 100.0
    if x <= 0.01 or x >= 0.99:
        return None
    return x


def load_ticks(path: Path, table: str | None = None, window_s: float = 900.0) -> list[Tick]:
    rows: list[dict[str, Any]] = []
    if path.suffix in {".sqlite", ".db"}:
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        chosen = table or next((t for t in ("html_ticks", "snapshots", "parsed_contracts") if t in tables), None)
        if chosen:
            rows = [dict(r) for r in conn.execute(f"SELECT * FROM {chosen}").fetchall()]
        conn.close()
    else:
        with path.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        pass

    grouped: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        ts = parse_ts(r.get("captured_at") or r.get("ts") or r.get("timestamp") or r.get("created_at"))
        if ts is None:
            continue
        ev = str(r.get("event_id") or r.get("event_key") or r.get("event_ticker") or r.get("page_url") or int(ts // window_s))
        grouped.setdefault(ev, []).append({**r, "_ts": ts})

    ticks: list[Tick] = []
    for ev, items in grouped.items():
        items.sort(key=lambda x: x["_ts"])
        start_ts = items[0]["_ts"]
        outcome_up: int | None = None
        for it in reversed(items):
            if it.get("y") in (0, 1):
                outcome_up = int(it["y"])
                break
            res = str(it.get("result") or "").strip().lower()
            if res in ("yes", "up", "1"):
                outcome_up = 1
                break
            if res in ("no", "down", "0"):
                outcome_up = 0
                break
        if outcome_up is None:
            last_spot = next(
                (float(it.get("current_price") if it.get("current_price") is not None else it.get("cur"))
                 for it in reversed(items)
                 if it.get("current_price") is not None or it.get("cur") is not None),
                None,
            )
            last_tgt = next(
                (float(it.get("target_price") if it.get("target_price") is not None else it.get("tgt"))
                 for it in reversed(items)
                 if it.get("target_price") is not None or it.get("tgt") is not None),
                None,
            )
            if last_spot is not None and last_tgt is not None:
                outcome_up = 1 if last_spot >= last_tgt else 0

        for it in items:
            raw_up = (
                it.get("up_price") if it.get("up_price") is not None
                else (it.get("up_cents") if it.get("up_cents") is not None
                      else (it.get("yes_price") if it.get("yes_price") is not None else it.get("mid_prob")))
            )
            up_p = norm_prob(raw_up)
            raw_down = (
                it.get("down_price") if it.get("down_price") is not None
                else (it.get("down_cents") if it.get("down_cents") is not None
                      else (it.get("no_price") if it.get("no_price") is not None else (1.0 - up_p if up_p else None)))
            )
            down_p = norm_prob(raw_down)
            spot_val = it.get("current_price") if it.get("current_price") is not None else it.get("cur")
            tgt_val = it.get("target_price") if it.get("target_price") is not None else it.get("tgt")
            ticks.append(Tick(
                ts=it["_ts"],
                event_id=ev,
                window_start=start_ts,
                up_price=up_p,
                down_price=down_p,
                spot=float(spot_val) if spot_val is not None else None,
                target=float(tgt_val) if tgt_val is not None else None,
                outcome_up=outcome_up,
            ))
    return ticks


def main() -> None:
    p = argparse.ArgumentParser(description="Suggest exact buy time, stake, option, and predicted outcome")
    p.add_argument("--db", type=Path, required=True, help="Path to SQLite or JSONL history")
    p.add_argument("--table", type=str, default=None)
    p.add_argument("--up", type=str, default=None, help="Live Up price (e.g. 67 or --)")
    p.add_argument("--down", type=str, default=None, help="Live Down price (e.g. 33 or --)")
    p.add_argument("--elapsed-s", type=float, default=600.0, help="Seconds elapsed in current 15m window (0..900)")
    p.add_argument("--spot", type=float, default=None, help="Current BTC/BRTI spot price")
    p.add_argument("--target", type=float, default=None, help="Window target price")
    p.add_argument("--bankroll", type=float, default=0.11, help="Available bankroll ($)")
    p.add_argument("--fee-rate", type=float, default=0.01)
    p.add_argument("--slippage", type=float, default=0.01)
    p.add_argument("--kelly-frac", type=float, default=0.25)
    p.add_argument("--max-stake-frac", type=float, default=0.05)
    p.add_argument("--min-ev", type=float, default=0.02)
    args = p.parse_args()

    ticks = load_ticks(args.db, table=args.table)
    events: dict[str, list[Tick]] = {}
    for t in ticks:
        events.setdefault(t.event_id, []).append(t)

    # 1. Pick best historical entry second (buy window) by average settlement EV
    entry_grid = [120, 240, 360, 480, 600, 720, 810]
    best_buy_s = 600
    best_score = -1e9
    for buy_s in entry_grid:
        pnls = []
        for ev_ticks in events.values():
            start = ev_ticks[0].window_start
            cands = [t for t in ev_ticks if t.up_price is not None and t.down_price is not None and t.outcome_up is not None and abs((t.ts - start) - buy_s) <= 90.0]
            if not cands:
                continue
            nt = min(cands, key=lambda t: abs((t.ts - start) - buy_s))
            if nt.spot is not None and nt.target is not None and nt.target > 0:
                dp = (nt.spot - nt.target) / nt.target
                q_up = 0.5 * (1.0 / (1.0 + math.exp(-dp * 400.0))) + 0.5 * nt.up_price
            else:
                q_up = nt.up_price
            side_up = q_up >= 0.5
            px = min(0.99, (nt.up_price if side_up else nt.down_price) + args.slippage)
            won = (nt.outcome_up == 1) if side_up else (nt.outcome_up == 0)
            pnls.append((1.0 - args.fee_rate) / px - 1.0 if won else -1.0)
        if len(pnls) >= 2:
            avg_pnl = sum(pnls) / len(pnls)
            if avg_pnl > best_score:
                best_score = avg_pnl
                best_buy_s = buy_s

    # 2. Validate live quotes
    up_px = norm_prob(args.up)
    down_px = norm_prob(args.down) if args.down is not None else (max(0.01, min(0.99, 1.0 - up_px)) if up_px is not None else None)

    if up_px is None or down_px is None:
        print(json.dumps({
            "when_to_buy": f"At ~{best_buy_s}s ({best_buy_s // 60}m{best_buy_s % 60:02d}s) into next active 15-min window",
            "option": "PASS",
            "for_how_much": 0.0,
            "predicted_outcome": "UNKNOWN",
            "reason": "missing_or_unquoted_prices",
        }, indent=2))
        return

    # 3. Predict outcome probability (q_up / q_down)
    overround = up_px + down_px
    mkt_q_up = up_px / overround
    if args.spot is not None and args.target is not None and args.target > 0:
        tau_frac = max(0.05, (900.0 - args.elapsed_s) / 900.0)
        dist_pct = (args.spot - args.target) / args.target
        spot_q_up = 1.0 / (1.0 + math.exp(-dist_pct * (250.0 / math.sqrt(tau_frac))))
        q_up = 0.55 * mkt_q_up + 0.45 * spot_q_up
    else:
        q_up = mkt_q_up

    q_up = max(0.01, min(0.99, q_up))
    q_down = 1.0 - q_up
    pred_outcome = "UP" if q_up >= q_down else "DOWN"
    pred_prob = max(q_up, q_down)

    cost_up = min(0.99, up_px + args.slippage)
    cost_down = min(0.99, down_px + args.slippage)
    ev_up = q_up * (1.0 - args.fee_rate) - cost_up
    ev_down = q_down * (1.0 - args.fee_rate) - cost_down

    def stake_for(q: float, cost: float) -> float:
        edge = q - cost - args.fee_rate
        if edge <= 0:
            return 0.0
        full_k = edge / max(0.01, 1.0 - cost)
        frac = min(args.max_stake_frac, max(0.0, full_k * args.kelly_frac))
        return round(args.bankroll * frac, 2)

    if ev_up >= ev_down and ev_up >= args.min_ev:
        option = "BUY_UP"
        amount = stake_for(q_up, cost_up)
    elif ev_down > ev_up and ev_down >= args.min_ev:
        option = "BUY_DOWN"
        amount = stake_for(q_down, cost_down)
    else:
        option = "PASS"
        amount = 0.0

    when_str = (
        f"NOW (elapsed={int(args.elapsed_s)}s >= optimal {best_buy_s}s)"
        if args.elapsed_s >= best_buy_s and option != "PASS"
        else f"WAIT until ~{best_buy_s}s ({best_buy_s // 60}m{best_buy_s % 60:02d}s) into the window"
    )

    print(json.dumps({
        "when_to_buy": when_str,
        "option": option,
        "for_how_much": amount,
        "predicted_outcome": pred_outcome,
        "predicted_prob": round(pred_prob, 4),
        "ev_up": round(ev_up, 4),
        "ev_down": round(ev_down, 4),
        "cost_up": round(cost_up, 4),
        "cost_down": round(cost_down, 4),
        "best_buy_s_from_history": best_buy_s,
    }, indent=2))


if __name__ == "__main__":
    main()
