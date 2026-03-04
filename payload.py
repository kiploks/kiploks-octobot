"""Build Kiploks payload from OctoBot run data: backtestResult, WFA, oos_trades."""
from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from typing import Any

from trade_mapping import (
    fills_to_round_trips,
    round_trips_to_oos_trades,
    round_trips_to_kiploks_trades,
)


def _ts_to_iso(ts: int | float) -> str:
    """Unix ts (sec or ms): treat as ms if > 1e11."""
    try:
        sec = int(ts) // 1000 if ts > 1e11 else int(ts)
        return datetime.fromtimestamp(sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError):
        return "1970-01-01T00:00:00Z"


def _equity_series_to_curve(equity_series: list[tuple[int, float]]) -> list[dict[str, Any]]:
    return [{"date": _ts_to_iso(t), "value": v} for t, v in equity_series]


def _max_drawdown_from_equity_series(equity_series: list[tuple[int, float]]) -> float | None:
    """Peak-to-trough max drawdown; returns positive decimal (e.g. 0.15 = 15%)."""
    if len(equity_series) < 2:
        return None
    peak = equity_series[0][1]
    max_dd = 0.0
    for _t, v in equity_series:
        if peak <= 0:
            continue
        if v > peak:
            peak = v
        dd = (peak - v) / peak
        if dd > max_dd:
            max_dd = dd
    return round(max_dd, 6) if max_dd > 0 else None


def symbol_normalize(s: str) -> str:
    """Normalize pair to BASEQUOTE; if multiple slashes use first two parts (e.g. BTC/USDT/EXTRA -> BTCUSDT)."""
    raw = (s or "").strip()
    if not raw:
        print("[payload] Symbol empty, using BTCUSDT", file=sys.stderr)
        return "BTCUSDT"
    parts = [p.strip() for p in raw.replace(" ", "").split("/") if p.strip()]
    if len(parts) >= 2:
        return (parts[0] + parts[1]).upper()
    result = raw.replace("/", "").upper() or "BTCUSDT"
    if result == "BTCUSDT" and raw:
        print("[payload] Symbol not recognized, using BTCUSDT", file=sys.stderr)
    return result


def _periods_per_year_from_timeframe(tf: str) -> float | None:
    """Periods per year for OctoBot/CCXT timeframes: s, m, h, d, w, M/mo, y."""
    raw = (tf or "").strip()
    if not raw:
        return None
    if len(raw) >= 2 and raw[-1] == "M":  # uppercase M = month (before lower() so "1m" stays minute)
        try:
            mult = float(raw[:-1]) or 1
        except ValueError:
            return None
        return 12.0 / mult
    s = raw.lower()
    if not raw[-1].isalpha():
        return None
    if s.endswith("mo"):
        try:
            mult = float(raw[:-2]) or 1
        except ValueError:
            return None
        return 12.0 / mult
    try:
        mult = float(raw[:-1]) or 1
    except ValueError:
        return None
    if s.endswith("s"):
        return (365.25 * 24 * 3600) / mult
    if s.endswith("m"):
        return (365.25 * 24 * 60) / mult
    if s.endswith("h"):
        return (365.25 * 24) / mult
    if s.endswith("d"):
        return 365.25 / mult
    if s.endswith("w"):
        return 365.25 / 7.0 / mult
    if s.endswith("y"):
        return 1.0 / mult
    return None


