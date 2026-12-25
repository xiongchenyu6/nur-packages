"""Collects live 5-venue Options & Dual-Investment snapshots → quant.options_snapshots.

Runs every 15 min on oracle-arm-002 (`quant-options-collector.timer`). Keeping external
Deribit / OKX / Bybit / Binance / Gate fetches server-side preserves the web guardrail:
Cloudflare Workers and mainland browsers read only `api.options_snapshots` via PostgREST.

Env: TIMESCALE_URL (required), optional BINANCE_DCI_KEY/SECRET, OKX_DCI_KEY/SECRET/PASSPHRASE.
"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import psycopg2
import requests

_HERE = Path(__file__).resolve().parent
for _cand in (_HERE, _HERE.parent / "nautilus_options"):
    if _cand.exists() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))

from arbitrage import compare_dual_vs_options, scan_cross_option_spreads  # noqa: E402
from venues import DualProduct, OptionQuote, fetch_all_market_data  # noqa: E402

ASSETS = ("BTC", "ETH")

# Verified historical Deribit option-chain backtest benchmarks (nautilus_options/run_wheel_backtest.py,
# real Tardis first-of-month Deribit snapshots + Binance BTC/USDT 1d + Fear & Greed, net of fees).
VERIFIED_BACKTESTS = {
    "mature_5y": {
        "span": "2021-04 → 2026-05",
        "months": 62,
        "start_usd": 100000,
        "rows": [
            {"id": "wheel_4sleeve_opt", "cagr": 0.1306, "max_dd": -0.4544, "calmar": 0.29, "total_ret": 0.886, "final_usd": 188593},
            {"id": "wheel_4sleeve_dual25", "cagr": 0.1046, "max_dd": -0.4740, "calmar": 0.22, "total_ret": 0.672, "final_usd": 167222},
            {"id": "wheel_single_opt", "cagr": 0.1013, "max_dd": -0.5778, "calmar": 0.18, "total_ret": 0.647, "final_usd": 164651},
            {"id": "buy_hold", "cagr": 0.0405, "max_dd": -0.7508, "calmar": 0.05, "total_ret": 0.228, "final_usd": 122757},
            {"id": "naked_csp_cut", "cagr": 0.0357, "max_dd": -0.3199, "calmar": 0.11, "total_ret": 0.199, "final_usd": 119857},
        ],
        "assignments": 12,
        "call_exits": 11,
        "dual_haircut_drag_usd": 21371,
    },
    "full_7y": {
        "span": "2019-04 → 2026-05",
        "months": 86,
        "start_usd": 100000,
        "rows": [
            {"id": "buy_hold", "cagr": 0.4965, "max_dd": -0.7508, "calmar": 0.66, "total_ret": 16.980, "final_usd": 1798040},
            {"id": "wheel_4sleeve_opt", "cagr": 0.1777, "max_dd": -0.4559, "calmar": 0.39, "total_ret": 2.228, "final_usd": 322844},
            {"id": "wheel_single_opt", "cagr": 0.1691, "max_dd": -0.5778, "calmar": 0.29, "total_ret": 2.065, "final_usd": 306456},
            {"id": "wheel_4sleeve_dual25", "cagr": 0.1255, "max_dd": -0.4781, "calmar": 0.26, "total_ret": 1.333, "final_usd": 233324},
            {"id": "naked_csp_cut", "cagr": 0.0797, "max_dd": -0.3199, "calmar": 0.25, "total_ret": 0.732, "final_usd": 173195},
        ],
        "assignments": 16,
        "call_exits": 15,
        "dual_haircut_drag_usd": 89521,
    },
}


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc).isoformat(timespec='seconds')}] {msg}", flush=True)


def _fetch_regime(asset: str) -> tuple[int, float]:
    fng = 50
    dd_30d = 0.0
    try:
        r = requests.get("https://api.alternative.me/fng/?limit=1", timeout=8).json()
        fng = int(r["data"][0]["value"])
    except Exception:
        pass
    try:
        kl = requests.get(
            "https://api.binance.com/api/v3/klines",
            params={"symbol": f"{asset}USDT", "interval": "1d", "limit": 31},
            timeout=8,
        ).json()
        highs = [float(row[2]) for row in kl]
        close = float(kl[-1][4])
        if highs and max(highs) > 0:
            dd_30d = (close - max(highs)) / max(highs)
    except Exception:
        pass
    return fng, dd_30d


def _r4(v: float | None) -> float | None:
    return round(float(v), 4) if v is not None else None


def _r2(v: float | None) -> float | None:
    return round(float(v), 2) if v is not None else None


def _build_surface(quotes: list[OptionQuote], duals: list[DualProduct], spot: float) -> list[dict]:
    """Compact unified (expiry, strike, option_type) grid across all 5 venues + Dual Investment
    for interactive client-side 4-Sleeve Wheel and Dual-Quote calculations."""
    dual_map: dict[tuple[str, str, int, str], DualProduct] = {}
    for d in duals:
        prev = dual_map.get(d.contract_key)
        if prev is None or d.effective_apy > prev.effective_apy:
            dual_map[d.contract_key] = d

    grouped: dict[tuple[str, str, int, str], list[OptionQuote]] = {}
    for q in quotes:
        if 0.2 <= q.dte <= 60.0 and 0.65 * spot <= q.strike <= 1.45 * spot:
            grouped.setdefault(q.contract_key, []).append(q)

    surface: list[dict] = []
    for key, grp in grouped.items():
        sellers = [q for q in grp if q.bid_usd > 0.0]
        if not sellers:
            continue
        buyers = [q for q in grp if q.ask_usd > 0.0]
        best_sell = max(sellers, key=lambda q: q.net_sell_usd)
        worst_sell = min(sellers, key=lambda q: q.net_sell_usd)
        best_buy = min(buyers, key=lambda q: q.net_buy_usd) if buyers else None
        opt_apy = best_sell.net_dual_equivalent_apy()
        worst_apy = worst_sell.net_dual_equivalent_apy()
        d = dual_map.get(key)

        surface.append({
            "expiry": key[1],
            "dte": round(best_sell.dte, 3),
            "strike": float(key[2]),
            "option_type": key[3],
            "best_sell_venue": best_sell.venue,
            "symbol": best_sell.symbol,
            "bid_usd": _r2(best_sell.bid_usd),
            "net_sell_usd": _r2(best_sell.net_sell_usd),
            "net_sell_apy": _r4(opt_apy),
            "venue_spread_apy": _r4(opt_apy - worst_apy),
            "bid_iv": _r4(best_sell.bid_iv or best_sell.mark_iv),
            "delta": _r4(best_sell.delta),
            "best_buy_venue": best_buy.venue if best_buy else None,
            "ask_usd": _r2(best_buy.ask_usd) if best_buy else None,
            "buy_fee_usd": _r2(best_buy.buy_taker_fee_usd) if best_buy else None,
            "exercise_fee_usd": _r2(best_buy.exercise_fee_usd) if best_buy else _r2(best_sell.exercise_fee_usd),
            "ask_iv": _r4(best_buy.ask_iv) if best_buy else None,
            "venue_count": len({q.venue for q in grp}),
            "dual_venue": d.venue if d else None,
            "dual_display_apy": _r4(d.apy) if d else None,
            "dual_effective_apy": _r4(d.effective_apy) if d else None,
            "dual_accrual_days": d.accrual_days if d else None,
            "dual_haircut_apy": _r4(opt_apy - d.effective_apy) if d else None,
        })

    surface.sort(key=lambda r: (r["expiry"], r["option_type"], r["strike"]))
    return surface


def collect_asset(asset: str) -> dict | None:
    fng, dd_30d = _fetch_regime(asset)
    quotes, duals, errors = fetch_all_market_data(asset)
    if errors:
        log(f"{asset}: partial venue errors: {errors}")
    if not quotes:
        log(f"{asset}: 0 quotes fetched — skipping")
        return None

    spots = sorted(q.spot for q in quotes if q.spot > 0.0)
    spot = spots[len(spots) // 2]
    venue_counts: dict[str, int] = {}
    for q in quotes:
        venue_counts[q.venue] = venue_counts.get(q.venue, 0) + 1

    spreads = scan_cross_option_spreads(quotes, min_dte=0.2, max_dte=95.0)
    spread_rows = [
        {
            "expiry": s.contract_key[1],
            "strike": s.contract_key[2],
            "option_type": s.contract_key[3],
            "dte": round(s.dte, 2),
            "sell_venue": s.sell_venue,
            "buy_venue": s.buy_venue,
            "sell_bid_usd": _r2(s.sell_bid_usd),
            "buy_ask_usd": _r2(s.buy_ask_usd),
            "net_sell_usd": _r2(s.net_sell_usd),
            "net_buy_usd": _r2(s.net_buy_usd),
            "raw_edge_usd": _r2(s.raw_edge_usd),
            "net_edge_usd": _r2(s.net_edge_usd),
            "net_edge_apy": _r4(s.net_edge_apy),
            "sell_iv": _r4(s.sell_iv),
            "buy_iv": _r4(s.buy_iv),
            "best_exec_apy_gain": _r4(s.best_exec_apy_gain),
            "worst_sell_venue": s.worst_sell_venue,
            "venue_count": s.venue_count,
        }
        for s in spreads[:50]
    ]

    dual_cmps = compare_dual_vs_options(duals, quotes)
    pos_arbs = [c for c in dual_cmps if c.hedged_locked_apy > 0]
    haircut_sorted = sorted(
        [c for c in dual_cmps if c.hedged_locked_apy <= 0],
        key=lambda x: abs(x.haircut_apy),
        reverse=True,
    )
    dual_rows = [
        {
            "venue": c.dual.venue,
            "product_id": c.dual.product_id,
            "expiry": c.dual.expiry.strftime("%Y-%m-%d"),
            "strike": c.dual.strike,
            "side": c.dual.side,
            "dte": round(c.dual.dte, 2),
            "accrual_days": c.dual.accrual_days or round(c.dual.dte, 2),
            "display_apy": _r4(c.dual.apy),
            "effective_apy": _r4(c.dual.effective_apy),
            "dual_implied_usd": _r2(c.dual_implied_usd),
            "dual_implied_iv": _r4(c.dual_implied_iv),
            "best_sell_venue": c.best_sell_venue,
            "best_sell_net_usd": _r2(c.best_sell_net_usd),
            "best_sell_net_apy": _r4(c.best_sell_net_apy),
            "best_sell_iv": _r4(c.best_sell_iv),
            "haircut_apy": _r4(c.haircut_apy),
            "iv_discount": _r4(c.iv_discount),
            "best_hedge_venue": c.best_hedge_venue,
            "best_hedge_ask_usd": _r2(c.best_hedge_ask_usd),
            "hedged_locked_apy": _r4(c.hedged_locked_apy),
        }
        for c in (pos_arbs + haircut_sorted)[:60]
    ]

    surface = _build_surface(quotes, duals, spot)
    return {
        "asset": asset,
        "spot": round(spot, 2),
        "fng": fng,
        "drawdown_30d": round(dd_30d, 4),
        "quote_count": len(quotes),
        "dual_count": len(duals),
        "venue_counts": venue_counts,
        "cross_spreads": spread_rows,
        "dual_audits": dual_rows,
        "option_surface": surface,
        "backtest_summary": VERIFIED_BACKTESTS if asset == "BTC" else {},
    }


def main() -> int:
    dsn = os.environ.get("TIMESCALE_URL", "")
    if not dsn:
        print("TIMESCALE_URL required", file=sys.stderr)
        return 2
    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    stored = 0
    for asset in ASSETS:
        snap = collect_asset(asset)
        if not snap:
            continue
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO quant.options_snapshots
                     (asset, spot, fng, drawdown_30d, quote_count, dual_count,
                      venue_counts, cross_spreads, dual_audits, option_surface, backtest_summary, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, now())
                   ON CONFLICT (asset) DO UPDATE SET
                     spot = EXCLUDED.spot,
                     fng = EXCLUDED.fng,
                     drawdown_30d = EXCLUDED.drawdown_30d,
                     quote_count = EXCLUDED.quote_count,
                     dual_count = EXCLUDED.dual_count,
                     venue_counts = EXCLUDED.venue_counts,
                     cross_spreads = EXCLUDED.cross_spreads,
                     dual_audits = EXCLUDED.dual_audits,
                     option_surface = EXCLUDED.option_surface,
                     backtest_summary = EXCLUDED.backtest_summary,
                     updated_at = now()""",
                (
                    snap["asset"],
                    snap["spot"],
                    snap["fng"],
                    snap["drawdown_30d"],
                    snap["quote_count"],
                    snap["dual_count"],
                    json.dumps(snap["venue_counts"]),
                    json.dumps(snap["cross_spreads"]),
                    json.dumps(snap["dual_audits"]),
                    json.dumps(snap["option_surface"]),
                    json.dumps(snap["backtest_summary"]),
                ),
            )
        stored += 1
        log(
            f"{asset}: stored quotes={snap['quote_count']} duals={snap['dual_count']} "
            f"spreads={len(snap['cross_spreads'])} surface={len(snap['option_surface'])}"
        )
    conn.close()
    return 0 if stored else 1


if __name__ == "__main__":
    raise SystemExit(main())
