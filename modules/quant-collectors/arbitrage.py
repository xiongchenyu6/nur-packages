"""Cross-Venue Options Arbitrage & Dual-Investment (双币赢) Pricing Discrepancy Engine.

Detects two classes of cross-market opportunities:
  1. Vanilla Option vs Vanilla Option (same underlying, 08:00 UTC expiry, strike, type):
     - Pure locked arbitrage: Sell Venue A's bid (net of taker fee) > Buy Venue B's ask (net of
       taker fee + worst-case exercise-fee differential).
     - Best-execution yield routing: Even when bid < ask across venues, selling a CSP or Covered
       Call on the highest-bidding venue often yields +3% to +25% extra annualized APR over the
       weakest venue for the exact same risk!
  2. Dual Investment (双币赢) vs Vanilla Options:
     - Computes the implied option price & implied volatility embedded in a Dual-Investment APR.
     - Measures the hidden 'haircut' (yield shaved off by the Dual-Investment desk vs selling
       the identical vanilla option directly on Deribit/OKX/Bybit/Binance/Gate).
     - Flags true hedged arbitrage when a promotional Dual-Investment APR exceeds the cheapest
       vanilla option ask + fees (Subscribe Dual + Buy Protective Put/Call → locked risk-free APR!).
"""

from __future__ import annotations

from dataclasses import dataclass

from bsm import dual_hedged_arb_apy, dual_implied_option_price, implied_vol
from venues import DualProduct, OptionQuote


@dataclass(frozen=True)
class CrossOptionSpread:
    contract_key: tuple[str, str, int, str]
    dte: float
    spot: float
    sell_venue: str
    buy_venue: str
    sell_bid_usd: float
    buy_ask_usd: float
    net_sell_usd: float
    net_buy_usd: float
    raw_edge_usd: float
    net_edge_usd: float         # after both taker fees + exercise-fee diff
    net_edge_apy: float         # net_edge_usd annualized on collateral (strike or spot)
    sell_iv: float | None
    buy_iv: float | None
    best_exec_apy_gain: float   # extra APR selling on best venue vs worst venue with a bid
    worst_sell_venue: str
    venue_count: int


@dataclass(frozen=True)
class DualParityComparison:
    dual: DualProduct
    spot: float
    dual_implied_usd: float
    dual_implied_iv: float | None
    best_sell_venue: str
    best_sell_net_usd: float
    best_sell_net_apy: float
    best_sell_iv: float | None
    haircut_apy: float          # positive = Dual pays LESS than vanilla option; negative = Dual subsidizes!
    iv_discount: float | None   # vol points shaved by Dual desk (best_sell_iv - dual_implied_iv)
    best_hedge_venue: str | None
    best_hedge_ask_usd: float
    hedged_locked_apy: float    # > 0 means risk-free locked arbitrage (Dual + Long Protective Option)!


def scan_cross_option_spreads(
    quotes: list[OptionQuote],
    min_dte: float = 0.25,
    max_dte: float = 120.0,
    r_usdt: float = 0.0,
    q_coin: float = 0.0,
) -> list[CrossOptionSpread]:
    """Compare identical option contracts quoted across >= 2 exchanges."""
    grouped: dict[tuple[str, str, int, str], list[OptionQuote]] = {}
    for q in quotes:
        if min_dte <= q.dte <= max_dte:
            grouped.setdefault(q.contract_key, []).append(q)

    results: list[CrossOptionSpread] = []
    for key, group in grouped.items():
        # Deduplicate to best quote per venue if needed
        by_venue: dict[str, OptionQuote] = {}
        for q in group:
            if q.venue not in by_venue or q.net_sell_usd > by_venue[q.venue].net_sell_usd:
                by_venue[q.venue] = q
        if len(by_venue) < 2:
            continue

        sellers = [q for q in by_venue.values() if q.bid_usd > 0.0]
        buyers = [q for q in by_venue.values() if q.ask_usd > 0.0]
        if not sellers or not buyers:
            continue

        best_sell = max(sellers, key=lambda q: q.net_sell_usd)
        worst_sell = min(sellers, key=lambda q: q.net_sell_usd)
        # Prefer a different venue for cross-exchange buy; fall back if only 1 ask exists
        cross_buyers = [q for q in buyers if q.venue != best_sell.venue] or buyers
        best_buy = min(cross_buyers, key=lambda q: q.net_buy_usd)

        raw_edge = best_sell.bid_usd - best_buy.ask_usd
        # If exercised at expiry, both legs are ITM simultaneously; if their settlement fees
        # differ slightly or one is cash vs coin-margined, deduct conservative 1-side exercise fee diff
        ex_diff = abs(best_sell.exercise_fee_usd - best_buy.exercise_fee_usd)
        net_edge = best_sell.net_sell_usd - best_buy.net_buy_usd - ex_diff
        collateral = best_sell.strike if best_sell.option_type == "put" else best_sell.spot
        t_yr = max(best_sell.t_years, 1e-6)
        net_edge_apy = (net_edge / collateral) / t_yr if collateral > 0 else 0.0

        gain_apy = (
            best_sell.net_dual_equivalent_apy(r_usdt=r_usdt, q_coin=q_coin)
            - worst_sell.net_dual_equivalent_apy(r_usdt=r_usdt, q_coin=q_coin)
        )

        results.append(CrossOptionSpread(
            contract_key=key,
            dte=best_sell.dte,
            spot=best_sell.spot,
            sell_venue=best_sell.venue,
            buy_venue=best_buy.venue,
            sell_bid_usd=best_sell.bid_usd,
            buy_ask_usd=best_buy.ask_usd,
            net_sell_usd=best_sell.net_sell_usd,
            net_buy_usd=best_buy.net_buy_usd,
            raw_edge_usd=raw_edge,
            net_edge_usd=net_edge,
            net_edge_apy=net_edge_apy,
            sell_iv=best_sell.bid_iv,
            buy_iv=best_buy.ask_iv,
            best_exec_apy_gain=gain_apy,
            worst_sell_venue=worst_sell.venue,
            venue_count=len(by_venue),
        ))

    # Sort true net arbitrage first, then largest best-execution yield spread
    results.sort(key=lambda x: (x.net_edge_usd > 0, x.net_edge_usd, x.best_exec_apy_gain), reverse=True)
    return results


