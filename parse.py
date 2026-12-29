from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
from pathlib import Path
from typing import Any

CONTRACT_ID_KEYS = ("contract_id", "contractId", "ticker", "symbol", "id", "market_id", "event_id")
TITLE_KEYS = ("title", "name", "question", "label", "subtitle", "contract_title")
YES_KEYS = ("yes_price", "yesPrice", "yes_bid", "yesBid", "yes_ask", "yesAsk", "implied_yes", "yes")
NO_KEYS = ("no_price", "noPrice", "no_bid", "noBid", "no_ask", "noAsk", "implied_no", "no")
VOL_KEYS = ("volume", "total_volume", "open_interest", "openInterest")

PRICE_LINE_RE = re.compile(
    r"(?P<title>.{3,90}?)\s+(?:Yes\s*)?(?P<yes>\d{1,2}(?:\.\d+)?¢|\$\d?\.\d{2})\s*(?:/\s*No\s*)?(?P<no>\d{1,2}(?:\.\d+)?¢|\$\d?\.\d{2})?",
    re.IGNORECASE,
)


def init_target_table(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS parsed_contracts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_type TEXT NOT NULL,
            source_id INTEGER NOT NULL,
            captured_at TEXT NOT NULL,
            url TEXT NOT NULL,
            contract_key TEXT,
            title TEXT,
            yes_price REAL,
            no_price REAL,
            volume REAL,
            raw_snippet TEXT
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_parsed_ts ON parsed_contracts (captured_at, contract_key)"
    )
    conn.commit()


def to_prob(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        if f < 0:
            return None
        return f / 100.0 if f > 1.0 else f
    if isinstance(val, str):
        s = val.strip().replace(",", "")
        if s.endswith("¢"):
            try:
                return max(0.0, min(1.0, float(s[:-1]) / 100.0))
            except ValueError:
                return None
        if s.startswith("$"):
            try:
                return max(0.0, min(1.0, float(s[1:])))
            except ValueError:
                return None
        try:
            f = float(s)
            return f / 100.0 if f > 1.0 else f
        except ValueError:
            return None
    return None


def first_present(d: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def walk_json_contracts(node: Any, out: list[dict[str, Any]], depth: int = 0) -> None:
    if depth > 12:
        return
    if isinstance(node, list):
        for item in node:
            walk_json_contracts(item, out, depth + 1)
        return
    if not isinstance(node, dict):
        return

    yes_raw = first_present(node, YES_KEYS)
    no_raw = first_present(node, NO_KEYS)
    yes_p = to_prob(yes_raw)
    no_p = to_prob(no_raw)

    if yes_p is not None or no_p is not None:
        cid = first_present(node, CONTRACT_ID_KEYS)
        title = first_present(node, TITLE_KEYS)
        vol = first_present(node, VOL_KEYS)
        out.append(
            {
                "contract_key": str(cid) if cid is not None else None,
                "title": str(title) if title is not None else None,
                "yes_price": yes_p,
                "no_price": no_p if no_p is not None else (round(1.0 - yes_p, 6) if yes_p is not None else None),
                "volume": float(vol) if isinstance(vol, (int, float)) else None,
                "raw_snippet": json.dumps(node, separators=(",", ":"))[:1000],
            }
        )

    for v in node.values():
        if isinstance(v, (dict, list)):
            walk_json_contracts(v, out, depth + 1)


def parse_text_fallback(visible_text: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for line in visible_text.splitlines():
        line = " ".join(line.split())
        if len(line) < 8 or ("¢" not in line and "$" not in line):
            continue
        m = PRICE_LINE_RE.search(line)
        if not m:
            continue
        yes_p = to_prob(m.group("yes"))
        no_p = to_prob(m.group("no"))
        if yes_p is None:
            continue
        title = m.group("title").strip(" -|•:")
        rows.append(
            {
                "contract_key": None,
                "title": title[:160],
                "yes_price": yes_p,
                "no_price": no_p,
                "volume": None,
                "raw_snippet": line[:400],
            }
        )
    return rows


def run_parse(db_path: Path, out_jsonl: Path, include_text_fallback: bool) -> tuple[int, int]:
    conn = sqlite3.connect(db_path)
    init_target_table(conn)
    conn.execute("DELETE FROM parsed_contracts")

    inserted = 0

    # 1. JSON captures
    cap_cur = conn.execute("SELECT id, captured_at, url, payload_json FROM captures ORDER BY id")
    batch: list[tuple[Any, ...]] = []
    for cid, captured_at, url, payload_json in cap_cur:
        try:
            payload = json.loads(payload_json)
        except json.JSONDecodeError:
            continue
        found: list[dict[str, Any]] = []
        walk_json_contracts(payload, found)
        for item in found:
            batch.append(
                (
                    "json",
                    cid,
                    captured_at,
                    url,
                    item["contract_key"],
                    item["title"],
                    item["yes_price"],
                    item["no_price"],
                    item["volume"],
                    item["raw_snippet"],
                )
            )

    # 2. Optional DOM text fallback
    if include_text_fallback:
        snap_cur = conn.execute(
            "SELECT id, captured_at, page_url, visible_text FROM snapshots ORDER BY id"
        )
        for sid, captured_at, page_url, visible_text in snap_cur:
            for item in parse_text_fallback(visible_text or ""):
                batch.append(
                    (
                        "text",
                        sid,
                        captured_at,
                        page_url,
                        item["contract_key"],
                        item["title"],
                        item["yes_price"],
                        item["no_price"],
                        item["volume"],
                        item["raw_snippet"],
                    )
                )

    if batch:
        conn.executemany(
            """
            INSERT INTO parsed_contracts (
                source_type, source_id, captured_at, url, contract_key,
                title, yes_price, no_price, volume, raw_snippet
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            batch,
        )
        conn.commit()
        inserted = len(batch)

    # 3. Export normalized features JSONL
    out_jsonl.parent.mkdir(parents=True, exist_ok=True)
    exported = 0
    cur = conn.execute(
        """
        SELECT source_type, captured_at, url, contract_key, title, yes_price, no_price, volume
        FROM parsed_contracts
        WHERE yes_price IS NOT NULL
        ORDER BY captured_at, id
        """
    )
    with out_jsonl.open("w", encoding="utf-8") as f:
        for src_type, ts, url, ckey, title, yes_p, no_p, vol in cur:
            yes_f = float(yes_p)
            no_f = float(no_p) if no_p is not None else max(0.0, 1.0 - yes_f)
            implied_no = 1.0 - no_f
            mid = 0.5 * (yes_f + implied_no)
            spread = abs(1.0 - (yes_f + no_f))
            clipped = min(max(mid, 1e-4), 1.0 - 1e-4)
            rec = {
                "captured_at": ts,
                "venue": "robinhood_ui",
                "source_type": src_type,
                "url": url,
                "contract_key": ckey,
                "title": title,
                "yes_price": yes_f,
                "no_price": no_f,
                "overround_or_spread": spread,
                "mid_prob": mid,
                "logit_prob": math.log(clipped / (1.0 - clipped)),
                "volume": vol,
            }
            f.write(json.dumps(rec) + "\n")
            exported += 1

    conn.close()
    return inserted, exported


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=Path("data/robinhood_ui.sqlite"))
    parser.add_argument("--out", type=Path, default=Path("data/robinhood_parsed.jsonl"))
    parser.add_argument("--no-text-fallback", action="store_true")
    args = parser.parse_args()

    inserted, exported = run_parse(args.db, args.out, not args.no_text_fallback)
    print(f"parsed_rows={inserted} exported_jsonl={exported} out={args.out}")


if __name__ == "__main__":
    main()
