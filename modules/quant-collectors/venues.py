"""Unified live connectors for Vanilla Options and Dual-Investment (双币赢) across venues.

Public unauthenticated REST APIs (all settle at 08:00:00 UTC):
  - Deribit Options : GET https://www.deribit.com/api/v2/public/get_book_summary_by_currency
  - OKX Options     : GET https://www.okx.com/api/v5/market/tickers + /public/opt-summary
  - Bybit Options   : GET https://api.bybit.com/v5/market/tickers?category=option
  - Binance Options : GET https://eapi.binance.com/eapi/v1/{exchangeInfo,ticker,mark}
  - Gate Options    : GET https://api.gateio.ws/api/v4/options/tickers
  - Gate Dual (双币宝): GET https://api.gateio.ws/api/v4/earn/dual/investment_plan

Optional read-only authenticated Dual-Investment adapters (used automatically if env vars exist,
never able to place orders):
  - Binance Dual (双币投资): GET https://api.binance.com/sapi/v1/dci/product/list
                             Env: BINANCE_DCI_KEY + BINANCE_DCI_SECRET
  - OKX Dual (双币赢)      : GET https://www.okx.com/api/v5/finance/sfp/dcd/products
                             Env: OKX_DCI_KEY + OKX_DCI_SECRET + OKX_DCI_PASSPHRASE
  - Manual quotes          : e.g. 'htx:put:56000:2026-12-11:0.245' from any App UI
"""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import hmac
import re
import time
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timezone
import os

import requests

from bsm import bsm_greeks, implied_vol, option_equivalent_dual_apy

_HDRS = {"User-Agent": "Mozilla/5.0 (StarsLab Options Research)", "Accept": "application/json"}


@dataclass(frozen=True)
class FeeSchedule:
    taker_underlying_rate: float  # e.g. 0.0003 = 0.03% of underlying spot
    premium_cap_ratio: float      # e.g. 0.125 = capped at 12.5% of option premium
    exercise_rate: float          # settlement/delivery fee on ITM exercise (fraction of spot)

    def taker_fee_usd(self, spot: float, option_usd: float) -> float:
        if option_usd <= 0.0 or spot <= 0.0:
            return 0.0
        return min(self.taker_underlying_rate * spot, self.premium_cap_ratio * option_usd)

    def exercise_fee_usd(self, spot: float, option_usd: float) -> float:
        if option_usd <= 0.0 or spot <= 0.0:
            return 0.0
        return min(self.exercise_rate * spot, self.premium_cap_ratio * option_usd)


# Official published standard-tier option fee schedules across the 5 exchanges:
VENUE_FEES: dict[str, FeeSchedule] = {
    "deribit": FeeSchedule(0.0003, 0.125, 0.00015),
    "okx": FeeSchedule(0.0003, 0.070, 0.00015),
    "bybit": FeeSchedule(0.0002, 0.125, 0.00015),
    "binance": FeeSchedule(0.0003, 0.100, 0.00015),
    "gate": FeeSchedule(0.0003, 0.125, 0.00015),
}