def compute_sharpe_from_equity(
    equity_series: list[tuple[int, float]],
    timeframe: str | None = None,
) -> float | None:
    """Annualized Sharpe from equity curve. Prefer timeframe from metadata when given."""
    if len(equity_series) < 2:
        return None
    returns: list[float] = []
    for i in range(1, len(equity_series)):
        prev_v = equity_series[i - 1][1]
        curr_v = equity_series[i][1]
        if prev_v > 0:
            returns.append((curr_v - prev_v) / prev_v)
    if not returns:
        return None
    n = len(returns)
    mean_r = sum(returns) / n
    denom = n - 1 if n > 1 else 1
    variance = sum((r - mean_r) ** 2 for r in returns) / denom
    std_r = (variance ** 0.5) if variance > 0 else 0.0
    if std_r <= 0:
        return None
    periods_per_year = _periods_per_year_from_timeframe(timeframe) if timeframe else None
    if periods_per_year is None or periods_per_year <= 0:
        t0, t1 = equity_series[0][0], equity_series[-1][0]
        span_sec = max(1, t1 - t0)
        avg_interval_sec = span_sec / (len(equity_series) - 1)
        periods_per_year = (365.25 * 24 * 3600) / avg_interval_sec
    sharpe = (mean_r / std_r) * (periods_per_year ** 0.5)
    return round(sharpe, 4)


def compute_profit_factor(round_trips: list[dict[str, Any]]) -> float | None:
    """Gross profit / gross loss; 0.0 when no wins, 999.0 when no losses (convention)."""
    wins = sum(rt["pnl"] for rt in round_trips if rt.get("pnl", 0) > 0)
    losses = sum(-rt["pnl"] for rt in round_trips if rt.get("pnl", 0) < 0)
    if losses <= 0:
        return 999.0 if wins > 0 else 1.0
    if wins <= 0:
        return 0.0
    return round(wins / losses, 4)


def fee_from_fills_average(fills: list[dict[str, Any]]) -> float:
    """Average fee ratio (fee_cost/cost) over all fills."""
    if not fills:
        return 0.001
    ratios: list[float] = []
    for f in fills:
        cost = float(f.get("cost") or 0)
        fee = f.get("fee")
        if isinstance(fee, dict) and "cost" in fee:
            fee_cost = float(fee["cost"])
            if cost > 0 and fee_cost >= 0:
                ratios.append(fee_cost / cost)
    if not ratios:
        print("[payload] No fee data in fills, using 0.001", file=sys.stderr)
        return 0.001
    return round(sum(ratios) / len(ratios), 6)


def initial_balance_from_metadata(meta: dict[str, Any]) -> float:
    """Start portfolio total in reference currency."""
    start = meta.get("start portfolio")
    if isinstance(start, str) and start.strip():
        try:
            normalized = start.replace("'", '"')
            d = json.loads(normalized)
            if isinstance(d, dict):
                for v in d.values():
                    if isinstance(v, dict) and "total" in v:
                        return float(v["total"])
        except (json.JSONDecodeError, TypeError, ValueError):
            try:
                import ast
                d = ast.literal_eval(start)
                if isinstance(d, dict):
                    for v in d.values():
                        if isinstance(v, dict) and "total" in v:
                            return float(v["total"])
            except (ValueError, SyntaxError):
                pass
    if isinstance(start, dict):
        for v in start.values():
            if isinstance(v, dict) and "total" in v:
                return float(v["total"])
    print("[payload] Could not parse start portfolio, using 1000.0", file=sys.stderr)
    return 1000.0


