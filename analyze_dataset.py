"""
Dataset Analyzer (logs/signals/*.json)

Purpose:
  - Turn accumulated signals into a measurable dataset
  - Produce quick, local (no-LLM) reports: funnel, score buckets, strategies, EV in R

Usage (PowerShell):
  $env:PYTHONIOENCODING='utf-8'
  python analyze_dataset.py

Notes:
  - Outcome is taken from logs (WIN/LOSS/CANCELLED)
  - EV is computed from pnl_rr (already written by update_outcome)
"""

from __future__ import annotations

import csv
import json
import os
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Optional, Tuple


LOG_DIR = "logs"
SIGNALS_DIR = os.path.join(LOG_DIR, "signals")
OUT_CSV = os.path.join(LOG_DIR, "system", "dataset_trades.csv")
OUT_JSON = os.path.join(LOG_DIR, "system", "dataset_summary.json")


def _safe_float(v: Any) -> Optional[float]:
    try:
        if v is None:
            return None
        return float(v)
    except Exception:
        return None


def _safe_int(v: Any) -> Optional[int]:
    try:
        if v is None:
            return None
        return int(v)
    except Exception:
        return None


def _load_json(path: str) -> Any:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _iter_signal_files() -> Iterable[str]:
    if not os.path.exists(SIGNALS_DIR):
        return []
    for name in os.listdir(SIGNALS_DIR):
        if name.endswith(".json"):
            yield os.path.join(SIGNALS_DIR, name)


def _parse_ts_utc(ts: str) -> Optional[datetime]:
    # Format: "YYYY-MM-DD HH:MM:SS UTC"
    try:
        if not ts:
            return None
        if ts.endswith(" UTC"):
            ts = ts[:-4]
        dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
        return dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


@dataclass
class TradeRow:
    timestamp: str
    symbol: str
    signal: str
    strategy: str
    score: Optional[float]
    rr: Optional[float]
    entry: Optional[float]
    sl: Optional[float]
    tp: Optional[float]
    sent_to_telegram: Optional[bool]
    position_mode: Optional[str]  # LIVE/PAPER/None
    outcome: Optional[str]        # WIN/LOSS/CANCELLED/None
    pnl_rr: Optional[float]       # realized PnL in R units (from logger)
    pre_score: Optional[float]
    hard_block: bool
    fear_greed_value: Optional[int]
    fear_greed_label: Optional[str]
    btc_dominance: Optional[float]
    mstruct_1w: Optional[str]
    mstruct_1d: Optional[str]
    mstruct_4h: Optional[str]
    mstruct_1h: Optional[str]
    mstruct_15m: Optional[str]


def _to_trade_row(s: Dict[str, Any]) -> TradeRow:
    fg = s.get("fear_greed") or {}
    ms = s.get("market_structures") or {}
    breakdown = s.get("score_breakdown") or {}
    hard_block = "HARD_BLOCK" in breakdown

    return TradeRow(
        timestamp=str(s.get("timestamp") or ""),
        symbol=str(s.get("symbol") or ""),
        signal=str(s.get("signal") or ""),
        strategy=str(s.get("strategy") or ""),
        score=_safe_float(s.get("score")),
        rr=_safe_float(s.get("rr")),
        entry=_safe_float(s.get("entry")),
        sl=_safe_float(s.get("sl")),
        tp=_safe_float(s.get("tp")),
        sent_to_telegram=(None if s.get("sent_to_telegram") is None else bool(s.get("sent_to_telegram"))),
        position_mode=(s.get("position_mode") or None),
        outcome=(s.get("outcome") or None),
        pnl_rr=_safe_float(s.get("pnl_rr")),
        pre_score=_safe_float(s.get("pre_score")),
        hard_block=hard_block,
        fear_greed_value=_safe_int(fg.get("value")),
        fear_greed_label=(fg.get("label") if isinstance(fg, dict) else None),
        btc_dominance=_safe_float(s.get("btc_dominance")),
        mstruct_1w=(ms.get("1w") if isinstance(ms, dict) else None),
        mstruct_1d=(ms.get("1d") if isinstance(ms, dict) else None),
        mstruct_4h=(ms.get("4h") if isinstance(ms, dict) else None),
        mstruct_1h=(ms.get("1h") if isinstance(ms, dict) else None),
        mstruct_15m=(ms.get("15m") if isinstance(ms, dict) else None),
    )