@dataclass(frozen=True)
class OptionQuote:
    venue: str
    symbol: str
    underlying: str
    expiry: datetime        # UTC (08:00:00Z on standard crypto option venues)
    strike: float
    option_type: str        # 'put' | 'call'
    spot: float
    bid_usd: float
    ask_usd: float
    mark_usd: float
    bid_iv: float | None    # decimal (0.50 == 50% vol)
    ask_iv: float | None
    mark_iv: float | None
    delta: float | None
    open_interest: float
    now: datetime

    @property
    def contract_key(self) -> tuple[str, str, int, str]:
        return (self.underlying, self.expiry.strftime("%Y-%m-%d"), round(self.strike), self.option_type)

    @property
    def t_years(self) -> float:
        return max(0.0, (self.expiry - self.now).total_seconds() / (365.0 * 86400.0))

    @property
    def dte(self) -> float:
        return max(0.0, (self.expiry - self.now).total_seconds() / 86400.0)

    @property
    def fee_schedule(self) -> FeeSchedule:
        return VENUE_FEES.get(self.venue, VENUE_FEES["deribit"])

    @property
    def sell_taker_fee_usd(self) -> float:
        return self.fee_schedule.taker_fee_usd(self.spot, self.bid_usd)

    @property
    def buy_taker_fee_usd(self) -> float:
        return self.fee_schedule.taker_fee_usd(self.spot, self.ask_usd)

    @property
    def exercise_fee_usd(self) -> float:
        ref_px = max(self.bid_usd, self.ask_usd, self.mark_usd)
        return self.fee_schedule.exercise_fee_usd(self.spot, ref_px)

    @property
    def net_sell_usd(self) -> float:
        return max(0.0, self.bid_usd - self.sell_taker_fee_usd)

    @property
    def net_buy_usd(self) -> float:
        return (self.ask_usd + self.buy_taker_fee_usd) if self.ask_usd > 0.0 else 0.0

    def net_dual_equivalent_apy(self, r_usdt: float = 0.0, q_coin: float = 0.0) -> float:
        """Net Dual-Investment-equivalent annualized yield when selling this option at bid."""
        return option_equivalent_dual_apy(
            self.net_sell_usd, self.spot, self.strike, self.t_years, self.option_type,
            r_usdt=r_usdt, q_coin=q_coin,
        )


@dataclass(frozen=True)
class DualProduct:
    venue: str
    product_id: str
    underlying: str
    expiry: datetime        # UTC settlement timestamp
    strike: float
    side: str               # 'put' (Buy-Low / 低买) | 'call' (Sell-High / 高卖)
    invest_asset: str       # 'USDT' for put, 'BTC'/'ETH' for call
    apy: float              # headline display APY (decimal, e.g. 0.25 == 25.0%)
    min_amount: float
    now: datetime
    accrual_days: float | None = None  # integer holding days when desk pro-rates by floor(dte)

    @property
    def contract_key(self) -> tuple[str, str, int, str]:
        return (self.underlying, self.expiry.strftime("%Y-%m-%d"), round(self.strike), self.side)

    @property
    def t_years(self) -> float:
        return max(0.0, (self.expiry - self.now).total_seconds() / (365.0 * 86400.0))

    @property
    def dte(self) -> float:
        return max(0.0, (self.expiry - self.now).total_seconds() / 86400.0)

    @property
    def period_yield(self) -> float:
        days = self.accrual_days if self.accrual_days is not None else self.dte
        return max(0.0, self.apy * (days / 365.0))

    @property
    def effective_apy(self) -> float:
        """True annualized simple yield over actual capital lockup duration `t_years`."""
        return (self.period_yield / self.t_years) if self.t_years > 0.0 else 0.0


def _f(v) -> float:
    try:
        return float(v) if v not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


def _parse_ddmmmyy_8utc(s: str) -> datetime | None:
    """Parse '3DEC26' or '26MAR27' into 08:00:00 UTC."""
    try:
        return datetime.strptime(s.upper(), "%d%b%y").replace(hour=8, minute=0, second=0, tzinfo=timezone.utc)
    except ValueError:
        return None


def _parse_yymmdd_8utc(s: str) -> datetime | None:
    """Parse '261225' into 2026-12-25 08:00:00 UTC."""
    try:
        return datetime.strptime(s, "%y%m%d").replace(hour=8, minute=0, second=0, tzinfo=timezone.utc)
    except ValueError:
        return None


