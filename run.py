#!/usr/bin/env python3
"""Kiploks bridge for OctoBot: read backtest export, build payload, POST to /api/integration/results (source=octobot)."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path

_script_dir = Path(__file__).resolve().parent
if str(_script_dir) not in sys.path:
    sys.path.insert(0, str(_script_dir))

try:
    from reader import collect_run, collect_from_metadata
    from payload import build_payload, build_payload_multi
except Exception as e:
    print(f"[run] Failed to load reader/payload: {e}", file=sys.stderr)
    sys.exit(1)

__version__ = "1.0.0"


def get_script_dir() -> Path:
    return _script_dir


def _display_path(path: Path) -> str:
    """Return a short path for terminal: relative to CWD, then home, else absolute."""
    try:
        path = path.resolve()
        cwd = Path(os.getcwd()).resolve()
        if path.is_relative_to(cwd):
            return str(path.relative_to(cwd))
        home = Path.home()
        if path.is_relative_to(home):
            return str(Path("~") / path.relative_to(home))
    except (ValueError, OSError):
        pass
    return str(path)


def load_config() -> dict:
    config_path = get_script_dir() / "kiploks.json"
    if not config_path.is_file():
        return {}
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def resolve_backtesting_path(config: dict) -> Path | None:
    """
    Resolve backtesting_path to an absolute Path.
    Relative paths are resolved from the current working directory (run the script from OctoBot root).
    Supports ~ for home.
    """
    path_str = (config.get("backtesting_path") or "").strip()
    if not path_str:
        return None
    path = Path(path_str).expanduser()
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    else:
        path = path.resolve()
    path_str_res = str(path)
    if any(part in path_str_res for part in ("/etc/", "/sys/", "/proc/")):
        print("[run] Suspicious backtesting_path rejected", file=sys.stderr)
        return None
    return path if path.exists() else None


def resolve_runs(config: dict, base_path: Path | None = None) -> list[dict]:
    """Resolve backtesting_path to list of run dicts (single run or multiple from metadata). Uses base_path when given to avoid double resolve."""
    base = base_path if base_path is not None else resolve_backtesting_path(config)
    if base is None:
        return []
    if base.is_dir():
        if (base / "run_data.json").is_file():
            coll = collect_run(base)
            if coll:
                return [coll]
        meta_file = base / "metadata.json"
        if meta_file.is_file():
            runs_info = collect_from_metadata(base)
            # Apply one limit only: wfaPeriods (first N windows) takes priority over top_n (last N pairs).
            wfa_periods = config.get("wfaPeriods")
            n_windows = 0
            if wfa_periods is not None:
                try:
                    n_windows = int(wfa_periods)
                except (TypeError, ValueError):
                    pass
            if n_windows > 0:
                cap = n_windows * 2
                runs_info = runs_info[:cap]
                if len(runs_info) % 2 != 0:
                    runs_info = runs_info[:-1]
            else:
                top_n = int(config.get("top_n") or 3)
                max_runs = (top_n * 2) if top_n > 0 else len(runs_info)
                runs_info = runs_info[-max_runs:]
            collected = []
            for run_id, run_path in runs_info:
                c = collect_run(run_path)
                if c:
                    c["_run_id"] = run_id
                    collected.append(c)
            return collected
    return []


def _load_uploaded_manifest() -> set[str]:
    path = get_script_dir() / "uploaded.json"
    if not path.is_file():
        return set()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        lst = data.get("uploaded") if isinstance(data, dict) else data
        return set(lst) if isinstance(lst, list) else set()
    except (json.JSONDecodeError, OSError):
        return set()


try:
    import fcntl
except ImportError:
    fcntl = None  # Windows: no advisory lock; concurrent runs may race


def _save_uploaded_manifest(append_signatures: list[str]) -> None:
    path = get_script_dir() / "uploaded.json"
    lock_path = path.with_name("uploaded.json.lock")

    def _do_save() -> None:
        existing = _load_uploaded_manifest()
        existing.update(append_signatures)
        tmp = path.with_suffix(".tmp")
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"uploaded": sorted(existing)}, f, indent=2)
            try:
                os.replace(tmp, path)
            except OSError:
                shutil.move(str(tmp), str(path))
        except OSError:
            tmp.unlink(missing_ok=True)

    if fcntl:
        try:
            with open(lock_path, "w") as lf:
                fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
                _do_save()
                # Closing lf releases the lock; no explicit LOCK_UN needed.
        except OSError:
            _do_save()
    else:
        _do_save()


_SIG_SEP = "\x01"

def _upload_signature(base_path: Path | None, runs: list[dict]) -> str:
    """Build a unique signature. base_path must be the directory runs were collected from (use <no-path> when None). Caller should ensure runs is non-empty (main exits before this when runs=[])."""
    path_str = str(base_path.resolve()) if base_path else "<no-path>"
    if len(runs) <= 1:
        ts = (runs[0].get("metadata") or {}).get("end_time") or 0 if runs else 0
        return path_str + _SIG_SEP + "single" + _SIG_SEP + f"ts={ts}"
    ids = [str(r.get("_run_id", "")) for r in runs if r.get("_run_id") is not None]
    last_ts = max((r.get("metadata") or {}).get("end_time") or 0 for r in runs)
    return path_str + _SIG_SEP + ",".join(sorted(ids)) + _SIG_SEP + f"ts={last_ts}"


def normalize_api_url(api_url: str) -> str:
    s = (api_url or "").strip()
    if not s:
        return "https://kiploks.com"
    lower = s.lower()
    if lower.startswith("https://") or lower.startswith("http://"):
        return s.rstrip("/")
    if "://" in s:
        print("[run] Unsupported URL scheme, using https://kiploks.com", file=sys.stderr)
        return "https://kiploks.com"
    return ("https://" + s).rstrip("/")


def post_to_kiploks(api_url: str, api_token: str, payload: dict) -> tuple[bool, str, list[str]]:
    import time
    import urllib.request
    import urllib.error

    base = normalize_api_url(api_url)
    url = base + "/api/integration/results"
    body = json.dumps({"results": [payload], "source": "octobot"}).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_token}",
        },
    )
    last_error: str | None = None
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=120) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                urls = data.get("analyzeUrls") or data.get("analyze_urls") or []
                return True, "OK", urls if isinstance(urls, list) else []
        except urllib.error.HTTPError as e:
            if e.code == 429:
                return False, "Rate limit (429). Please wait and retry.", []
            try:
                err_body = e.read().decode("utf-8")
                err_data = json.loads(err_body)
                msg = err_data.get("message") or err_body
            except Exception:
                msg = str(e)
            return False, msg, []
        except Exception as e:
            last_error = f"Connection error: {type(e).__name__}"
            if attempt < 2:
                time.sleep(3)
            else:
                return False, last_error, []
    return False, last_error or "Unknown", []


def _fmt_pct(decimal_val: float | None, signed: bool = False) -> str:
    if decimal_val is None:
        return "-"
    pct = float(decimal_val) * 100
    if signed and pct > 0:
        return f"+{pct:.1f}%"
    if signed and pct < 0:
        return f"{pct:.1f}%"
    return f"{pct:.1f}%"


def _validate_payload(payload: dict) -> tuple[bool, str | None]:
    """Minimal validation; returns (True, None) or (False, error_message)."""
    if not payload:
        return False, "Payload is empty"
    oos = payload.get("oos_trades")
    if not (isinstance(oos, list) and len(oos) > 0):
        return False, "Backend requires non-empty oos_trades"
    params = payload.get("parameters") or {}
    if not params.get("strategy"):
        return False, "Missing parameters.strategy"
    bt = payload.get("backtestResult") or {}
    cfg = bt.get("config") or {}
    if not (cfg.get("symbol") or "").strip():
        return False, "Missing backtestResult.config.symbol"
    wfa = payload.get("walkForwardAnalysis") or {}
    periods = wfa.get("periods") or []
    for i, p in enumerate(periods):
        if p.get("optimizationReturn") is None or p.get("validationReturn") is None:
            return False, f"Missing optimizationReturn/validationReturn in walkForwardAnalysis.periods[{i}]"
    return True, None


def _print_header() -> None:
    print(file=sys.stderr)
    print("Kiploks Integration Bridge (OctoBot) v" + __version__, file=sys.stderr)
    print("-----------------------------------------", file=sys.stderr)
    print(file=sys.stderr)


def _print_result_block(item: dict) -> None:
    bt = item.get("backtestResult") or {}
    cfg = bt.get("config") or {}
    res = bt.get("results") or {}
    symbol = (cfg.get("symbol") or "").strip() or "-"
    timeframe = (cfg.get("timeframe") or "").strip() or "-"
    date_from = (cfg.get("startDate") or "")[:10] or "?"
    date_to = (cfg.get("endDate") or "")[:10] or "?"
    total_trades = res.get("totalTrades")
    if total_trades is None and isinstance(bt.get("trades"), list):
        total_trades = len(bt["trades"])
    total_trades = int(total_trades) if total_trades is not None else 0
    total_return = res.get("totalReturn")
    max_dd = res.get("maxDrawdown")
    win_rate = res.get("winRate")
    pf = res.get("profitFactor")
    sharpe = res.get("sharpeRatio")

    print(f"[OK] Backtest loaded: {symbol} | {timeframe} | {date_from} -> {date_to}", file=sys.stderr)
    if max_dd is not None and isinstance(max_dd, (int, float)):
        dd_pct = float(max_dd) * 100
        dd_str = f"-{dd_pct:.1f}%" if dd_pct > 0 else f"{dd_pct:.1f}%"
    else:
        dd_str = "-"
    print(
        f"    Trades: {total_trades} | Return: {_fmt_pct(total_return, signed=True)} | DD: {dd_str}",
        file=sys.stderr,
    )
    pf_str = f"{float(pf):.2f}" if pf is not None else "-"
    sharpe_str = f"{float(sharpe):.2f}" if sharpe is not None else "-"
    print(f"    WinRate: {_fmt_pct(win_rate)} | PF: {pf_str} | Sharpe: {sharpe_str}", file=sys.stderr)
    print(file=sys.stderr)

    equity_curve = bt.get("equityCurve") or []
    n_pts = len(equity_curve) if isinstance(equity_curve, list) else 0
    if n_pts > 0:
        print(f"[OK] Equity curve: reconstructed ({n_pts} pts)", file=sys.stderr)
    else:
        print("[OK] Equity curve: not available", file=sys.stderr)
    print(file=sys.stderr)

    wfa = item.get("walkForwardAnalysis") or {}
    periods = wfa.get("periods") or []
    pt_windows = (wfa.get("performanceTransfer") or {}).get("windows") or []
    if periods:
        print(f"[OK] Walk-Forward detected: {len(periods)} window(s)", file=sys.stderr)
        if pt_windows:
            print(f"    Performance Transfer: {len(pt_windows)} window(s) (IS/OOS equity curves)", file=sys.stderr)
        for i, p in enumerate(periods[:10]):
            opt_ret = p.get("optimizationReturn")
            val_ret = p.get("validationReturn")
            opt_s = _fmt_pct(opt_ret, signed=True) if opt_ret is not None else "-"
            val_s = _fmt_pct(val_ret, signed=True) if val_ret is not None else "-"
            print(f"    W{i+1}  opt {opt_s:>7} | val {val_s:>7}", file=sys.stderr)
        if len(periods) > 10:
            print("    ...", file=sys.stderr)
    else:
        print("[OK] Walk-Forward: single period (one run)", file=sys.stderr)
    print(file=sys.stderr)

    print("[OK] Data Quality: available after upload (Kiploks Cloud)", file=sys.stderr)
    print(file=sys.stderr)


def _print_advanced_block(
    has_token: bool,
    upload_ok: bool,
    urls: list[str],
    upload_error: str | None,
) -> None:
    sep = "-----------------------------------------"
    print("ADVANCED ANALYSIS (Kiploks Cloud)", file=sys.stderr)
    print(sep, file=sys.stderr)
    print("DQG verdict, WFE, retention/decay,", file=sys.stderr)
    print("PSI, overfitting probability,", file=sys.stderr)
    print("final deployment grade", file=sys.stderr)
    print(file=sys.stderr)
    if not has_token:
        print("[ 🔑 API key required ]", file=sys.stderr)
        print("Advanced metrics (DQG Verdict, Robustness Score, WFE, OOS Retention, PSI, Net Edge, Data Drift & Integrity Issues, etc.)", file=sys.stderr)
        print("Get your key: https://kiploks.com/api-keys", file=sys.stderr)
    elif not upload_ok:
        print(f"Upload failed: {upload_error}", file=sys.stderr)
        if upload_error and "401" in upload_error:
            print("Invalid or expired API token.", file=sys.stderr)
    else:
        print("Open the analyze link(s) below to see full analysis.", file=sys.stderr)
        for u in urls:
            print(u, file=sys.stderr)
    print(file=sys.stderr)
    sys.stderr.flush()


def main() -> int:
    _print_header()
    print("Loading...", file=sys.stderr)
    config = load_config()
    if not config:
        print("kiploks.json not found or invalid. Copy kiploks.json.example and set backtesting_path.", file=sys.stderr)
        return 1

    backtesting_path = config.get("backtesting_path") or ""
    if not backtesting_path.strip():
        print("Set backtesting_path in kiploks.json to OctoBot backtesting folder or backtesting_N.", file=sys.stderr)
        return 1

    print("Scanning backtesting folder...", file=sys.stderr)
    base_path = resolve_backtesting_path(config)
    runs = resolve_runs(config, base_path)
    if not runs:
        print("No run data found at backtesting_path. Ensure run_data.json and exchange/trades exist.", file=sys.stderr)
        return 1

    skip_uploaded = config.get("skip_already_uploaded", True)
    uploaded_set = _load_uploaded_manifest() if skip_uploaded else set()
    signature = _upload_signature(base_path, runs)

    primary_run_index = None
    primary_run_id = config.get("primary_run_id")
    if primary_run_id is not None and isinstance(primary_run_id, str) and primary_run_id.strip():
        pid = str(primary_run_id).strip()
        for i, r in enumerate(runs):
            if str(r.get("_run_id", "")) == pid:
                primary_run_index = i
                print(f"[run] Primary run for main analysis: {pid} (index {i})", file=sys.stderr)
                break
        if primary_run_index is None:
            print(f"[run] primary_run_id={pid} not found in runs; using last run as primary.", file=sys.stderr)

    if len(runs) > 1:
        payload = build_payload_multi(runs, primary_run_index=primary_run_index)
    else:
        payload = build_payload(runs[0])

    if payload is None:
        print("Failed to build payload (no run data).", file=sys.stderr)
        return 1

    valid, err = _validate_payload(payload)
    if not valid:
        print(f"Payload validation failed: {err}", file=sys.stderr)
        return 1

    _print_result_block(payload)

    export_path = get_script_dir() / "export_octobot_result.json"
    try:
        with open(export_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        print(f"Exported payload to {_display_path(export_path)}", file=sys.stderr)
        print(file=sys.stderr)
    except OSError:
        pass

    api_token = (config.get("api_token") or "").strip()
    api_url = normalize_api_url(config.get("api_url") or "")
    if not api_token:
        _print_advanced_block(has_token=False, upload_ok=False, urls=[], upload_error=None)
        return 0

    if skip_uploaded and signature in uploaded_set:
        print("Skipping upload: this run set is already in uploaded.json (skip_already_uploaded=true).", file=sys.stderr)
        _print_advanced_block(has_token=True, upload_ok=True, urls=[], upload_error=None)
        return 0

    print("[run] Uploading to Kiploks...", file=sys.stderr)
    sys.stderr.flush()
    ok, msg, urls = post_to_kiploks(api_url, api_token, payload)
    if not ok:
        _print_advanced_block(has_token=True, upload_ok=False, urls=[], upload_error=msg)
        return 1
    if skip_uploaded and signature:
        _save_uploaded_manifest([signature])
    _print_advanced_block(has_token=True, upload_ok=True, urls=urls, upload_error=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
