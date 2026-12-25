"""Black-Scholes / Black-76 option math and Dual-Investment (双币赢) parity formulas.

All crypto vanilla options on Deribit, OKX, Bybit, Binance, and Gate are European-style
and settle at 08:00:00 UTC. Dual-Investment products are repackaged short cash-secured
puts (Buy-Low / 低买) or covered calls (Sell-High / 高卖) where principal + interest both
convert at the strike K if exercised.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

SQRT_2 = math.sqrt(2.0)
SQRT_2PI = math.sqrt(2.0 * math.pi)


def norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / SQRT_2))


def norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / SQRT_2PI


@dataclass(frozen=True)
class Greeks:
    price: float
    delta: float
    gamma: float
    vega: float          # per 1% (0.01) vol change
    theta_per_day: float
    exercise_prob: float  # risk-neutral P(ITM at expiry) = N(d2) or N(-d2)


def bsm_price(
    spot: float,
    strike: float,
    t_years: float,
    vol: float,
    option_type: str,
    r: float = 0.0,
    q: float = 0.0,
) -> float:
    """European option price in USD (spot/strike in USD, vol as decimal e.g. 0.55)."""
    opt = option_type.lower()
    if opt not in ("call", "put"):
        raise ValueError(f"option_type must be 'call' or 'put', got {option_type!r}")
    if t_years <= 0.0 or vol <= 0.0:
        intrinsic = (spot - strike) if opt == "call" else (strike - spot)
        return max(0.0, intrinsic)
    sqrt_t = math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (r - q + 0.5 * vol * vol) * t_years) / (vol * sqrt_t)
    d2 = d1 - vol * sqrt_t
    df_r = math.exp(-r * t_years)
    df_q = math.exp(-q * t_years)
    if opt == "call":
        return spot * df_q * norm_cdf(d1) - strike * df_r * norm_cdf(d2)
    return strike * df_r * norm_cdf(-d2) - spot * df_q * norm_cdf(-d1)


def bsm_greeks(
    spot: float,
    strike: float,
    t_years: float,
    vol: float,
    option_type: str,
    r: float = 0.0,
    q: float = 0.0,
) -> Greeks:
    opt = option_type.lower()
    price = bsm_price(spot, strike, t_years, vol, opt, r=r, q=q)
    if t_years <= 1e-9 or vol <= 1e-9:
        in_money = (spot > strike) if opt == "call" else (spot < strike)
        delta = (1.0 if in_money else 0.0) if opt == "call" else (-1.0 if in_money else 0.0)
        return Greeks(price=price, delta=delta, gamma=0.0, vega=0.0, theta_per_day=0.0,
                      exercise_prob=1.0 if in_money else 0.0)
    sqrt_t = math.sqrt(t_years)
    d1 = (math.log(spot / strike) + (r - q + 0.5 * vol * vol) * t_years) / (vol * sqrt_t)
    d2 = d1 - vol * sqrt_t
    df_r = math.exp(-r * t_years)
    df_q = math.exp(-q * t_years)
    pdf_d1 = norm_pdf(d1)
    gamma = df_q * pdf_d1 / (spot * vol * sqrt_t)
    vega = spot * df_q * pdf_d1 * sqrt_t * 0.01
    common_theta = -(spot * df_q * pdf_d1 * vol) / (2.0 * sqrt_t)
    if opt == "call":
        delta = df_q * norm_cdf(d1)
        theta_yr = common_theta - r * strike * df_r * norm_cdf(d2) + q * spot * df_q * norm_cdf(d1)
        ex_prob = norm_cdf(d2)
    else:
        delta = -df_q * norm_cdf(-d1)
        theta_yr = common_theta + r * strike * df_r * norm_cdf(-d2) - q * spot * df_q * norm_cdf(-d1)
        ex_prob = norm_cdf(-d2)
    return Greeks(
        price=price,
        delta=delta,
        gamma=gamma,
        vega=vega,
        theta_per_day=theta_yr / 365.0,
        exercise_prob=ex_prob,
    )


def implied_vol(
    target_price: float,
    spot: float,
    strike: float,
    t_years: float,
    option_type: str,
    r: float = 0.0,
    q: float = 0.0,
    lo: float = 0.01,
    hi: float = 5.0,
    tol: float = 1e-6,
) -> float | None:
    """Invert BSM option price → implied volatility (decimal, e.g. 0.52 = 52%).
    Returns None if target_price violates no-arbitrage bounds."""
    if t_years <= 0.0 or spot <= 0.0 or strike <= 0.0 or target_price <= 0.0:
        return None
    opt = option_type.lower()
    df_r = math.exp(-r * t_years)
    df_q = math.exp(-q * t_years)
    intrinsic = max(0.0, (spot * df_q - strike * df_r) if opt == "call" else (strike * df_r - spot * df_q))
    upper = spot * df_q if opt == "call" else strike * df_r
    if target_price <= intrinsic + 1e-9 or target_price >= upper - 1e-9:
        return None

    f_lo = bsm_price(spot, strike, t_years, lo, opt, r=r, q=q) - target_price
    f_hi = bsm_price(spot, strike, t_years, hi, opt, r=r, q=q) - target_price
    if f_lo > 0.0:
        return lo
    if f_hi < 0.0:
        return hi

    a, b = lo, hi
    mid = 0.5
    for _ in range(60):
        mid = max(a, min(b, mid))
        val = bsm_price(spot, strike, t_years, mid, opt, r=r, q=q)
        diff = val - target_price
        if abs(diff) <= tol:
            return mid
        if diff > 0.0:
            b = mid
        else:
            a = mid
        # Safeguarded Newton step when vega is non-degenerate; bisect otherwise.
        sqrt_t = math.sqrt(t_years)
        d1 = (math.log(spot / strike) + (r - q + 0.5 * mid * mid) * t_years) / (mid * sqrt_t)
        vega_raw = spot * df_q * norm_pdf(d1) * sqrt_t
        if vega_raw > 1e-8:
            cand = mid - diff / vega_raw
            mid = cand if a < cand < b else 0.5 * (a + b)
        else:
            mid = 0.5 * (a + b)
        if b - a <= 1e-7:
            return 0.5 * (a + b)
    return 0.5 * (a + b)


# ---------- Exact Dual-Investment (双币赢) ↔ Vanilla Option Parity ----------

def dual_implied_option_price(
    dual_apy: float,
    spot: float,
    strike: float,
    t_years: float,
    side: str,
    r_usdt: float = 0.0,
    q_coin: float = 0.0,
    period_yield: float | None = None,
) -> float:
    """Exact USD option premium embedded in a Dual-Investment quote (per 1 BTC strike unit).

    In Dual Investment, BOTH principal and accrued interest convert at strike K if exercised.
    Note: many Dual desks compute total period interest using integer holding days
    `max(1, floor(dte)) / 365` rather than exact continuous `t_years`, which inflates headline
    `apy_display` when e.g. 1.64 days are divided by 1 day! Pass `period_yield` when known.
    """
    if t_years <= 0.0 or dual_apy < 0.0:
        return 0.0
    s = side.lower()
    tot_yield = period_yield if period_yield is not None else (dual_apy * t_years)
    growth = 1.0 + tot_yield
    if s == "put":
        return max(0.0, strike * (math.exp(-r_usdt * t_years) - 1.0 / growth))
    if s == "call":
        return max(0.0, spot * (math.exp(-q_coin * t_years) - 1.0 / growth))
    raise ValueError(f"side must be 'put' or 'call', got {side!r}")


def option_equivalent_dual_apy(
    option_usd: float,
    spot: float,
    strike: float,
    t_years: float,
    side: str,
    r_usdt: float = 0.0,
    q_coin: float = 0.0,
) -> float:
    """Exact Dual-Investment annualized simple yield (decimal, e.g. 0.25 = 25% APR) replicated
    by selling 1 vanilla option (net of fees) and holding collateral at yield r_usdt / q_coin."""
    if t_years <= 0.0 or option_usd <= 0.0:
        return 0.0
    s = side.lower()
    if s == "put":
        denom = math.exp(-r_usdt * t_years) - option_usd / strike
    elif s == "call":
        denom = math.exp(-q_coin * t_years) - option_usd / spot
    else:
        raise ValueError(f"side must be 'put' or 'call', got {side!r}")
    if denom <= 1e-6:
        return 0.0
    return max(0.0, (1.0 / denom - 1.0) / t_years)


def dual_hedged_arb_apy(
    dual_apy: float,
    hedge_ask_usd: float,
    hedge_fee_usd: float,
    exercise_fee_usd: float,
    spot: float,
    strike: float,
    t_years: float,
    side: str,
    period_yield: float | None = None,
) -> float:
    """Locked annualized return (decimal) from subscribing Dual Investment + buying the matching
    protective vanilla option on an options exchange (worst-case assuming exercise fee applies).
    """
    if t_years <= 0.0:
        return -1.0
    s = side.lower()
    tot_yield = period_yield if period_yield is not None else (dual_apy * t_years)
    growth = 1.0 + tot_yield
    if s == "put":
        outlay = strike / growth + hedge_ask_usd + hedge_fee_usd
        terminal = strike - exercise_fee_usd
    elif s == "call":
        outlay = spot / growth + hedge_ask_usd + hedge_fee_usd
        terminal = spot - exercise_fee_usd
    else:
        raise ValueError(f"side must be 'put' or 'call', got {side!r}")
    if outlay <= 0.0:
        return -1.0
    return (terminal / outlay - 1.0) / t_years