def _enrich_missing_iv_delta(
    spot: float, strike: float, t_years: float, opt_type: str,
    bid_usd: float, ask_usd: float, mark_usd: float,
    bid_iv: float | None, ask_iv: float | None, mark_iv: float | None, delta: float | None,
) -> tuple[float | None, float | None, float | None, float | None]:
    if t_years <= 0.0 or spot <= 0.0 or strike <= 0.0:
        return bid_iv, ask_iv, mark_iv, delta
    if bid_iv is None and bid_usd > 0.0:
        bid_iv = implied_vol(bid_usd, spot, strike, t_years, opt_type)
    if ask_iv is None and ask_usd > 0.0:
        ask_iv = implied_vol(ask_usd, spot, strike, t_years, opt_type)
    if mark_iv is None and mark_usd > 0.0:
        mark_iv = implied_vol(mark_usd, spot, strike, t_years, opt_type)
    iv_for_delta = mark_iv or bid_iv or ask_iv
    if delta is None and iv_for_delta and iv_for_delta > 0.0:
        delta = bsm_greeks(spot, strike, t_years, iv_for_delta, opt_type).delta
    return bid_iv, ask_iv, mark_iv, delta


# ---------- 1. Deribit Vanilla Options ----------

def fetch_deribit_options(underlying: str = "BTC", now: datetime | None = None) -> list[OptionQuote]:
    now = now or datetime.now(timezone.utc)
    s = requests.Session()
    s.headers.update(_HDRS)
    idx_name = f"{underlying.lower()}_usd"
    spot = _f(s.get("https://www.deribit.com/api/v2/public/get_index_price",
                    params={"index_name": idx_name}, timeout=12).json()["result"]["index_price"])
    rows = s.get("https://www.deribit.com/api/v2/public/get_book_summary_by_currency",
                 params={"currency": underlying.upper(), "kind": "option"}, timeout=15).json()["result"]
    out: list[OptionQuote] = []
    pat = re.compile(r"^([A-Z]+)-(\d{1,2}[A-Z]{3}\d{2})-(\d+(?:\.\d+)?)-([PC])$")
    for r in rows:
        name = r.get("instrument_name", "")
        m = pat.match(name)
        if not m:
            continue
        uly, exp_s, strike_s, pc = m.groups()
        exp = _parse_ddmmmyy_8utc(exp_s)
        if not exp or exp <= now:
            continue
        strike = float(strike_s)
        opt_type = "put" if pc == "P" else "call"
        bid_usd = _f(r.get("bid_price")) * spot
        ask_usd = _f(r.get("ask_price")) * spot
        mark_usd = _f(r.get("mark_price")) * spot
        m_iv = _f(r.get("mark_iv")) / 100.0 if r.get("mark_iv") else None
        t_yr = (exp - now).total_seconds() / (365.0 * 86400.0)
        b_iv, a_iv, m_iv, delta = _enrich_missing_iv_delta(
            spot, strike, t_yr, opt_type, bid_usd, ask_usd, mark_usd, None, None, m_iv, None
        )
        out.append(OptionQuote(
            venue="deribit", symbol=name, underlying=uly, expiry=exp, strike=strike,
            option_type=opt_type, spot=spot, bid_usd=bid_usd, ask_usd=ask_usd, mark_usd=mark_usd,
            bid_iv=b_iv, ask_iv=a_iv, mark_iv=m_iv, delta=delta,
            open_interest=_f(r.get("open_interest")), now=now,
        ))
    return out


# ---------- 2. OKX Vanilla Options ----------

