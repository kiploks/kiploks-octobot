"""Map OctoBot fills to round-trips (FIFO by symbol) and Kiploks oos_trades / backtestResult.trades."""
from __future__ import annotations

import sys
from datetime import datetime, timezone
from typing import Any


def _timestamp(fill: dict[str, Any]) -> int | float:
    t = fill.get("timestamp")
    if isinstance(t, (int, float)):
        return t / 1000 if t > 1e11 else t
    return 0


def _ts_to_iso(t: int | float) -> str:
    """Unix ts (sec or ms): treat as ms if > 1e11. Matches reader/payload boundary."""
    try:
        sec = int(t) // 1000 if t > 1e11 else int(t)
        return datetime.fromtimestamp(sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError):
        return "1970-01-01T00:00:00Z"


def _fee_cost(fill: dict[str, Any]) -> float:
    fee = fill.get("fee")
    if isinstance(fee, dict) and "cost" in fee:
        c = fee["cost"]
        return float(c) if isinstance(c, (int, float)) else 0.0
    return 0.0


def _aggregate_fills_by_order(fills: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group fills by (symbol, side, order_id); sum cost/fee/amount, min ts, volume-weighted price."""
    groups: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for i, f in enumerate(fills):
        symbol = (f.get("symbol") or "").strip()
        if not symbol:
            continue
        side = (f.get("side") or "").lower()
        if side not in ("buy", "sell"):
            continue
        order_id = f.get("order_id") or f.get("id") or f.get("order")
        key = (symbol, side, str(order_id) if order_id is not None else f"_fill_{i}")
        groups.setdefault(key, []).append(f)

    out: list[dict[str, Any]] = []
    for (_symbol, _side, _), group in groups.items():
        total_cost = sum(float(f.get("cost") or 0) for f in group)
        total_fee = sum(_fee_cost(f) for f in group)
        total_amount = sum(float(f.get("amount") or 0) for f in group)
        ts_min = min(_timestamp(f) for f in group)
        price = 0.0
        if total_amount > 0:
            price = total_cost / total_amount
        else:
            first_price = group[0].get("price")
            if isinstance(first_price, (int, float)):
                price = float(first_price)
        out.append({
            "symbol": _symbol,
            "side": _side,
            "cost": total_cost,
            "fee": total_fee,
            "ts": ts_min,
            "price": price,
            "amount": total_amount,
        })
    out.sort(key=lambda x: (x["ts"], 0 if x["side"] == "buy" else 1))
    return out


def fills_to_round_trips(fills: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate fills by order_id, then FIFO by symbol into round-trips. Supports partial closes."""
    if not fills:
        return []
    aggregated = _aggregate_fills_by_order(fills)
    buy_queue: dict[str, list[tuple[float, float, int | float, float, float]]] = {}
    round_trips: list[dict[str, Any]] = []
    unmatched_sells = 0

    for f in aggregated:
        symbol = f["symbol"]
        side = f["side"]
        cost = f["cost"]
        fee = f["fee"]
        ts = f["ts"]
        price = f["price"]
        amount = max(0.0, float(f.get("amount") or 0))

        if side == "buy":
            buy_amt = amount if amount > 0 else (cost / price if price > 0 else 1.0)
            buy_queue.setdefault(symbol, []).append((cost, fee, ts, price, buy_amt))
        elif side == "sell":
            queue = buy_queue.get(symbol)
            if not queue:
                unmatched_sells += 1
                continue
            sell_amount_left = amount if amount > 0 else (cost / price if price > 0 else 1.0)
            sell_cost_left = cost
            sell_fee_left = fee
            while sell_amount_left > 1e-12 and queue:
                buy_cost, buy_fee, open_ts, open_price, buy_amount = queue[0]
                if buy_amount <= 0:
                    queue.pop(0)
                    continue
                close_amt = min(sell_amount_left, buy_amount)
                ratio_buy = close_amt / buy_amount
                ratio_sell = close_amt / sell_amount_left if sell_amount_left > 0 else 0
                buy_cost_used = buy_cost * ratio_buy
                buy_fee_used = buy_fee * ratio_buy
                sell_proceeds_used = sell_cost_left * ratio_sell
                sell_fee_used = sell_fee_left * ratio_sell
                total_fees = buy_fee_used + sell_fee_used
                pnl = sell_proceeds_used - buy_cost_used - total_fees
                capital = buy_cost_used + buy_fee_used
                if capital <= 0:
                    net_return = 0.0
                else:
                    net_return = pnl / capital
                round_trips.append({
                    "open_ts": open_ts,
                    "close_ts": ts,
                    "symbol": symbol,
                    "buy_cost": buy_cost_used,
                    "sell_proceeds": sell_proceeds_used,
                    "fees": total_fees,
                    "pnl": pnl,
                    "net_return": net_return,
                    "open_price": open_price,
                    "close_price": price,
                })
                if close_amt >= buy_amount - 1e-12:
                    queue.pop(0)
                else:
                    queue[0] = (
                        buy_cost - buy_cost_used,
                        buy_fee - buy_fee_used,
                        open_ts,
                        open_price,
                        buy_amount - close_amt,
                    )
                sell_amount_left -= close_amt
                sell_cost_left -= sell_proceeds_used
                sell_fee_left -= sell_fee_used

    if unmatched_sells:
        print(f"[trade_mapping] {unmatched_sells} sell fill(s) had no matching buy (unmatched)", file=sys.stderr)
    unclosed = sum(len(q) for q in buy_queue.values())
    if unclosed:
        print(f"[trade_mapping] {unclosed} buy fill(s) unclosed at end of backtest (ignored)", file=sys.stderr)

    return round_trips


def round_trips_to_oos_trades(round_trips: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"net_return": rt["net_return"]} for rt in round_trips]