def compare_dual_vs_options(
    duals: list[DualProduct],
    quotes: list[OptionQuote],
    r_usdt: float = 0.0,
    q_coin: float = 0.0,
) -> list[DualParityComparison]:
    """Match Dual-Investment products against exact same-expiry same-strike vanilla options."""
    by_key: dict[tuple[str, str, int, str], list[OptionQuote]] = {}
    spots = [q.spot for q in quotes if q.spot > 0.0]
    median_spot = sorted(spots)[len(spots) // 2] if spots else 0.0
    for q in quotes:
        by_key.setdefault(q.contract_key, []).append(q)

    comparisons: list[DualParityComparison] = []
    for d in duals:
        matched = by_key.get(d.contract_key, [])
        if not matched:
            continue
        sellers = [q for q in matched if q.bid_usd > 0.0]
        buyers = [q for q in matched if q.ask_usd > 0.0]
        if not sellers:
            continue

        best_sell = max(sellers, key=lambda q: q.net_sell_usd)
        best_buy = min(buyers, key=lambda q: q.net_buy_usd) if buyers else None
        spot = best_sell.spot or median_spot
        t_yr = d.t_years
        if spot <= 0.0 or t_yr <= 0.0:
            continue
        # Skip stale ITM Dual products (Buy-Low requires strike <= spot; Sell-High strike >= spot)
        if d.side == "put" and d.strike > spot * 1.001:
            continue
        if d.side == "call" and d.strike < spot * 0.999:
            continue

        dual_usd = dual_implied_option_price(
            d.apy, spot, d.strike, t_yr, d.side,
            r_usdt=r_usdt, q_coin=q_coin, period_yield=d.period_yield,
        )
        dual_iv = implied_vol(dual_usd, spot, d.strike, t_yr, d.side, r=r_usdt, q=q_coin)
        opt_apy = best_sell.net_dual_equivalent_apy(r_usdt=r_usdt, q_coin=q_coin)
        haircut = opt_apy - d.effective_apy
        iv_disc = (best_sell.bid_iv - dual_iv) if (best_sell.bid_iv is not None and dual_iv is not None) else None

        if best_buy is not None:
            locked_apy = dual_hedged_arb_apy(
                dual_apy=d.apy,
                hedge_ask_usd=best_buy.ask_usd,
                hedge_fee_usd=best_buy.buy_taker_fee_usd,
                exercise_fee_usd=best_buy.exercise_fee_usd,
                spot=spot,
                strike=d.strike,
                t_years=t_yr,
                side=d.side,
                period_yield=d.period_yield,
            )
            hedge_venue = best_buy.venue
            hedge_ask = best_buy.ask_usd
        else:
            locked_apy = -1.0
            hedge_venue = None
            hedge_ask = 0.0

        comparisons.append(DualParityComparison(
            dual=d,
            spot=spot,
            dual_implied_usd=dual_usd,
            dual_implied_iv=dual_iv,
            best_sell_venue=best_sell.venue,
            best_sell_net_usd=best_sell.net_sell_usd,
            best_sell_net_apy=opt_apy,
            best_sell_iv=best_sell.bid_iv,
            haircut_apy=haircut,
            iv_discount=iv_disc,
            best_hedge_venue=hedge_venue,
            best_hedge_ask_usd=hedge_ask,
            hedged_locked_apy=locked_apy,
        ))

    # Sort hedged arbitrage opportunities first (locked_apy > 0), then most negative haircut
    # (Dual overpaying), or largest best-execution savings
    comparisons.sort(key=lambda c: (c.hedged_locked_apy > 0, c.hedged_locked_apy, -c.haircut_apy), reverse=True)
    return comparisons