def fetch_okx_options(underlying: str = "BTC", now: datetime | None = None) -> list[OptionQuote]:
    now = now or datetime.now(timezone.utc)
    s = requests.Session()
    s.headers.update(_HDRS)
    uly = f"{underlying.upper()}-USD"
    spot_resp = s.get("https://www.okx.com/api/v5/market/index-tickers",
                      params={"instId": uly}, timeout=10).json()
    spot = _f(spot_resp["data"][0]["idxPx"]) if spot_resp.get("data") else 0.0
    tickers = s.get("https://www.okx.com/api/v5/market/tickers",
                    params={"instType": "OPTION", "uly": uly}, timeout=15).json().get("data", [])
    summaries = s.get("https://www.okx.com/api/v5/public/opt-summary",
                      params={"uly": uly}, timeout=15).json().get("data", [])

    sum_by_key: dict[tuple[str, str, str], dict] = {}
    sum_pat = re.compile(r"^[A-Z]+-USD(?:_UM)?-(\d{6})-(\d+(?:\.\d+)?)-([PC])$")
    for sm in summaries:
        m = sum_pat.match(sm.get("instId", ""))
        if m:
            sum_by_key[m.groups()] = sm

    out: list[OptionQuote] = []
    t_pat = re.compile(r"^([A-Z]+)-USD-(\d{6})-(\d+(?:\.\d+)?)-([PC])$")
    for t in tickers:
        inst = t.get("instId", "")
        m = t_pat.match(inst)
        if not m:
            continue
        coin, ymd, strike_s, pc = m.groups()
        exp = _parse_yymmdd_8utc(ymd)
        if not exp or exp <= now:
            continue
        strike = float(strike_s)
        opt_type = "put" if pc == "P" else "call"
        sm = sum_by_key.get((ymd, strike_s, pc), {})
        ref_spot = spot or _f(sm.get("fwdPx"))
        if ref_spot <= 0.0:
            continue
        bid_usd = _f(t.get("bidPx")) * ref_spot
        ask_usd = _f(t.get("askPx")) * ref_spot
        mark_iv = _f(sm.get("markVol")) or None
        bid_iv = _f(sm.get("bidVol")) or None
        ask_iv = _f(sm.get("askVol")) or None
        delta = _f(sm.get("delta")) if sm.get("delta") not in (None, "") else None
        t_yr = (exp - now).total_seconds() / (365.0 * 86400.0)
        mark_usd = 0.5 * (bid_usd + ask_usd) if (bid_usd > 0 and ask_usd > 0) else max(bid_usd, ask_usd)
        bid_iv, ask_iv, mark_iv, delta = _enrich_missing_iv_delta(
            ref_spot, strike, t_yr, opt_type, bid_usd, ask_usd, mark_usd,
            bid_iv, ask_iv, mark_iv, delta,
        )
        out.append(OptionQuote(
            venue="okx", symbol=inst, underlying=coin, expiry=exp, strike=strike,
            option_type=opt_type, spot=ref_spot, bid_usd=bid_usd, ask_usd=ask_usd, mark_usd=mark_usd,
            bid_iv=bid_iv, ask_iv=ask_iv, mark_iv=mark_iv, delta=delta,
            open_interest=_f(t.get("vol24h")), now=now,
        ))
    return out


# ---------- 3. Bybit Vanilla Options ----------

def fetch_bybit_options(underlying: str = "BTC", now: datetime | None = None) -> list[OptionQuote]:
    now = now or datetime.now(timezone.utc)
    s = requests.Session()
    s.headers.update(_HDRS)
    rows = s.get("https://api.bybit.com/v5/market/tickers",
                 params={"category": "option", "baseCoin": underlying.upper()},
                 timeout=15).json().get("result", {}).get("list", [])
    out: list[OptionQuote] = []
    pat = re.compile(r"^([A-Z]+)-(\d{1,2}[A-Z]{3}\d{2})-(\d+(?:\.\d+)?)-([PC])(?:-USDT|-USDC)?$")
    for r in rows:
        sym = r.get("symbol", "")
        m = pat.match(sym)
        if not m:
            continue
        coin, exp_s, strike_s, pc = m.groups()
        exp = _parse_ddmmmyy_8utc(exp_s)
        if not exp or exp <= now:
            continue
        spot = _f(r.get("indexPrice")) or _f(r.get("underlyingPrice"))
        if spot <= 0.0:
            continue
        strike = float(strike_s)
        opt_type = "put" if pc == "P" else "call"
        bid_usd = _f(r.get("bid1Price"))
        ask_usd = _f(r.get("ask1Price"))
        mark_usd = _f(r.get("markPrice"))
        bid_iv = _f(r.get("bid1Iv")) or None
        ask_iv = _f(r.get("ask1Iv")) or None
        mark_iv = _f(r.get("markIv")) or None
        delta = _f(r.get("delta")) if r.get("delta") not in (None, "") else None
        t_yr = (exp - now).total_seconds() / (365.0 * 86400.0)
        bid_iv, ask_iv, mark_iv, delta = _enrich_missing_iv_delta(
            spot, strike, t_yr, opt_type, bid_usd, ask_usd, mark_usd,
            bid_iv, ask_iv, mark_iv, delta,
        )
        out.append(OptionQuote(
            venue="bybit", symbol=sym, underlying=coin, expiry=exp, strike=strike,
            option_type=opt_type, spot=spot, bid_usd=bid_usd, ask_usd=ask_usd, mark_usd=mark_usd,
            bid_iv=bid_iv, ask_iv=ask_iv, mark_iv=mark_iv, delta=delta,
            open_interest=_f(r.get("openInterest")), now=now,
        ))
    return out


