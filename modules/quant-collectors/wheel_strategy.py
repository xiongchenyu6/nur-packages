"""Low-Frequency BTC Options & Dual-Investment Wheel Strategy (期权/双币赢低频飞轮策略).

Designed for investors who do NOT want permanent buy-and-hold drawdown exposure and do NOT
want high-frequency chart trading, instead cycling between USDT and BTC via structured entry
and exit:

  State 1 — CASH_USDT ("低买定投态": Cash-Secured Put / 双币赢低买):
    - Hold USDT collateral and sell OTM Puts (typically 5–21 DTE).
    - Regime-adaptive target strike & delta:
        * Extreme Fear / Dip (FNG <= 25 or 30d drawdown <= -15%):
            Sell closer OTM puts (4%–12% OTM, |Δ| in [0.22, 0.38]) to harvest spiked Put IV
            skew and gladly accumulate BTC at an effective cost of (K - premium).
        * Neutral (25 < FNG < 78):
            Sell balanced OTM puts (7%–16% OTM, |Δ| in [0.14, 0.25]).
        * Euphoria Guard (FNG >= 78):
            Refuse to chase top-tick strikes! Either sell deep tail-safe puts (15%–25% OTM,
            |Δ| <= 0.12) for pure cash yield, or stay in cash if yield < floor.

  State 2 — LONG_BTC ("高位套现态": Covered Call / 双币赢高卖):
    - Triggered ONLY when a Put is assigned at expiry (S_T < K_put).
    - Tracks `effective_cost_usd` = (entry_strike - cumulative_collected_premiums_per_btc).
    - Ironclad Cost-Basis Guardrail ("不亏本套现铁律"):
        * Candidate Call strike MUST satisfy:
              K_call >= max(effective_cost_usd * (1 + min_profit_buffer), spot * (1 + min_call_otm))
        * Underwater Pause: If BTC drops deeply below cost basis (e.g. effective_cost_usd >
          spot * max_cost_over_spot_ratio, default 1.25), Calls above cost basis pay negligible
          pennies while capping a V-shaped recovery — so pause Call writing and hold spot until
          price rebounds within 25% of effective cost basis!
        * When called away (S_T >= K_call), converts BTC -> USDT at K_call + call_premium,
          locking a strictly positive full-cycle net profit and returning to CASH_USDT.
"""

from __future__ import annotations

from dataclasses import dataclass

from arbitrage import DualParityComparison, compare_dual_vs_options
from venues import DualProduct, OptionQuote


@dataclass(frozen=True)
class WheelConfig:
    min_dte: float = 4.0
    max_dte: float = 21.0
    # CASH_USDT (Put / Buy-Low) parameters by regime
    fear_fng_max: int = 25
    greed_fng_min: int = 75
    dip_drawdown_trigger: float = -0.15   # -15% from 30d high counts as fear/dip regime
    fear_otm_range: tuple[float, float] = (0.03, 0.12)
    fear_delta_range: tuple[float, float] = (0.22, 0.42)
    neutral_otm_range: tuple[float, float] = (0.06, 0.16)
    neutral_delta_range: tuple[float, float] = (0.14, 0.28)
    greed_otm_range: tuple[float, float] = (0.15, 0.28)
    greed_delta_range: tuple[float, float] = (0.04, 0.13)
    min_put_apy: float = 0.06             # skip if annualized net yield < 6%
    # LONG_BTC (Covered Call / Sell-High — Asymmetric "高位才套现") parameters
    min_profit_buffer: float = 0.02       # never sell below entry_cost * 1.02
    early_recovery_min_otm: float = 0.18  # when FNG < harvest_fng & gain < harvest_gain: wide OTM only!
    early_recovery_delta_max: float = 0.16
    harvest_fng_min: int = 65             # FNG >= 65 ("贪婪高位") -> tighten calls to cash out!
    harvest_gain_trigger: float = 0.25    # OR unrealized gain >= +25% over cost -> start taking profit!
    harvest_min_otm: float = 0.04         # in harvest mode: 4%–18% OTM, Δ 0.18–0.38
    max_call_otm: float = 0.30            # above +30% OTM, pause instead of selling penny calls
    call_delta_range: tuple[float, float] = (0.08, 0.38)
    min_call_apy: float = 0.04            # skip selling call if net annualized yield < 4%


@dataclass(frozen=True)
class WheelPositionState:
    holding: str                  # 'cash' (USDT) | 'btc' (holding BTC from prior assignment)
    effective_cost_usd: float = 0.0  # required when holding == 'btc'
    fng: int = 50
    drawdown_30d: float = 0.0     # e.g. -0.18 means 18% below 30-day high