def load_all_rows() -> Tuple[int, List[TradeRow]]:
    total_rows = 0
    trades: List[TradeRow] = []

    for path in _iter_signal_files():
        try:
            data = _load_json(path)
        except Exception:
            continue
        if not isinstance(data, list):
            continue
        total_rows += len(data)
        for s in data:
            if not isinstance(s, dict):
                continue
            sig = s.get("signal")
            if sig in ("LONG", "SHORT"):
                trades.append(_to_trade_row(s))

    # chronological
    trades.sort(key=lambda t: t.timestamp)
    return total_rows, trades


def _bucket_score(score: Optional[float]) -> str:
    if score is None:
        return "NA"
    s = float(score)
    if s < 40:
        return "<40"
    if s < 50:
        return "40-49"
    if s < 58:
        return "50-57"
    if s < 66:
        return "58-65"
    if s < 76:
        return "66-75"
    return "76+"


def _mean(xs: List[float]) -> float:
    return round(statistics.mean(xs), 4) if xs else 0.0


def _median(xs: List[float]) -> float:
    return round(statistics.median(xs), 4) if xs else 0.0


def _pct(n: int, d: int) -> float:
    return round((n / d * 100.0), 2) if d else 0.0


def summarize(trades: List[TradeRow]) -> Dict[str, Any]:
    completed = [t for t in trades if t.outcome in ("WIN", "LOSS")]
    wins = [t for t in completed if t.outcome == "WIN"]
    losses = [t for t in completed if t.outcome == "LOSS"]

    # EV in R units (pnl_rr is already normalized by risk)
    pnl_rs = [t.pnl_rr for t in completed if isinstance(t.pnl_rr, (int, float))]
    ev_r = _mean([float(x) for x in pnl_rs]) if pnl_rs else 0.0

    by_bucket: Dict[str, Dict[str, Any]] = {}
    for t in trades:
        b = _bucket_score(t.score)
        by_bucket.setdefault(b, {"n": 0, "completed": 0, "wins": 0, "ev_r": 0.0, "pnl_rs": []})
        by_bucket[b]["n"] += 1
        if t.outcome in ("WIN", "LOSS"):
            by_bucket[b]["completed"] += 1
            if t.outcome == "WIN":
                by_bucket[b]["wins"] += 1
            if isinstance(t.pnl_rr, (int, float)):
                by_bucket[b]["pnl_rs"].append(float(t.pnl_rr))

    for b, v in by_bucket.items():
        v["winrate"] = _pct(v["wins"], v["completed"])
        v["ev_r"] = _mean(v["pnl_rs"])
        v["median_r"] = _median(v["pnl_rs"])
        del v["pnl_rs"]

    by_strategy: Dict[str, Dict[str, Any]] = {}
    for t in trades:
        s = t.strategy or "UNKNOWN"
        by_strategy.setdefault(s, {"n": 0, "completed": 0, "wins": 0, "ev_r": 0.0, "pnl_rs": []})
        by_strategy[s]["n"] += 1
        if t.outcome in ("WIN", "LOSS"):
            by_strategy[s]["completed"] += 1
            if t.outcome == "WIN":
                by_strategy[s]["wins"] += 1
            if isinstance(t.pnl_rr, (int, float)):
                by_strategy[s]["pnl_rs"].append(float(t.pnl_rr))

    for s, v in by_strategy.items():
        v["winrate"] = _pct(v["wins"], v["completed"])
        v["ev_r"] = _mean(v["pnl_rs"])
        v["median_r"] = _median(v["pnl_rs"])
        del v["pnl_rs"]

    # funnel
    sent_true = sum(1 for t in trades if t.sent_to_telegram is True)
    sent_false = sum(1 for t in trades if t.sent_to_telegram is False)
    sent_na = sum(1 for t in trades if t.sent_to_telegram is None)
    mode_live = sum(1 for t in trades if (t.position_mode or "").upper() == "LIVE")
    mode_paper = sum(1 for t in trades if (t.position_mode or "").upper() == "PAPER")
    hard_block = sum(1 for t in trades if t.hard_block)

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "trades_total": len(trades),
        "completed": len(completed),
        "wins": len(wins),
        "losses": len(losses),
        "winrate": _pct(len(wins), len(completed)),
        "ev_r": ev_r,
        "median_r": _median([float(x) for x in pnl_rs]) if pnl_rs else 0.0,
        "sent_to_telegram": {"true": sent_true, "false": sent_false, "na": sent_na},
        "position_mode": {"LIVE": mode_live, "PAPER": mode_paper, "na": len(trades) - mode_live - mode_paper},
        "hard_block_count": hard_block,
        "by_score_bucket": dict(sorted(by_bucket.items(), key=lambda kv: kv[0])),
        "by_strategy": dict(sorted(by_strategy.items(), key=lambda kv: (-kv[1]["completed"], -kv[1]["n"], kv[0]))),
    }