# ---------- 4. Binance Vanilla Options ----------

def fetch_binance_options(underlying: str = "BTC", now: datetime | None = None) -> list[OptionQuote]:
    now = now or datetime.now(timezone.utc)
    s = requests.Session()
    s.headers.update(_HDRS)
    prefix = f"{underlying.upper()}-"
    tickers = s.get("https://eapi.binance.com/eapi/v1/ticker", timeout=15).json()
    marks = s.get("https://eapi.binance.com/eapi/v1/mark", timeout=15).json()
    mark_by_sym = {m["symbol"]: m for m in marks if isinstance(m, dict) and m.get("symbol", "").startswith(prefix)}

    out: list[OptionQuote] = []
    pat = re.compile(r"^([A-Z]+)-(\d{6})-(\d+(?:\.\d+)?)-([PC])$")
    for t in tickers:
        sym = t.get("symbol", "")
        if not sym.startswith(prefix):
            continue
        m = pat.match(sym)
        if not m:
            continue
        coin, ymd, strike_s, pc = m.groups()
        exp = _parse_yymmdd_8utc(ymd)
        if not exp or exp <= now:
            continue
        spot = _f(t.get("exercisePrice"))
        if spot <= 0.0:
            continue
        strike = float(strike_s)
        opt_type = "put" if pc == "P" else "call"
        mk = mark_by_sym.get(sym, {})
        bid_usd = _f(t.get("bidPrice"))
        ask_usd = _f(t.get("askPrice"))
        mark_usd = _f(mk.get("markPrice"))
        bid_iv = _f(mk.get("bidIV")) if _f(mk.get("bidIV")) > 0 else None
        ask_iv = _f(mk.get("askIV")) if _f(mk.get("askIV")) > 0 else None
        mark_iv = _f(mk.get("markIV")) if _f(mk.get("markIV")) > 0 else None
        delta = _f(mk.get("delta")) if mk.get("delta") not in (None, "") else None
        t_yr = (exp - now).total_seconds() / (365.0 * 86400.0)
        bid_iv, ask_iv, mark_iv, delta = _enrich_missing_iv_delta(
            spot, strike, t_yr, opt_type, bid_usd, ask_usd, mark_usd,
            bid_iv, ask_iv, mark_iv, delta,
        )
        out.append(OptionQuote(
            venue="binance", symbol=sym, underlying=coin, expiry=exp, strike=strike,
            option_type=opt_type, spot=spot, bid_usd=bid_usd, ask_usd=ask_usd, mark_usd=mark_usd,
            bid_iv=bid_iv, ask_iv=ask_iv, mark_iv=mark_iv, delta=delta,
            open_interest=_f(t.get("volume")), now=now,
        ))
    return out


# ---------- 5. Gate.io Vanilla Options ----------

