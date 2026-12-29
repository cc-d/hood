from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

SLUG_WINDOW_RE = re.compile(
    r"(?P<sh>\d{1,2})-(?P<sm>\d{2})-(?P<sp>am|pm)-(?P<eh>\d{1,2})-(?P<em>\d{2})-(?P<ep>am|pm)-(?P<tz>[a-z]+)-(?P<mon>[a-z]+)-(?P<day>\d{1,2})-(?P<year>\d{4})",
    re.IGNORECASE,
)


@dataclass
class Tick:
    ts: float
    event_id: str
    window_start: float
    window_end: float
    up_price: float | None
    down_price: float | None
    spot: float | None
    target: float | None
    outcome_up: int | None
    outcome_source: str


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


def parse_window_from_event_id(event_id: str) -> tuple[float, float] | None:
    m = SLUG_WINDOW_RE.search(event_id.replace("_", "-"))
    if not m:
        return None
    tz_map = {"est": "America/New_York", "edt": "America/New_York", "cst": "America/Chicago", "cdt": "America/Chicago"}
    tz = ZoneInfo(tz_map.get(m.group("tz").lower(), "America/New_York"))
    month_str = f"{m.group('mon').title()} {m.group('day')} {m.group('year')}"
    for fmt in ("%b %d %Y", "%B %d %Y"):
        try:
            day_dt = datetime.strptime(month_str, fmt)
            break
        except ValueError:
            day_dt = None
    if day_dt is None:
        return None

    def to_24h(h: int, ap: str) -> int:
        ap = ap.lower()
        if ap == "am":
            return 0 if h == 12 else h
        return 12 if h == 12 else h + 12

    sh = to_24h(int(m.group("sh")), m.group("sp"))
    eh = to_24h(int(m.group("eh")), m.group("ep"))
    start_dt = day_dt.replace(hour=sh, minute=int(m.group("sm")), second=0, tzinfo=tz)
    end_dt = day_dt.replace(hour=eh, minute=int(m.group("em")), second=0, tzinfo=tz)
    if end_dt <= start_dt:
        end_dt = end_dt.replace(day=end_dt.day + 1)
    return start_dt.astimezone(timezone.utc).timestamp(), end_dt.astimezone(timezone.utc).timestamp()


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