def write_csv(trades: List[TradeRow]) -> None:
    os.makedirs(os.path.dirname(OUT_CSV), exist_ok=True)
    with open(OUT_CSV, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow([
            "timestamp", "symbol", "signal", "strategy",
            "score", "rr", "entry", "sl", "tp",
            "sent_to_telegram", "position_mode",
            "outcome", "pnl_rr", "pre_score", "hard_block",
            "fear_greed_value", "fear_greed_label", "btc_dominance",
            "mstruct_1w", "mstruct_1d", "mstruct_4h", "mstruct_1h", "mstruct_15m",
        ])
        for t in trades:
            w.writerow([
                t.timestamp, t.symbol, t.signal, t.strategy,
                t.score, t.rr, t.entry, t.sl, t.tp,
                t.sent_to_telegram, t.position_mode,
                t.outcome, t.pnl_rr, t.pre_score, t.hard_block,
                t.fear_greed_value, t.fear_greed_label, t.btc_dominance,
                t.mstruct_1w, t.mstruct_1d, t.mstruct_4h, t.mstruct_1h, t.mstruct_15m,
            ])


def print_report(total_rows: int, trades: List[TradeRow], summary: Dict[str, Any]) -> None:
    print("=== DATASET REPORT ===")
    print(f"Total log rows: {total_rows}")
    print(f"Trades (LONG/SHORT): {summary['trades_total']}")
    print(f"Completed (WIN/LOSS): {summary['completed']}  |  Winrate: {summary['winrate']}%")
    print(f"EV (R): {summary['ev_r']}  |  Median R: {summary['median_r']}")
    print(f"Sent to Telegram: {summary['sent_to_telegram']}")
    print(f"Position modes: {summary['position_mode']}")
    print(f"Hard-blocked (score_breakdown has HARD_BLOCK): {summary['hard_block_count']}")
    print()

    print("Score buckets:")
    for b, v in summary["by_score_bucket"].items():
        print(
            f"  {b:6}  n={v['n']:4}  completed={v['completed']:4}  "
            f"wr={v['winrate']:6}%  ev_r={v['ev_r']:7}  med_r={v['median_r']:7}"
        )
    print()

    print("Strategies (sorted by completed desc):")
    for strat, v in list(summary["by_strategy"].items())[:15]:
        print(
            f"  {strat:18}  n={v['n']:4}  completed={v['completed']:4}  "
            f"wr={v['winrate']:6}%  ev_r={v['ev_r']:7}  med_r={v['median_r']:7}"
        )
    print()

    # recent window (last 7d) quick look
    cutoff = datetime.now(timezone.utc) - timedelta(days=7)
    recent = [t for t in trades if (_parse_ts_utc(t.timestamp) or datetime(1970,1,1,tzinfo=timezone.utc)) >= cutoff]
    recent_completed = [t for t in recent if t.outcome in ("WIN", "LOSS")]
    recent_wins = sum(1 for t in recent_completed if t.outcome == "WIN")
    recent_pnl = [t.pnl_rr for t in recent_completed if isinstance(t.pnl_rr, (int, float))]
    print("Recent (7d):")
    print(f"  trades={len(recent)} completed={len(recent_completed)} winrate={_pct(recent_wins, len(recent_completed))}% ev_r={_mean([float(x) for x in recent_pnl]) if recent_pnl else 0.0}")


def main() -> int:
    total_rows, trades = load_all_rows()
    summary = summarize(trades)

    # Persist artifacts
    os.makedirs(os.path.dirname(OUT_JSON), exist_ok=True)
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    write_csv(trades)

    print_report(total_rows, trades, summary)
    print()
    print(f"Wrote CSV:  {OUT_CSV}")
    print(f"Wrote JSON: {OUT_JSON}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