def fetch_gate_options(underlying: str = "BTC", now: datetime | None = None) -> list[OptionQuote]:
    now = now or datetime.now(timezone.utc)
    s = requests.Session()
    s.headers.update(_HDRS)
    rows = s.get("https://api.gateio.ws/api/v4/options/tickers",
                 params={"underlying": f"{underlying.upper()}_USDT"}, timeout=15).json()
    out: list[OptionQuote] = []
    pat = re.compile(r"^([A-Z]+)_USDT-(\d{8})-(\d+(?:\.\d+)?)-([PC])$")
    for r in rows:
        name = r.get("name", "")
        m = pat.match(name)
        if not m:
            continue
        coin, yyyymmdd, strike_s, pc = m.groups()
        exp_ts = int(r.get("expiration_time") or 0)
        exp = (datetime.fromtimestamp(exp_ts, tz=timezone.utc) if exp_ts > 0
               else datetime.strptime(yyyymmdd, "%Y%m%d").replace(hour=8, tzinfo=timezone.utc))
        if exp <= now:
            continue
        spot = _f(r.get("index_price")) or _f(r.get("underlying_price"))
        if spot <= 0.0:
            continue
        strike = float(strike_s)
        opt_type = "put" if pc == "P" else "call"
        bid_usd = _f(r.get("bid1_price"))
        ask_usd = _f(r.get("ask1_price"))
        mark_usd = _f(r.get("mark_price"))
        bid_iv = _f(r.get("bid_iv")) if _f(r.get("bid_iv")) > 0 else None
        ask_iv = _f(r.get("ask_iv")) if _f(r.get("ask_iv")) > 0 else None
        mark_iv = _f(r.get("mark_iv")) if _f(r.get("mark_iv")) > 0 else None
        delta = _f(r.get("delta")) if r.get("delta") not in (None, "") else None
        t_yr = (exp - now).total_seconds() / (365.0 * 86400.0)
        bid_iv, ask_iv, mark_iv, delta = _enrich_missing_iv_delta(
            spot, strike, t_yr, opt_type, bid_usd, ask_usd, mark_usd,
            bid_iv, ask_iv, mark_iv, delta,
        )
        out.append(OptionQuote(
            venue="gate", symbol=name, underlying=coin, expiry=exp, strike=strike,
            option_type=opt_type, spot=spot, bid_usd=bid_usd, ask_usd=ask_usd, mark_usd=mark_usd,
            bid_iv=bid_iv, ask_iv=ask_iv, mark_iv=mark_iv, delta=delta,
            open_interest=_f(r.get("position_size")), now=now,
        ))
    return out


# ---------- Dual-Investment (双币赢) Connectors ----------

def fetch_gate_dual(underlying: str = "BTC", now: datetime | None = None) -> list[DualProduct]:
    """Public unauthenticated Gate Dual Investment (双币宝) plans."""
    now = now or datetime.now(timezone.utc)
    coin = underlying.upper()
    rows = requests.get("https://api.gateio.ws/api/v4/earn/dual/investment_plan",
                        headers=_HDRS, timeout=20).json()
    out: list[DualProduct] = []
    for p in rows:
        if p.get("status") != "ONGOING":
            continue
        inv = (p.get("invest_currency") or "").upper()
        ex = (p.get("exercise_currency") or "").upper()
        if {inv, ex} != {coin, "USDT"}:
            continue
        deliv = int(p.get("delivery_time") or 0)
        end_buy = int(p.get("end_time") or 0)
        if deliv <= 0:
            continue
        exp = datetime.fromtimestamp(deliv, tz=timezone.utc)
        if exp <= now or (end_buy > 0 and datetime.fromtimestamp(end_buy, tz=timezone.utc) <= now):
            continue
        ptype = (p.get("type") or "").lower()
        side = "put" if (ptype == "put" or inv == "USDT") else "call"
        apy = _f(p.get("apy_display"))
        strike = _f(p.get("exercise_price"))
        if apy <= 0.0 or strike <= 0.0:
            continue
        dte_exact = (exp - now).total_seconds() / 86400.0
        # Gate accrues interest using integer holding days max(1, floor(dte)) (T+1 08:00 UTC value
        # date when dte >= 1), so headline apy_display overstates true APY when e.g. dte=1.64d!
        accrual_d = float(max(1, int(dte_exact)))
        out.append(DualProduct(
            venue="gate_dual",
            product_id=str(p.get("id", "")),
            underlying=coin,
            expiry=exp,
            strike=strike,
            side=side,
            invest_asset=inv,
            apy=apy,
            min_amount=_f(p.get("min_amount")),
            now=now,
            accrual_days=accrual_d,
        ))
    return out