def build_payload(collect: dict[str, Any]) -> dict[str, Any]:
    """One Kiploks payload from a single run (one WFA period).
    Expects collect to contain: metadata, parameters, trades_list.
    Optional: equity_series, ref_market, exchange."""
    meta = collect["metadata"]
    params = collect["parameters"]
    fills = collect["trades_list"]
    equity_series = collect.get("equity_series") or []

    round_trips = fills_to_round_trips(fills)
    oos_trades = round_trips_to_oos_trades(round_trips)
    ref_market_raw = collect.get("ref_market") or meta.get("ref_market")
    ref_market = ref_market_raw if isinstance(ref_market_raw, str) else None
    kiploks_trades = round_trips_to_kiploks_trades(round_trips, ref_market=ref_market)

    symbols = meta.get("symbols") or []
    symbol_raw = symbols[0] if symbols else "BTC/USDC"
    symbol = symbol_normalize(symbol_raw)
    time_frames = meta.get("time frames") or ["1m"]
    timeframe = time_frames[0] if time_frames else "1m"
    start_time = meta.get("start_time")
    end_time = meta.get("end_time")
    start_date = _ts_to_iso(start_time) if start_time is not None else ""
    end_date = _ts_to_iso(end_time) if end_time is not None else ""
    initial_balance = initial_balance_from_metadata(meta)
    fee = fee_from_fills_average(fills)

    pct_gains = meta.get("% gains")
    if pct_gains is not None:
        total_return = float(pct_gains) / 100.0
    else:
        total_return = meta.get("gains", 0)
        if isinstance(total_return, (int, float)) and abs(total_return) > 1:
            total_return = total_return / 100.0
        else:
            total_return = float(total_return or 0)

    pct_wr = meta.get("% win rate")
    win_rate = float(pct_wr) / 100.0 if pct_wr is not None else (len([r for r in round_trips if r.get("pnl", 0) > 0]) / len(round_trips) if round_trips else 0)
    total_trades = len(round_trips) if round_trips else int(meta.get("trades") or 0)
    pct_dd = meta.get("% draw down")
    max_drawdown = (
        _max_drawdown_from_equity_series(equity_series)
        if (equity_series and len(equity_series) >= 2)
        else (float(pct_dd) / 100.0 if pct_dd is not None else None)
    )

    equity_curve = [{"date": _ts_to_iso(t), "value": v} for t, v in equity_series]
    sharpe = compute_sharpe_from_equity(equity_series, timeframe=timeframe)
    pf = compute_profit_factor(round_trips)

    results: dict[str, Any] = {
        "totalReturn": total_return,
        "winRate": win_rate,
        "totalTrades": total_trades,
        "maxDrawdown": max_drawdown,
    }
    if sharpe is not None:
        results["sharpeRatio"] = sharpe
    if pf is not None:
        results["profitFactor"] = pf

    backtest_result = {
        "config": {
            "symbol": symbol,
            "timeframe": timeframe,
            "startDate": start_date,
            "endDate": end_date,
            "initialBalance": initial_balance,
            "exchange": (collect.get("exchange") or "binance").lower(),
            "fee": fee,
        },
        "results": results,
        "trades": kiploks_trades,
        "equityCurve": equity_curve if equity_curve else None,
    }

    walk_forward = {
        "periods": [
            {
                "optimizationReturn": total_return,
                "validationReturn": total_return,
            }
        ]
    }

    payload: dict[str, Any] = {
        "parameters": {**params, "strategy": params.get("strategy") or "OctoBot"},
        "backtestResult": backtest_result,
        "walkForwardAnalysis": walk_forward,
        "oos_trades": oos_trades,
        "score": total_return,
    }
    return payload


def _return_from_run(r: dict[str, Any]) -> float:
    """Decimal return from run metadata."""
    meta = r.get("metadata") or {}
    pct_gains = meta.get("% gains")
    if pct_gains is not None:
        return float(pct_gains) / 100.0
    ret = float(meta.get("gains") or 0)
    if abs(ret) > 1:
        ret = ret / 100.0
    return ret


def _parameters_with_numeric_coerced(params: dict[str, Any] | None) -> dict[str, Any]:
    """Parameters with numeric strings coerced to float."""
    if not params or not isinstance(params, dict):
        return {}
    out: dict[str, Any] = {}
    for k, v in params.items():
        if k == "strategy":
            out[k] = v
            continue
        if isinstance(v, (int, float)) and (v == v):
            out[k] = float(v) if isinstance(v, int) else v
            continue
        if isinstance(v, str) and v.strip() != "":
            try:
                out[k] = float(v)
            except (ValueError, TypeError):
                out[k] = v
        else:
            out[k] = v
    return out


