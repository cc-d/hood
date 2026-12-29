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
            last_spot = next((float(it.get("current_price") if it.get("current_price") is not None else it.get("cur")) for it in reversed(items) if (it.get("current_price") is not None or it.get("cur") is not None)), None)
            last_tgt = next((float(it.get("target_price") if it.get("target_price") is not None else it.get("tgt")) for it in reversed(items) if (it.get("target_price") is not None or it.get("tgt") is not None)), None)
            if last_spot is not None and last_tgt is not None:
                outcome_up = 1 if last_spot >= last_tgt else 0

        for it in items:
            raw_up = it.get("up_price") if it.get("up_price") is not None else (it.get("up_cents") if it.get("up_cents") is not None else (it.get("yes_price") if it.get("yes_price") is not None else it.get("mid_prob")))
            up_p = norm_prob(raw_up)
            raw_down = it.get("down_price") if it.get("down_price") is not None else (it.get("down_cents") if it.get("down_cents") is not None else (it.get("no_price") if it.get("no_price") is not None else (1.0 - up_p if up_p else None)))
            down_p = norm_prob(raw_down)
            spot_val = it.get("current_price") if it.get("current_price") is not None else it.get("cur")
            tgt_val = it.get("target_price") if it.get("target_price") is not None else it.get("tgt")
            ticks.append(Tick(ts=it["_ts"], event_id=ev, window_start=start_ts, up_price=up_p, down_price=down_p, spot=float(spot_val) if spot_val is not None else None, target=float(tgt_val) if tgt_val is not None else None, outcome_up=outcome_up))
    return ticks


def estimate_historical_bucket_win_rate(ticks: list[Tick], elapsed_s: float, up_price: float, tol_s: float = 90.0) -> tuple[int, float | None]:
    events: dict[str, list[Tick]] = {}
    for t in ticks:
        events.setdefault(t.event_id, []).append(t)
    wins = 0
    total = 0
    for ev_ticks in events.values():
        start = ev_ticks[0].window_start
        candidates = [t for t in ev_ticks if t.up_price is not None and t.outcome_up is not None and abs((t.ts - start) - elapsed_s) <= tol_s]
        if not candidates:
            continue
        nearest = min(candidates, key=lambda t: abs((t.ts - start) - elapsed_s))
        if abs((nearest.up_price or 0.0) - up_price) <= 0.15:
            total += 1
            if nearest.outcome_up == 1:
                wins += 1
    return total, (wins / total if total > 0 else None)


def main() -> None:
    p = argparse.ArgumentParser(description="Determine optimal action for current 15-min Up/Down option pricing")
    p.add_argument("--db", type=Path, default=None, help="Optional historical SQLite/JSONL for empirical prior")
    p.add_argument("--table", type=str, default=None)
    p.add_argument("--up", type=float, required=True, help="Current Up price (cents like 67 or prob like 0.67)")
    p.add_argument("--down", type=float, default=None, help="Current Down price (cents or prob; defaults to 1-up)")
    p.add_argument("--elapsed-s", type=float, default=600.0, help="Seconds elapsed in current 15m window (0..900)")
    p.add_argument("--spot", type=float, default=None, help="Current spot/index price")
    p.add_argument("--target", type=float, default=None, help="Target/strike price")
    p.add_argument("--position", choices=["none", "up", "down"], default="none")
    p.add_argument("--bankroll", type=float, default=100.0)
    p.add_argument("--max-stake-frac", type=float, default=0.05)
    p.add_argument("--kelly-frac", type=float, default=0.25)
    p.add_argument("--fee-rate", type=float, default=0.01)
    p.add_argument("--slippage", type=float, default=0.01)
    p.add_argument("--min-ev", type=float, default=0.02)
    args = p.parse_args()

    up_px = norm_prob(args.up)
    if up_px is None:
        raise SystemExit("Invalid --up price")
    down_px = norm_prob(args.down) if args.down is not None else max(0.01, min(0.99, 1.0 - up_px))

    # Market-implied probability normalized for overround
    overround = up_px + down_px
    mkt_q_up = up_px / overround

    # Spot-vs-target prior if provided
    if args.spot is not None and args.target is not None and args.target > 0:
        tau_frac = max(0.05, (900.0 - args.elapsed_s) / 900.0)
        dist_pct = (args.spot - args.target) / args.target
        spot_q_up = 1.0 / (1.0 + math.exp(-dist_pct * (250.0 / math.sqrt(tau_frac))))
        q_up = 0.45 * mkt_q_up + 0.35 * spot_q_up + 0.20 * up_px
    else:
        q_up = 0.75 * mkt_q_up + 0.25 * up_px

    # Blend with historical similar-price/elapsed-time bucket if DB supplied
    hist_n = 0
    if args.db and args.db.exists():
        ticks = load_ticks(args.db, table=args.table)
        hist_n, hist_q_up = estimate_historical_bucket_win_rate(ticks, args.elapsed_s, up_px)
        if hist_q_up is not None and hist_n >= 3:
            w = min(0.35, hist_n / 30.0)
            q_up = (1.0 - w) * q_up + w * hist_q_up

    q_up = max(0.01, min(0.99, q_up))
    q_down = 1.0 - q_up

    cost_up = min(0.99, up_px + args.slippage)
    cost_down = min(0.99, down_px + args.slippage)
    ev_up = q_up * (1.0 - args.fee_rate) - cost_up
    ev_down = q_down * (1.0 - args.fee_rate) - cost_down

    def kelly_stake(q: float, cost: float) -> float:
        edge = q - cost - args.fee_rate
        if edge <= 0:
            return 0.0
        full_k = edge / max(0.01, 1.0 - cost)
        frac = min(args.max_stake_frac, max(0.0, full_k * args.kelly_frac))
        return round(args.bankroll * frac, 2)

    if args.position == "up":
        sell_net = max(0.01, up_px - args.slippage) * (1.0 - args.fee_rate)
        hold_ev = q_up * (1.0 - args.fee_rate)
        action = "SELL_UP" if sell_net > hold_ev + args.min_ev else "HOLD_UP"
        stake = 0.0
    elif args.position == "down":
        sell_net = max(0.01, down_px - args.slippage) * (1.0 - args.fee_rate)
        hold_ev = q_down * (1.0 - args.fee_rate)
        action = "SELL_DOWN" if sell_net > hold_ev + args.min_ev else "HOLD_DOWN"
        stake = 0.0
    else:
        if ev_up >= ev_down and ev_up >= args.min_ev:
            action = "BUY_UP"
            stake = kelly_stake(q_up, cost_up)
        elif ev_down > ev_up and ev_down >= args.min_ev:
            action = "BUY_DOWN"
            stake = kelly_stake(q_down, cost_down)
        else:
            action = "PASS"
            stake = 0.0

    print(
        json.dumps(
            {
                "action": action,
                "suggested_stake": stake,
                "q_up": round(q_up, 4),
                "q_down": round(q_down, 4),
                "ev_up": round(ev_up, 4),
                "ev_down": round(ev_down, 4),
                "cost_up": round(cost_up, 4),
                "cost_down": round(cost_down, 4),
                "hist_bucket_n": hist_n,
                "note": "Treat as paper/shadow signal until labeled settlement rows (y) replace fallback spot labels.",
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