def fetch_binance_dual(
    underlying: str = "BTC",
    api_key: str | None = None,
    api_secret: str | None = None,
    now: datetime | None = None,
) -> list[DualProduct]:
    """Read-only Binance Dual Investment (/sapi/v1/dci/product/list) when HMAC creds exist."""
    key = api_key or os.environ.get("BINANCE_DCI_KEY", "")
    sec = api_secret or os.environ.get("BINANCE_DCI_SECRET", "")
    if not key or not sec:
        return []
    now = now or datetime.now(timezone.utc)
    coin = underlying.upper()
    out: list[DualProduct] = []
    for opt_type, inv, ex, side in [
        ("PUT", "USDT", coin, "put"),
        ("CALL", coin, "USDT", "call"),
    ]:
        params = {
            "optionType": opt_type,
            "investCoin": inv,
            "exercisedCoin": ex,
            "pageSize": 100,
            "pageIndex": 1,
            "timestamp": int(time.time() * 1000),
        }
        qs = urllib.parse.urlencode(params)
        sig = hmac.new(sec.encode(), qs.encode(), hashlib.sha256).hexdigest()
        r = requests.get(
            f"https://api.binance.com/sapi/v1/dci/product/list?{qs}&signature={sig}",
            headers={**_HDRS, "X-MBX-APIKEY": key},
            timeout=15,
        )
        if r.status_code != 200:
            continue
        for p in r.json().get("list", []):
            if not p.get("canPurchase", True):
                continue
            exp_ms = int(p.get("settleDate") or 0)
            if exp_ms <= 0:
                continue
            exp = datetime.fromtimestamp(exp_ms / 1000.0, tz=timezone.utc).replace(hour=8, minute=0, second=0)
            if exp <= now:
                continue
            out.append(DualProduct(
                venue="binance_dual",
                product_id=str(p.get("id", "")),
                underlying=coin,
                expiry=exp,
                strike=_f(p.get("strikePrice")),
                side=side,
                invest_asset=inv,
                apy=_f(p.get("apr")),
                min_amount=_f(p.get("minAmount")),
                now=now,
            ))
    return out


def fetch_okx_dual(
    underlying: str = "BTC",
    api_key: str | None = None,
    api_secret: str | None = None,
    passphrase: str | None = None,
    now: datetime | None = None,
) -> list[DualProduct]:
    """Read-only OKX Dual Investment (/api/v5/finance/sfp/dcd/products) when creds exist."""
    key = api_key or os.environ.get("OKX_DCI_KEY", "")
    sec = api_secret or os.environ.get("OKX_DCI_SECRET", "")
    pw = passphrase or os.environ.get("OKX_DCI_PASSPHRASE", "")
    if not (key and sec and pw):
        return []
    now = now or datetime.now(timezone.utc)
    coin = underlying.upper()
    path = "/api/v5/finance/sfp/dcd/products"
    ts_iso = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    prehash = f"{ts_iso}GET{path}"
    sig = base64.b64encode(hmac.new(sec.encode(), prehash.encode(), hashlib.sha256).digest()).decode()
    r = requests.get(
        f"https://www.okx.com{path}",
        headers={
            **_HDRS,
            "OK-ACCESS-KEY": key,
            "OK-ACCESS-SIGN": sig,
            "OK-ACCESS-TIMESTAMP": ts_iso,
            "OK-ACCESS-PASSPHRASE": pw,
        },
        timeout=15,
    )
    if r.status_code != 200:
        return []
    out: list[DualProduct] = []
    for p in r.json().get("data", []):
        base = (p.get("baseCcy") or "").upper()
        quote = (p.get("quoteCcy") or "").upper()
        if base != coin:
            continue
        opt_t = (p.get("optType") or "").upper()
        side = "put" if opt_t == "P" else "call"
        inv = quote if side == "put" else base
        exp_ms = int(p.get("expTime") or 0)
        if exp_ms <= 0:
            continue
        exp = datetime.fromtimestamp(exp_ms / 1000.0, tz=timezone.utc)
        if exp <= now:
            continue
        out.append(DualProduct(
            venue="okx_dual",
            product_id=str(p.get("prodId", "")),
            underlying=coin,
            expiry=exp,
            strike=_f(p.get("strike")),
            side=side,
            invest_asset=inv,
            apy=_f(p.get("annualizedYield")),
            min_amount=_f(p.get("minSize")),
            now=now,
        ))
    return out


