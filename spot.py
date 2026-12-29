from __future__ import annotations

import argparse
import json
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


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


def is_sane_btc(val: Any, target: float | None = None) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        x = float(val)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(x) or x <= 1000:
        return None
    if target and target > 0 and abs(x - target) / target > 0.08:
        return None
    return x


def load_spot_series(db_path: Path, target: float | None = None) -> list[tuple[float, float, str]]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    series: list[tuple[float, float, str]] = []

    if "net_captures" in tables:
        rows = conn.execute(
            """
            SELECT captured_at, resp_url, body_json
            FROM net_captures
            WHERE resp_url LIKE '%/marketdata/indexes/%'
            ORDER BY id DESC
            LIMIT 400
            """
        ).fetchall()
        for r in rows:
            cap_ts = parse_ts(r["captured_at"]) or 0.0
            url = str(r["resp_url"] or "")
            try:
                payload = json.loads(r["body_json"] or "{}")
            except json.JSONDecodeError:
                continue

            if "values/v1" in url:
                items = payload.get("data") or []
                if isinstance(items, list) and items:
                    d = (items[0] or {}).get("data") or {}
                    px = is_sane_btc(d.get("value"), target)
                    ts = parse_ts(d.get("updated_at") or d.get("venue_timestamp")) or cap_ts
                    if px is not None and ts:
                        series.append((ts, px, "brti_live"))

            elif "historicals/v1" in url:
                data = payload.get("data") or {}
                inner = data.get("data") if isinstance(data.get("data"), dict) else data
                pts = (inner or {}).get("data_points") or []
                for pt in pts:
                    px = is_sane_btc(pt.get("close_value") or pt.get("open_value"), target)
                    ts = parse_ts(pt.get("begins_at")) or cap_ts
                    if px is not None and ts:
                        series.append((ts, px, "brti_hist"))

    if "html_ticks" in tables:
        rows = conn.execute(
            """
            SELECT captured_at, current_price, target_price
            FROM html_ticks
            ORDER BY id DESC
            LIMIT 300
            """
        ).fetchall()
        for r in rows:
            ts = parse_ts(r["captured_at"])
            t_ref = target or is_sane_btc(r["target_price"])
            px = is_sane_btc(r["current_price"], t_ref)
            if px is not None and ts:
                series.append((ts, px, "dom_tick"))

    conn.close()
    # Deduplicate by rounded timestamp & source priority
    prio = {"brti_live": 3, "brti_hist": 2, "dom_tick": 1}
    dedup: dict[int, tuple[float, float, str]] = {}
    for ts, px, src in sorted(series, key=lambda x: (x[0], prio.get(x[2], 0))):
        bucket = int(ts // 5)
        prev = dedup.get(bucket)
        if prev is None or prio.get(src, 0) >= prio.get(prev[2], 0):
            dedup[bucket] = (ts, px, src)
    return sorted(dedup.values(), key=lambda x: x[0])


def main() -> None:
    p = argparse.ArgumentParser(description="Compute optimized BRTI spot for current 15-min window")
    p.add_argument("--db", type=Path, default=Path("data/robinhood_ui.sqlite"))
    p.add_argument("--target", type=float, default=None)
    p.add_argument("--alpha", type=float, default=0.35)
    p.add_argument("--max-age-s", type=float, default=120.0)
    args = p.parse_args()

    series = load_spot_series(args.db, target=args.target)
    if not series:
        print(json.dumps({"optimized_spot": None, "reason": "no_valid_spot_series"}, indent=2))
        return

    now_ts = datetime.now(timezone.utc).timestamp()
    latest_ts, latest_px, latest_src = series[-1]
    age_s = max(0.0, now_ts - latest_ts)

    ewma = series[0][1]
    for _, px, _ in series[1:]:
        ewma = args.alpha * px + (1.0 - args.alpha) * ewma

    last_60 = [px for ts, px, _ in series if ts >= latest_ts - 60.0]
    proj_60s_avg = sum(last_60) / len(last_60)

    # Blend latest BRTI with EWMA; weight slightly toward 60s average near settlement
    opt_spot = 0.65 * latest_px + 0.35 * ewma
    delta = (opt_spot - args.target) if args.target else None
    delta_pct = ((delta / args.target) * 100.0) if (delta is not None and args.target) else None

    print(
        json.dumps(
            {
                "optimized_spot": round(opt_spot, 4),
                "latest_spot": round(latest_px, 4),
                "latest_source": latest_src,
                "age_s": round(age_s, 1),
                "stale": age_s > args.max_age_s,
                "ewma_spot": round(ewma, 4),
                "proj_60s_settle_avg": round(proj_60s_avg, 4),
                "samples_used": len(series),
                "delta_vs_target": round(delta, 4) if delta is not None else None,
                "delta_pct": round(delta_pct, 4) if delta_pct is not None else None,
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