@dataclass(frozen=True)
class WheelCandidate:
    execution_channel: str        # e.g. 'deribit (option)' or 'gate_dual (双币赢)'
    venue: str
    symbol: str
    side: str                     # 'put' | 'call'
    expiry_date: str
    dte: float
    spot: float
    strike: float
    otm_pct: float
    net_apy: float                # true annualized simple yield net of fees
    premium_usd: float            # cash earned per 1 BTC notional
    implied_iv: float | None
    delta: float | None
    effective_entry_or_exit: float  # K - prem (put) or K + prem (call)
    dual_best_apy: float | None     # matched Dual-Investment true APY if available
    dual_haircut_apy: float | None  # how much extra APY vanilla option pays over Dual
    score: float


@dataclass(frozen=True)
class WheelRecommendation:
    regime: str                   # 'fear_dip' | 'neutral' | 'greed_guard' | 'harvest_call' | 'hold_spot_recovery'
    action: str                   # 'sell_put' | 'sell_call' | 'pause_hold_usdt' | 'pause_hold_btc'
    rationale: str
    target_otm_range: tuple[float, float]
    min_strike_guard: float | None
    candidates: list[WheelCandidate]


def classify_put_regime(state: WheelPositionState, cfg: WheelConfig) -> tuple[str, tuple[float, float], tuple[float, float]]:
    if state.fng <= cfg.fear_fng_max or state.drawdown_30d <= cfg.dip_drawdown_trigger:
        return "fear_dip", cfg.fear_otm_range, cfg.fear_delta_range
    if state.fng >= cfg.greed_fng_min:
        return "greed_guard", cfg.greed_otm_range, cfg.greed_delta_range
    return "neutral", cfg.neutral_otm_range, cfg.neutral_delta_range