def parse_manual_dual_quotes(
    specs: list[str],
    underlying: str = "BTC",
    now: datetime | None = None,
) -> list[DualProduct]:
    """Parse CLI quotes like 'htx_dual:put:56000:2026-12-11:0.28' (APY as decimal or %, e.g. 28% or 0.28)."""
    now = now or datetime.now(timezone.utc)
    coin = underlying.upper()
    out: list[DualProduct] = []
    for idx, raw in enumerate(specs):
        parts = [x.strip() for x in raw.split(":")]
        if len(parts) != 5:
            raise ValueError(f"Expected venue:put|call:strike:YYYY-MM-DD:apy, got {raw!r}")
        venue, side, strike_s, date_s, apy_s = parts
        side_norm = side.lower()
        if side_norm not in ("put", "call"):
            raise ValueError(f"Invalid side {side!r} in {raw!r}")
        exp = datetime.strptime(date_s, "%Y-%m-%d").replace(hour=8, minute=0, second=0, tzinfo=timezone.utc)
        apy_val = float(apy_s[:-1]) / 100.0 if apy_s.endswith("%") else float(apy_s)
        if apy_val > 5.0:  # e.g. user wrote 28.5 meaning 28.5%
            apy_val /= 100.0
        out.append(DualProduct(
            venue=venue,
            product_id=f"manual-{idx + 1}",
            underlying=coin,
            expiry=exp,
            strike=float(strike_s),
            side=side_norm,
            invest_asset="USDT" if side_norm == "put" else coin,
            apy=apy_val,
            min_amount=0.0,
            now=now,
        ))
    return out


# ---------- Parallel Multi-Venue Snapshot ----------

def fetch_all_market_data(
    underlying: str = "BTC",
    manual_duals: list[str] | None = None,
    now: datetime | None = None,
) -> tuple[list[OptionQuote], list[DualProduct], dict[str, str]]:
    """Fetch all 5 public option chains + available Dual-Investment feeds concurrently.
    Returns (option_quotes, dual_products, venue_errors)."""
    now = now or datetime.now(timezone.utc)
    opt_tasks = {
        "deribit": lambda: fetch_deribit_options(underlying, now=now),
        "okx": lambda: fetch_okx_options(underlying, now=now),
        "bybit": lambda: fetch_bybit_options(underlying, now=now),
        "binance": lambda: fetch_binance_options(underlying, now=now),
        "gate": lambda: fetch_gate_options(underlying, now=now),
    }
    dual_tasks = {
        "gate_dual": lambda: fetch_gate_dual(underlying, now=now),
        "binance_dual": lambda: fetch_binance_dual(underlying, now=now),
        "okx_dual": lambda: fetch_okx_dual(underlying, now=now),
    }

    quotes: list[OptionQuote] = []
    duals: list[DualProduct] = []
    errors: dict[str, str] = {}

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        opt_futs = {pool.submit(fn): name for name, fn in opt_tasks.items()}
        dual_futs = {pool.submit(fn): name for name, fn in dual_tasks.items()}
        for fut in concurrent.futures.as_completed(opt_futs):
            name = opt_futs[fut]
            try:
                quotes.extend(fut.result())
            except Exception as e:
                errors[name] = f"{type(e).__name__}: {e}"
        for fut in concurrent.futures.as_completed(dual_futs):
            name = dual_futs[fut]
            try:
                duals.extend(fut.result())
            except Exception as e:
                errors[name] = f"{type(e).__name__}: {e}"

    if manual_duals:
        duals.extend(parse_manual_dual_quotes(manual_duals, underlying=underlying, now=now))

    return quotes, duals, errors