def _symbol_to_pair(symbol: str, ref_market: str | None = None) -> str:
    """Freqtrade pair format with slash. Prefer ref_market from OctoBot metadata when given."""
    s = (symbol or "").strip().upper()
    if not s:
        return "BTC/USDT"
    if ref_market:
        q = ref_market.strip().upper()
        if q and len(s) > len(q) and s.endswith(q):
            return f"{s[:-len(q)]}/{q}"
    for suffix in ("USDT", "USDC", "BUSD", "FDUSD", "DAI", "BTC", "ETH", "BNB", "EUR", "USD", "GBP"):
        if len(s) > len(suffix) and s.endswith(suffix):
            return f"{s[:-len(suffix)]}/{suffix}"
    return s


def round_trips_to_kiploks_trades(
    round_trips: list[dict[str, Any]],
    ref_market: str | None = None,
) -> list[dict[str, Any]]:
    """Round-trips to backtestResult.trades (Freqtrade-like: open_date, close_date, profit_abs, pair, rates, stake)."""
    out = []
    for rt in round_trips:
        open_ts = rt.get("open_ts") or 0
        close_ts = rt.get("close_ts") or 0
        pnl = rt.get("pnl", 0)
        buy_cost = float(rt.get("buy_cost") or 0)
        sell_proceeds = float(rt.get("sell_proceeds") or 0)
        symbol = rt.get("symbol") or ""
        open_price = float(rt.get("open_price") or 0)
        close_price = float(rt.get("close_price") or 0)

        open_rate = open_price if open_price > 0 else (buy_cost if buy_cost > 0 else 1)
        close_rate = close_price if close_price > 0 else (sell_proceeds if sell_proceeds > 0 else open_rate)
        stake_amount = buy_cost if buy_cost > 0 else 1.0

        out.append({
            "open_date": _ts_to_iso(open_ts),
            "close_date": _ts_to_iso(close_ts),
            "profit_abs": pnl,
            "symbol": symbol,
            "pair": _symbol_to_pair(symbol, ref_market),
            "open_rate": open_rate,
            "close_rate": close_rate,
            "stake_amount": stake_amount,
        })
    return out