def recommend_wheel_action(
    state: WheelPositionState,
    quotes: list[OptionQuote],
    duals: list[DualProduct] | None = None,
    cfg: WheelConfig = WheelConfig(),
    top_n: int = 5,
) -> WheelRecommendation:
    """Rank optimal low-frequency Wheel trades across all vanilla option venues + Dual Investment."""
    duals = duals or []
    spots = sorted(q.spot for q in quotes if q.spot > 0.0)
    if not spots:
        return WheelRecommendation(
            regime="no_data", action="pause_hold_usdt",
            rationale="无可用期权行情数据", target_otm_range=(0.0, 0.0),
            min_strike_guard=None, candidates=[],
        )
    spot = spots[len(spots) // 2]

    # Map Dual-Investment comparisons by contract_key for direct side-by-side comparison
    dual_by_key: dict[tuple[str, str, int, str], DualParityComparison] = {}
    for cmp_row in compare_dual_vs_options(duals, quotes):
        k = cmp_row.dual.contract_key
        if k not in dual_by_key or cmp_row.dual.effective_apy > dual_by_key[k].dual.effective_apy:
            dual_by_key[k] = cmp_row

    # ---------- Phase 1: CASH_USDT -> Sell Put / Buy-Low ----------
    if state.holding.lower() == "cash":
        regime, otm_rng, delta_rng = classify_put_regime(state, cfg)
        best_by_contract: dict[tuple[str, str, int, str], OptionQuote] = {}
        for q in quotes:
            if q.option_type != "put" or q.bid_usd <= 0.0:
                continue
            if not (cfg.min_dte <= q.dte <= cfg.max_dte):
                continue
            otm = (q.spot - q.strike) / q.spot
            if not (otm_rng[0] <= otm <= otm_rng[1]):
                continue
            if q.delta is not None and not (delta_rng[0] <= abs(q.delta) <= delta_rng[1]):
                continue
            prev = best_by_contract.get(q.contract_key)
            if prev is None or q.net_sell_usd > prev.net_sell_usd:
                best_by_contract[q.contract_key] = q

        cands: list[WheelCandidate] = []
        for k, q in best_by_contract.items():
            opt_apy = q.net_dual_equivalent_apy()
            dc = dual_by_key.get(k)
            dual_apy = dc.dual.effective_apy if dc else None
            haircut = dc.haircut_apy if dc else None

            # Pick whichever execution channel genuinely pays HIGHER net true APY!
            if dc is not None and dual_apy is not None and dual_apy > opt_apy:
                use_venue = dc.dual.venue
                channel = f"{dc.dual.venue} (双币赢补贴更优)"
                net_apy = dual_apy
                prem = dc.dual_implied_usd
                iv = dc.dual_implied_iv
                sym = f"DUAL-{dc.dual.product_id}"
            else:
                use_venue = q.venue
                channel = f"{q.venue} (期权直卖)"
                net_apy = opt_apy
                prem = q.net_sell_usd
                iv = q.bid_iv or q.mark_iv
                sym = q.symbol

            if net_apy < cfg.min_put_apy:
                continue

            otm = (q.spot - q.strike) / q.spot
            # Prefer sweet-spot ~7-14d DTE and higher risk-adjusted yield per unit delta
            abs_d = abs(q.delta) if q.delta is not None else 0.20
            dte_bonus = 1.05 if 6.0 <= q.dte <= 15.0 else 0.95
            score = (net_apy / max(abs_d, 0.08)) * dte_bonus * (1.0 + 0.5 * otm)

            cands.append(WheelCandidate(
                execution_channel=channel,
                venue=use_venue,
                symbol=sym,
                side="put",
                expiry_date=q.expiry.strftime("%Y-%m-%d"),
                dte=round(q.dte, 2),
                spot=round(q.spot, 2),
                strike=q.strike,
                otm_pct=round(otm * 100.0, 2),
                net_apy=net_apy,
                premium_usd=round(prem, 2),
                implied_iv=iv,
                delta=q.delta,
                effective_entry_or_exit=round(q.strike - prem, 2),
                dual_best_apy=dual_apy,
                dual_haircut_apy=haircut,
                score=score,
            ))

        cands.sort(key=lambda c: c.score, reverse=True)
        if not cands:
            return WheelRecommendation(
                regime=regime,
                action="pause_hold_usdt",
                rationale=f"当前情绪({regime}, FNG={state.fng})下目标区间无满足最低年化({cfg.min_put_apy*100:.0f}%)的看跌合约，暂持 USDT 观望。",
                target_otm_range=otm_rng,
                min_strike_guard=None,
                candidates=[],
            )
        reason_map = {
            "fear_dip": f"恐慌/回调区间(FNG={state.fng}, 30d回撤={state.drawdown_30d*100:.1f}%)：Put 隐波溢价高，建议靠近现价({otm_rng[0]*100:.0f}%–{otm_rng[1]*100:.0f}% OTM)收高息分批低接 BTC。",
            "greed_guard": f"贪婪过热区间(FNG={state.fng})：拒绝高位接盘，仅远端深虚值({otm_rng[0]*100:.0f}%–{otm_rng[1]*100:.0f}% OTM)收安全权利金。",
            "neutral": f"中性震荡区间(FNG={state.fng})：标准定投区间({otm_rng[0]*100:.0f}%–{otm_rng[1]*100:.0f}% OTM, 4–21天)赚取时间价值，跌破则折价建仓。",
        }
        return WheelRecommendation(
            regime=regime,
            action="sell_put",
            rationale=reason_map[regime],
            target_otm_range=otm_rng,
            min_strike_guard=None,
            candidates=cands[:top_n],
        )

    # ---------- Phase 2: LONG_BTC -> Asymmetric Covered Call / Sell-High ----------
    eff_cost = state.effective_cost_usd if state.effective_cost_usd > 0 else spot
    unrealized_gain = (spot - eff_cost) / eff_cost if eff_cost > 0 else 0.0
    in_harvest_zone = (state.fng >= cfg.harvest_fng_min) or (unrealized_gain >= cfg.harvest_gain_trigger)
    floor_otm = cfg.harvest_min_otm if in_harvest_zone else cfg.early_recovery_min_otm
    delta_hi = cfg.call_delta_range[1] if in_harvest_zone else cfg.early_recovery_delta_max
    min_strike = max(eff_cost * (1.0 + cfg.min_profit_buffer), spot * (1.0 + floor_otm))
    req_otm = (min_strike - spot) / spot

    if req_otm > cfg.max_call_otm:
        return WheelRecommendation(
            regime="hold_spot_recovery",
            action="pause_hold_btc",
            rationale=(
                f"当前现价(${spot:,.0f})低于有效持仓成本(${eff_cost:,.0f})较多，"
                f"保本止盈线(${min_strike:,.0f}, +{req_otm*100:.1f}% OTM)超出备兑上限(≤+{cfg.max_call_otm*100:.0f}%)；"
                "暂停卖 Call 以免锁死底部反弹，耐心持有现币待回升后再开启高位套现。"
            ),
            target_otm_range=(req_otm, cfg.max_call_otm),
            min_strike_guard=round(min_strike, 2),
            candidates=[],
        )

    best_calls: dict[tuple[str, str, int, str], OptionQuote] = {}
    for q in quotes:
        if q.option_type != "call" or q.bid_usd <= 0.0:
            continue
        if not (cfg.min_dte <= q.dte <= cfg.max_dte):
            continue
        if q.strike < min_strike:
            continue
        otm = (q.strike - q.spot) / q.spot
        if otm > cfg.max_call_otm:
            continue
        if q.delta is not None and not (cfg.call_delta_range[0] <= abs(q.delta) <= delta_hi):
            continue
        prev = best_calls.get(q.contract_key)
        if prev is None or q.net_sell_usd > prev.net_sell_usd:
            best_calls[q.contract_key] = q

    call_cands: list[WheelCandidate] = []
    for k, q in best_calls.items():
        opt_apy = q.net_dual_equivalent_apy()
        dc = dual_by_key.get(k)
        dual_apy = dc.dual.effective_apy if dc else None
        haircut = dc.haircut_apy if dc else None

        if dc is not None and dual_apy is not None and dual_apy > opt_apy:
            use_venue = dc.dual.venue
            channel = f"{dc.dual.venue} (双币赢补贴更优)"
            net_apy = dual_apy
            prem = dc.dual_implied_usd
            iv = dc.dual_implied_iv
            sym = f"DUAL-{dc.dual.product_id}"
        else:
            use_venue = q.venue
            channel = f"{q.venue} (期权直卖)"
            net_apy = opt_apy
            prem = q.net_sell_usd
            iv = q.bid_iv or q.mark_iv
            sym = q.symbol

        if net_apy < cfg.min_call_apy:
            continue

        otm = (q.strike - q.spot) / q.spot
        dte_bonus = 1.05 if 6.0 <= q.dte <= 15.0 else 0.95
        # Reward both yield AND upside room above effective cost basis
        gain_over_cost = (q.strike + prem - eff_cost) / eff_cost
        score = net_apy * dte_bonus * (1.0 + max(0.0, gain_over_cost))

        call_cands.append(WheelCandidate(
            execution_channel=channel,
            venue=use_venue,
            symbol=sym,
            side="call",
            expiry_date=q.expiry.strftime("%Y-%m-%d"),
            dte=round(q.dte, 2),
            spot=round(q.spot, 2),
            strike=q.strike,
            otm_pct=round(otm * 100.0, 2),
            net_apy=net_apy,
            premium_usd=round(prem, 2),
            implied_iv=iv,
            delta=q.delta,
            effective_entry_or_exit=round(q.strike + prem, 2),
            dual_best_apy=dual_apy,
            dual_haircut_apy=haircut,
            score=score,
        ))

    call_cands.sort(key=lambda c: c.score, reverse=True)
    regime_name = "harvest_call" if in_harvest_zone else "ride_recovery_wide_call"
    if not call_cands:
        return WheelRecommendation(
            regime=regime_name,
            action="pause_hold_btc",
            rationale=(
                f"持有 BTC(成本 ${eff_cost:,.0f}, 浮盈 {unrealized_gain*100:+.1f}%, FNG={state.fng})："
                f"高于目标线(${min_strike:,.0f})的近期看涨合约年化不足 {cfg.min_call_apy*100:.0f}%，继续持币吃趋势待高波再卖 Call。"
            ),
            target_otm_range=(req_otm, cfg.max_call_otm),
            min_strike_guard=round(min_strike, 2),
            candidates=[],
        )
    mode_desc = (
        f"已进入高位收获区(浮盈 {unrealized_gain*100:+.1f}%, FNG={state.fng})：收紧止盈行权价(≥${min_strike:,.0f})积极高卖套现"
        if in_harvest_zone else
        f"处于复苏持有区(浮盈 {unrealized_gain*100:+.1f}%, FNG={state.fng})：仅在远端(≥+{floor_otm*100:.0f}% OTM, ≥${min_strike:,.0f})轻度收租，保留主升浪空间"
    )
    return WheelRecommendation(
        regime=regime_name,
        action="sell_call",
        rationale=f"持有 BTC(有效成本 ${eff_cost:,.0f})：{mode_desc}。",
        target_otm_range=(req_otm, cfg.max_call_otm),
        min_strike_guard=round(min_strike, 2),
        candidates=call_cands[:top_n],
    )