def _aggregate_oos_trades(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """All OOS trades from runs[1], runs[3], ... (each window's OOS half)."""
    if len(runs) % 2 != 0:
        print("[payload] Odd number of runs; last run excluded from OOS aggregation.", file=sys.stderr)
    out: list[dict[str, Any]] = []
    for i in range(0, len(runs) // 2):
        run_oos = runs[2 * i + 1]
        fills = run_oos.get("trades_list") or []
        rt = fills_to_round_trips(fills)
        out.extend(round_trips_to_oos_trades(rt))
    return out


def _multi_run_date_range(runs: list[dict[str, Any]]) -> tuple[str, str]:
    """First run start_date, last OOS run end_date (so odd run count does not use lone IS)."""
    first_meta = runs[0].get("metadata") or {}
    last_run_idx = max(0, (len(runs) // 2) * 2 - 1)
    last_meta = runs[last_run_idx].get("metadata") or {}
    start_ts = first_meta.get("start_time")
    end_ts = last_meta.get("end_time")
    return (
        _ts_to_iso(start_ts) if start_ts is not None else "",
        _ts_to_iso(end_ts) if end_ts is not None else "",
    )


def _composite_return(runs: list[dict[str, Any]]) -> float:
    """Geometric composite over OOS runs only: (1+r_oos1)*(1+r_oos2)*... - 1. Clamp factor to avoid zero."""
    prod = 1.0
    for i in range(0, len(runs) // 2):
        oos_ret = _return_from_run(runs[2 * i + 1])
        factor = max(1.0 + oos_ret, 1e-10)
        prod *= factor
    return prod - 1.0


def _concatenate_equity_curves(
    runs: list[dict[str, Any]],
    initial_balance: float,
) -> list[dict[str, Any]]:
    """Merge equity series with offset so each run continues from previous end balance."""
    all_pts: list[tuple[int, float]] = []
    running_balance = initial_balance
    for r in runs:
        series = r.get("equity_series") or []
        if not series:
            continue
        run_start = series[0][1]
        offset = running_balance - run_start
        for t, v in series:
            all_pts.append((t, v + offset))
        running_balance = series[-1][1] + offset
    all_pts.sort(key=lambda x: x[0])
    by_ts: dict[int, float] = {}
    for t, v in all_pts:
        by_ts[t] = v
    merged = sorted(by_ts.items(), key=lambda x: x[0])
    return _equity_series_to_curve(merged)


def build_payload_multi(
    runs: list[dict[str, Any]],
    primary_run_index: int | None = None,
) -> dict[str, Any] | None:
    """One payload from multiple runs. If primary_run_index is set, main analysis (backtestResult) uses that run; all runs still feed WFA/sensitivity."""
    if not runs:
        return None
    if len(runs) % 2 != 0:
        print("[payload] Warning: odd number of runs; last run (IS without OOS) ignored.", file=sys.stderr)
    idx = primary_run_index if isinstance(primary_run_index, int) and 0 <= primary_run_index < len(runs) else None
    primary_run = runs[idx] if idx is not None else runs[-1]
    primary = build_payload(primary_run)
    if len(runs) == 1:
        return primary

    all_oos_trades = _aggregate_oos_trades(runs)
    primary["oos_trades"] = all_oos_trades

    start_date, end_date = _multi_run_date_range(runs)
    br = primary["backtestResult"]
    br["config"]["startDate"] = start_date
    br["config"]["endDate"] = end_date

    if idx is not None:
        primary["score"] = br["results"].get("totalReturn")
        # sharpeRatio and profitFactor stay from primary run (main analysis = chosen run only).
    else:
        composite_ret = _composite_return(runs)
        initial_balance = initial_balance_from_metadata(runs[0].get("metadata") or {})
        equity_curve = _concatenate_equity_curves(runs, initial_balance)
        all_round_trips = []
        for r in runs:
            all_round_trips.extend(fills_to_round_trips(r.get("trades_list") or []))
        total_trades = len(all_round_trips)
        wins = sum(1 for rt in all_round_trips if rt.get("pnl", 0) > 0)
        win_rate = wins / total_trades if total_trades else 0.0
        br["results"]["totalReturn"] = composite_ret
        br["results"]["totalTrades"] = total_trades
        br["results"]["winRate"] = win_rate
        br["equityCurve"] = equity_curve if equity_curve else br.get("equityCurve")
        primary["score"] = composite_ret
        if equity_curve and len(equity_curve) >= 2:
            curve_series = []
            for pt in equity_curve:
                try:
                    dt = datetime.fromisoformat(pt["date"].replace("Z", "+00:00"))
                    curve_series.append((int(dt.timestamp()), float(pt["value"])))
                except (ValueError, KeyError, TypeError):
                    continue
            curve_series.sort(key=lambda x: x[0])
            full_dd = _max_drawdown_from_equity_series(curve_series)
            if full_dd is not None:
                br["results"]["maxDrawdown"] = full_dd
            timeframe = br["config"].get("timeframe")
            sharpe = compute_sharpe_from_equity(curve_series, timeframe=timeframe)
            if sharpe is not None:
                br["results"]["sharpeRatio"] = sharpe
            pf = compute_profit_factor(all_round_trips)
            if pf is not None:
                br["results"]["profitFactor"] = pf

    n_windows = len(runs) // 2
    dd_oos_list = [
        _max_drawdown_from_equity_series(runs[2 * i + 1].get("equity_series") or [])
        for i in range(n_windows)
    ]
    periods = []
    for i in range(n_windows):
        run_is = runs[2 * i]
        run_oos = runs[2 * i + 1]
        opt_ret = _return_from_run(run_is)
        val_ret = _return_from_run(run_oos)
        fills_is = run_is.get("trades_list") or []
        fills_oos = run_oos.get("trades_list") or []
        round_trips_is = fills_to_round_trips(fills_is)
        round_trips_oos = fills_to_round_trips(fills_oos)
        dd_oos = dd_oos_list[i]
        period: dict[str, Any] = {
            "optimizationReturn": opt_ret,
            "validationReturn": val_ret,
            "parameters": _parameters_with_numeric_coerced(run_is.get("parameters")),
            "oosTradesCount": len(round_trips_oos),
            "isTradesCount": len(round_trips_is),
        }
        if dd_oos is not None:
            period["validationMaxDD"] = dd_oos
        pf_is = compute_profit_factor(round_trips_is)
        pf_oos = compute_profit_factor(round_trips_oos)
        if pf_is is not None:
            period["isProfitFactor"] = pf_is
        if pf_oos is not None:
            period["oosProfitFactor"] = pf_oos
        periods.append(period)
    primary["walkForwardAnalysis"] = {"periods": periods}

    pt_windows: list[dict[str, Any]] = []
    for i in range(n_windows):
        run_is = runs[2 * i]
        run_oos = runs[2 * i + 1]
        meta_is = run_is.get("metadata") or {}
        meta_oos = run_oos.get("metadata") or {}
        is_curve = _equity_series_to_curve(run_is.get("equity_series") or [])
        oos_curve = _equity_series_to_curve(run_oos.get("equity_series") or [])
        dd_oos_win = dd_oos_list[i]
        win: dict[str, Any] = {
            "window": f"Period {i + 1}",
            "isEquityCurve": is_curve,
            "oosEquityCurve": oos_curve,
        }
        if dd_oos_win is not None:
            win["validationMaxDD"] = dd_oos_win
        start_is = meta_is.get("start_time")
        end_is = meta_is.get("end_time")
        start_oos = meta_oos.get("start_time")
        end_oos = meta_oos.get("end_time")
        if start_is is not None or end_is is not None:
            win["isPeriod"] = {
                "start": _ts_to_iso(start_is) if start_is is not None else "",
                "end": _ts_to_iso(end_is) if end_is is not None else "",
            }
        if start_oos is not None or end_oos is not None:
            win["oosPeriod"] = {
                "start": _ts_to_iso(start_oos) if start_oos is not None else "",
                "end": _ts_to_iso(end_oos) if end_oos is not None else "",
            }
        pt_windows.append(win)
    if pt_windows:
        primary["walkForwardAnalysis"]["performanceTransfer"] = {"windows": pt_windows}
    return primary