def load_records_from_jsonl(path: Path) -> tuple[str, list[dict[str, Any]]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return "jsonl", rows


def load_records_from_sqlite(path: Path, table_override: str | None = None) -> tuple[str, list[dict[str, Any]]]:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
    chosen = table_override
    if not chosen:
        for cand in ("html_ticks", "snapshots", "parsed_contracts"):
            if cand in tables:
                chosen = cand
                break
    if not chosen:
        conn.close()
        raise RuntimeError(f"No supported table found in {path}. Tables: {tables}")
    rows = [dict(r) for r in conn.execute(f"SELECT * FROM {chosen}").fetchall()]
    conn.close()
    return f"{chosen} (all tables: {tables})", rows


def normalize_ticks(raw_rows: list[dict[str, Any]], window_s: float = 900.0) -> tuple[list[Tick], dict[str, int]]:
    stats = {
        "raw_rows": len(raw_rows),
        "no_ts": 0,
        "valid_price_rows": 0,
        "missing_price_rows": 0,
        "labeled_events": 0,
        "fallback_spot_events": 0,
        "unlabeled_events": 0,
    }
    grouped: dict[str, list[dict[str, Any]]] = {}
    for r in raw_rows:
        ts = parse_ts(
            r.get("captured_at")
            or r.get("ts")
            or r.get("timestamp")
            or r.get("created_at")
        )
        if ts is None:
            stats["no_ts"] += 1
            continue
        ev = str(
            r.get("event_id")
            or r.get("event_key")
            or r.get("event_ticker")
            or r.get("ticker")
            or r.get("page_url")
            or int(ts // window_s)
        )
        grouped.setdefault(ev, []).append({**r, "_ts": ts})

    ticks: list[Tick] = []
    for ev, items in grouped.items():
        items.sort(key=lambda x: x["_ts"])
        parsed_win = parse_window_from_event_id(ev)
        if parsed_win is not None:
            start_ts, end_ts = parsed_win
        else:
            start_ts = items[0]["_ts"]
            end_ts = start_ts + window_s

        outcome_up: int | None = None
        outcome_src = "none"
        for it in reversed(items):
            if it.get("y") in (0, 1):
                outcome_up = int(it["y"])
                outcome_src = "label_y"
                break
            res = str(it.get("result") or "").strip().lower()
            if res in ("yes", "up", "1"):
                outcome_up = 1
                outcome_src = "result"
                break
            if res in ("no", "down", "0"):
                outcome_up = 0
                outcome_src = "result"
                break

        if outcome_up is None:
            last_spot = next(
                (
                    float(it.get("current_price") if it.get("current_price") is not None else it.get("cur"))
                    for it in reversed(items)
                    if (it.get("current_price") is not None or it.get("cur") is not None)
                    and float(it.get("current_price") if it.get("current_price") is not None else it.get("cur")) > 1000
                ),
                None,
            )
            last_tgt = next(
                (
                    float(it.get("target_price") if it.get("target_price") is not None else it.get("tgt"))
                    for it in reversed(items)
                    if (it.get("target_price") is not None or it.get("tgt") is not None)
                    and float(it.get("target_price") if it.get("target_price") is not None else it.get("tgt")) > 1000
                ),
                None,
            )
            if last_spot is not None and last_tgt is not None:
                outcome_up = 1 if last_spot >= last_tgt else 0
                outcome_src = "spot_fallback"
                stats["fallback_spot_events"] += 1
            else:
                stats["unlabeled_events"] += 1
        else:
            stats["labeled_events"] += 1

        for it in items:
            raw_up = (
                it.get("up_price")
                if it.get("up_price") is not None
                else (
                    it.get("up_cents")
                    if it.get("up_cents") is not None
                    else (it.get("yes_price") if it.get("yes_price") is not None else it.get("mid_prob"))
                )
            )
            up_p = norm_prob(raw_up)

            raw_down = (
                it.get("down_price")
                if it.get("down_price") is not None
                else (
                    it.get("down_cents")
                    if it.get("down_cents") is not None
                    else (it.get("no_price") if it.get("no_price") is not None else (1.0 - up_p if up_p else None))
                )
            )
            down_p = norm_prob(raw_down)
            if up_p is not None and down_p is not None:
                stats["valid_price_rows"] += 1
            else:
                stats["missing_price_rows"] += 1

            spot_val = it.get("current_price") if it.get("current_price") is not None else it.get("cur")
            tgt_val = it.get("target_price") if it.get("target_price") is not None else it.get("tgt")
            spot = float(spot_val) if spot_val is not None else None
            tgt = float(tgt_val) if tgt_val is not None else None

            ticks.append(
                Tick(
                    ts=it["_ts"],
                    event_id=ev,
                    window_start=start_ts,
                    window_end=end_ts,
                    up_price=up_p,
                    down_price=down_p,
                    spot=spot,
                    target=tgt,
                    outcome_up=outcome_up,
                    outcome_source=outcome_src,
                )
            )
    return ticks, stats


def nearest_tick(event_ticks: list[Tick], target_ts: float, tol_s: float = 90.0) -> Tick | None:
    best: Tick | None = None
    best_dist = tol_s
    for t in event_ticks:
        if t.up_price is None or t.down_price is None:
            continue
        d = abs(t.ts - target_ts)
        if d <= best_dist:
            best = t
            best_dist = d
    return best


def simulate_window_trade(
    event_ticks: list[Tick],
    entry_elapsed_s: float,
    exit_elapsed_s: float | None,
    stake: float,
    fee_rate: float,
    slippage: float,
    min_edge: float,
) -> dict[str, Any] | None:
    start_ts = event_ticks[0].window_start
    entry_tick = nearest_tick(event_ticks, start_ts + entry_elapsed_s, tol_s=120.0)
    if entry_tick is None or entry_tick.outcome_up is None:
        return None
    assert entry_tick.up_price is not None and entry_tick.down_price is not None

    if entry_tick.spot is not None and entry_tick.target is not None and entry_tick.target > 0:
        dist_pct = (entry_tick.spot - entry_tick.target) / entry_tick.target
        q_up = 1.0 / (1.0 + math.exp(-dist_pct * 400.0))
        q_up = 0.5 * q_up + 0.5 * entry_tick.up_price
    else:
        q_up = entry_tick.up_price
    q_down = 1.0 - q_up

    cost_up = min(0.99, entry_tick.up_price + slippage)
    cost_down = min(0.99, entry_tick.down_price + slippage)
    edge_up = q_up - cost_up - fee_rate
    edge_down = q_down - cost_down - fee_rate

    if edge_up >= edge_down and edge_up >= min_edge:
        side = "UP"
        entry_px = cost_up
        won = entry_tick.outcome_up == 1
    elif edge_down > edge_up and edge_down >= min_edge:
        side = "DOWN"
        entry_px = cost_down
        won = entry_tick.outcome_up == 0
    else:
        return None

    shares = stake / entry_px

    if exit_elapsed_s is not None and exit_elapsed_s > entry_elapsed_s:
        exit_tick = nearest_tick(event_ticks, start_ts + exit_elapsed_s, tol_s=120.0)
        exit_px = (exit_tick.up_price if side == "UP" else exit_tick.down_price) if exit_tick else None
        if exit_px is not None:
            sell_px = max(0.01, exit_px - slippage)
            pnl = shares * sell_px * (1.0 - fee_rate) - stake
            return {
                "event_id": event_ticks[0].event_id,
                "side": side,
                "entry_px": round(entry_px, 3),
                "outcome_up": entry_tick.outcome_up,
                "outcome_src": entry_tick.outcome_source,
                "pnl": pnl,
                "won": 1 if pnl > 0 else 0,
                "exit_mode": f"sell@{int(exit_elapsed_s)}s",
            }

    payout = shares * 1.0 if won else 0.0
    pnl = payout * (1.0 - fee_rate) - stake
    return {
        "event_id": event_ticks[0].event_id,
        "side": side,
        "entry_px": round(entry_px, 3),
        "outcome_up": entry_tick.outcome_up,
        "outcome_src": entry_tick.outcome_source,
        "pnl": pnl,
        "won": 1 if won else 0,
        "exit_mode": "hold_settle",
    }


def summarize_trades(trades: list[dict[str, Any]]) -> dict[str, float]:
    n = len(trades)
    if n == 0:
        return {"n": 0, "pnl": 0.0, "win_rate": 0.0, "max_dd": 0.0, "score": -1e9}
    pnls = [t["pnl"] for t in trades]
    equity = peak = max_dd = 0.0
    for p in pnls:
        equity += p
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    total_pnl = sum(pnls)
    return {
        "n": float(n),
        "pnl": round(total_pnl, 4),
        "win_rate": round(sum(t["won"] for t in trades) / n, 4),
        "max_dd": round(max_dd, 4),
        "score": round(total_pnl - 0.5 * max_dd, 4),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--table", type=str, default=None)
    parser.add_argument("--window-s", type=float, default=900.0)
    parser.add_argument("--stake", type=float, default=10.0)
    parser.add_argument("--fee-rate", type=float, default=0.01)
    parser.add_argument("--slippage", type=float, default=0.01)
    parser.add_argument("--min-edge", type=float, default=0.02)
    parser.add_argument("--train-frac", type=float, default=0.7)
    parser.add_argument("--min-trades", type=int, default=1)
    parser.add_argument("--show-trades", action="store_true")
    args = parser.parse_args()

    if args.input.suffix in {".sqlite", ".db"}:
        src_info, raw_rows = load_records_from_sqlite(args.input, args.table)
    else:
        src_info, raw_rows = load_records_from_jsonl(args.input)

    ticks, stats = normalize_ticks(raw_rows, window_s=args.window_s)
    events: dict[str, list[Tick]] = {}
    for t in ticks:
        events.setdefault(t.event_id, []).append(t)
    ordered_events = sorted(events.values(), key=lambda ev: ev[0].window_start)

    print(f"Source: {src_info}")
    print(f"Audit: {stats} | events={len(ordered_events)}")
    if len(ordered_events) < 2:
        print("Not enough events to run walk-forward optimization.")
        return

    split_idx = max(1, int(len(ordered_events) * args.train_frac))
    train_events = ordered_events[:split_idx]
    test_events = ordered_events[split_idx:]

    entry_grid = [30.0, 120.0, 240.0, 360.0, 480.0, 600.0, 720.0, 810.0]
    exit_grid: list[float | None] = [300.0, 480.0, 600.0, 720.0, 810.0, None]

    results = []
    for entry_s in entry_grid:
        for exit_s in exit_grid:
            if exit_s is not None and exit_s <= entry_s + 30.0:
                continue
            tr_trades = [tr for ev in train_events if (tr := simulate_window_trade(ev, entry_s, exit_s, args.stake, args.fee_rate, args.slippage, args.min_edge))]
            te_trades = [tr for ev in test_events if (tr := simulate_window_trade(ev, entry_s, exit_s, args.stake, args.fee_rate, args.slippage, args.min_edge))]
            tr_sum = summarize_trades(tr_trades)
            te_sum = summarize_trades(te_trades)
            if tr_sum["n"] >= args.min_trades and te_sum["n"] >= 1:
                results.append((entry_s, exit_s, tr_sum, te_sum, te_trades))

    results.sort(key=lambda x: x[3]["score"], reverse=True)
    print(f"Events: total={len(ordered_events)} train={len(train_events)} test={len(test_events)}")
    print(f"{'BUY_s':>6} {'SELL':>10} | {'TR_N':>4} {'TR_PNL':>8} | {'TE_N':>4} {'TE_PNL':>8} {'TE_WR':>6} {'TE_DD':>7}")
    print("-" * 66)
    for entry_s, exit_s, tr_sum, te_sum, te_trades in results[:10]:
        sell_lbl = "SETTLE" if exit_s is None else f"{int(exit_s)}s"
        print(
            f"{int(entry_s):>6} {sell_lbl:>10} | "
            f"{int(tr_sum['n']):>4} {tr_sum['pnl']:>8.2f} | "
            f"{int(te_sum['n']):>4} {te_sum['pnl']:>8.2f} {te_sum['win_rate']:>6.2%} {te_sum['max_dd']:>7.2f}"
        )
        if args.show_trades:
            for t in te_trades:
                print(f"    test trade: {t}")


if __name__ == "__main__":
    main()
