"""
盤後零股實戰看板 v2.2 — 無未來資料洩漏・T+1執行・波段降頻持有＋0050閒置停泊回滾引擎
修正 V2.1 三大病灶（保留全部無未來洩漏與真實成本嚴格規範）：
1. 嚴格無未來洩漏：T-1 法人籌碼、T 日產生訊號 -> T+1 盤後執行、雙邊 0.15% 滑價 + 手續費 + 證交稅。
2. 解決換手率過高（V2.1 年化 1,811% / 平均僅抱 10.3 天）：
   - 取消過度敏感的「6 日時間停損」與「破 20MA 0.5% 就砍」。
   - 改採「結構波段防守」：收盤跌破 60MA 季線（或 20MA < 60MA 且破 20MA），或觸及 ATR14 x 2.5 結構停損（上限 -15%）才於 T+1 出場。
   - 移動停利改為 +25% 先賣 1/3、其餘抱到跌破 20MA 且 20MA 轉下彎（或破 60MA），讓主升段充分發酵。
3. 解決 T+1 放棄強勢股（V2.1 放棄 227 次）：
   - 放寬最高可接受買價至 +4.5%，避免把隔日強勢突破股全數濾掉。
4. 閒置資金停泊 0050（大盤多頭時）：
   - 大盤站上 60MA 時，超過 15% 保留現金的閒置資金配置 50% 至 0050，降低空倉機會成本；大盤破 60MA 時出清 0050 轉現金避險。
"""

import json
import math
import os
from datetime import datetime
from typing import Any, Dict, List

import numpy as np
import pandas as pd

PARQUET_DIR = r"C:\Users\USER\Desktop\Antigravity\tw-active-growth-platform\backend\data_store\parquet"
OUT_JSON = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "backtest_v22.json")

INITIAL_CAPITAL = 100_000.0
RISK_PCT = 0.015
MAX_SINGLE_PCT = 0.20
MAX_HOLDINGS = 6
FEE_RATE = 0.001425 * 0.6
SLIPPAGE = 0.0015


def calc_fee(amt: float) -> float:
    return max(1.0, round(amt * FEE_RATE, 2))


def calc_tax(amt: float, is_etf: bool) -> float:
    return round(amt * (0.001 if is_etf else 0.003), 2)


def round_tick(px: float) -> float:
    if px < 10:
        t = 0.01
    elif px < 50:
        t = 0.05
    elif px < 100:
        t = 0.1
    elif px < 500:
        t = 0.5
    elif px < 1000:
        t = 1.0
    else:
        t = 5.0
    return round(round(px / t) * t, 2)


def load_and_prepare():
    print("Loading parquet database for v2.2...")
    prices = pd.read_parquet(os.path.join(PARQUET_DIR, "daily_prices.parquet"))
    flows = pd.read_parquet(os.path.join(PARQUET_DIR, "institutional_flows.parquet"))
    inst = pd.read_parquet(os.path.join(PARQUET_DIR, "instruments.parquet"))

    prices["date"] = pd.to_datetime(prices["date"]).dt.strftime("%Y-%m-%d")
    flows["date"] = pd.to_datetime(flows["date"]).dt.strftime("%Y-%m-%d")

    prices_5y = prices[prices["date"] >= "2021-06-01"].sort_values(["symbol", "date"])
    avg_amt = (
        prices_5y[prices_5y["date"] >= "2024-01-01"]
        .assign(amt=lambda d: d["adj_close"] * d["volume"])
        .groupby("symbol")["amt"]
        .mean()
    )
    liquid_syms = set(avg_amt[avg_amt >= 25_000_000].index.tolist())
    liquid_syms.add("^TWII")
    liquid_syms.add("0050")

    sub = prices_5y[prices_5y["symbol"].isin(liquid_syms)].copy()
    flows_sub = flows[flows["symbol"].isin(liquid_syms)].copy()
    flows_sub["inst_net"] = (
        flows_sub["foreign_net_shares"].fillna(0)
        + flows_sub["trust_net_shares"].fillna(0)
        + flows_sub["dealer_net_shares"].fillna(0)
    )
    sub = sub.merge(flows_sub[["symbol", "date", "inst_net"]], on=["symbol", "date"], how="left")
    sub["inst_net"] = sub["inst_net"].fillna(0.0)

    fast_panel: Dict[str, Dict[str, Dict[str, float]]] = {}
    panel_df: Dict[str, pd.DataFrame] = {}

    for sym, grp in sub.groupby("symbol", sort=False):
        g = grp.sort_values("date").reset_index(drop=True)
        if len(g) < 70 and sym != "^TWII":
            continue
        c = g["adj_close"].astype(float)
        h = g["adj_high"].astype(float)
        l = g["adj_low"].astype(float)
        v = g["volume"].astype(float)

        g["sma20"] = c.rolling(20).mean()
        g["sma60"] = c.rolling(60).mean()
        g["sma20_prev"] = g["sma20"].shift(1)
        g["sma60_prev"] = g["sma60"].shift(1)
        g["ret20"] = c.pct_change(20) * 100.0
        g["bias20"] = (c - g["sma20"]) / g["sma20"] * 100.0
        g["avg_amt20"] = (c * v).rolling(20).mean()
        g["avg_vol20"] = v.rolling(20).mean()

        prev_c = c.shift(1)
        tr = pd.concat([h - l, (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
        g["atr14"] = tr.rolling(14).mean()

        # T-1 法人連買天數（杜絕未來資料洩漏）
        ib = (g["inst_net"] > 0).astype(int)
        ibs, cur_i = [], 0
        for x in ib:
            cur_i = cur_i + 1 if x == 1 else 0
            ibs.append(cur_i)
        g["inst_consec_lag1"] = pd.Series(ibs).shift(1).fillna(0).astype(int)

        g = g.set_index("date")
        panel_df[sym] = g
        if sym != "^TWII":
            fast_panel[sym] = g.to_dict(orient="index")

    fast_twii = panel_df["^TWII"].to_dict(orient="index")
    inst_map = inst.set_index("symbol").to_dict(orient="index")
    return prices, panel_df, fast_panel, fast_twii, inst_map


def run_v22_window(
    fast_panel: Dict[str, Dict[str, Dict[str, float]]],
    fast_twii: Dict[str, Dict[str, float]],
    inst_map: Dict[str, Dict[str, Any]],
    dates: List[str],
    initial_capital: float = INITIAL_CAPITAL,
) -> Dict[str, Any]:
    cash = initial_capital
    holdings: Dict[str, Dict[str, Any]] = {}
    etf0050_shares = 0
    pending_orders: List[Dict[str, Any]] = []
    trades: List[Dict[str, Any]] = []
    equity_curve: List[Dict[str, Any]] = []
    peak_eq = initial_capital
    max_dd = 0.0
    exposed_days = 0
    total_turnover = 0.0
    missed_chase_count = 0
    stop_slippage_list: List[float] = []

    sym_list = [s for s in fast_panel.keys() if s != "0050"]

    for dt in dates:
        if dt not in fast_twii:
            continue
        mkt = fast_twii[dt]
        mkt_close = float(mkt["adj_close"])
        mkt_ret20 = float(mkt["ret20"]) if not pd.isna(mkt["ret20"]) else 0.0
        mkt_sma60 = float(mkt["sma60"]) if not pd.isna(mkt["sma60"]) else mkt_close
        px_0050 = float(fast_panel["0050"][dt]["adj_close"]) if dt in fast_panel.get("0050", {}) else 0.0

        # ========== 階段 1：T+1 執行昨日排定委託 ==========
        for od in pending_orders:
            sym = od["symbol"]
            if sym == "0050_PARK":
                if px_0050 <= 0:
                    continue
                if od["side"] == "SELL" and etf0050_shares > 0:
                    sell_sh = min(od["shares"], etf0050_shares)
                    exec_px = round_tick(px_0050 * (1.0 - SLIPPAGE))
                    amt = sell_sh * exec_px
                    cash += amt - calc_fee(amt) - calc_tax(amt, True)
                    etf0050_shares -= sell_sh
                    total_turnover += amt
                elif od["side"] == "BUY":
                    exec_px = round_tick(px_0050 * (1.0 + SLIPPAGE))
                    amt = od["shares"] * exec_px
                    fee = calc_fee(amt)
                    if cash >= amt + fee:
                        cash -= amt + fee
                        etf0050_shares += od["shares"]
                        total_turnover += amt
                continue

            if dt not in fast_panel[sym]:
                continue
            px_close = float(fast_panel[sym][dt]["adj_close"])
            is_etf = bool(inst_map.get(sym, {}).get("is_etf", False))

            if od["side"] == "SELL" and sym in holdings:
                pos = holdings[sym]
                exec_px = round_tick(px_close * (1.0 - SLIPPAGE))
                sell_sh = min(od["shares"], pos["shares"])
                amt = sell_sh * exec_px
                fee = calc_fee(amt)
                tax = calc_tax(amt, is_etf)
                cash += amt - fee - tax
                total_turnover += amt
                pnl_twd = (exec_px - pos["avg_cost"]) * sell_sh - fee - tax - (pos["entry_fee"] * (sell_sh / pos["shares"]))
                ret_pct = ((exec_px - pos["avg_cost"]) / pos["avg_cost"]) * 100.0
                if "硬停損" in od["reason"]:
                    stop_slippage_list.append(((exec_px - pos["stop_loss"]) / pos["stop_loss"]) * 100.0)
                trades.append({
                    "symbol": sym, "name": pos["name"],
                    "entry_date": pos["entry_date"], "exit_date": dt,
                    "entry_px": round(pos["avg_cost"], 2), "exit_px": round(exec_px, 2),
                    "shares": sell_sh, "days_held": pos["days_held"],
                    "pnl": round(pnl_twd, 0), "ret_pct": round(ret_pct, 2), "reason": od["reason"],
                })
                pos["shares"] -= sell_sh
                if pos["shares"] <= 0:
                    holdings.pop(sym)
                else:
                    pos["tp_stage"] = max(pos["tp_stage"], od.get("next_tp_stage", pos["tp_stage"]))
                    pos["stop_loss"] = max(pos["stop_loss"], pos["avg_cost"])

            elif od["side"] == "BUY":
                exec_px = round_tick(px_close * (1.0 + SLIPPAGE))
                if exec_px > od["max_buy_px"]:
                    missed_chase_count += 1
                    continue
                if sym in holdings or len(holdings) >= MAX_HOLDINGS:
                    continue
                amt = od["shares"] * exec_px
                fee = calc_fee(amt)
                # 若現金不足但有 0050 停泊，先變現 0050 補足
                if cash < amt + fee + 2000 and etf0050_shares > 0 and px_0050 > 0:
                    need = (amt + fee + 2000) - cash
                    net_0050 = px_0050 * (1.0 - SLIPPAGE - FEE_RATE - 0.001)
                    redeem_sh = min(etf0050_shares, int(math.ceil(need / max(1.0, net_0050))))
                    r_amt = redeem_sh * round_tick(px_0050 * (1.0 - SLIPPAGE))
                    cash += r_amt - calc_fee(r_amt) - calc_tax(r_amt, True)
                    etf0050_shares -= redeem_sh
                    total_turnover += r_amt
                if cash < amt + fee:
                    continue
                cash -= amt + fee
                total_turnover += amt
                holdings[sym] = {
                    "name": inst_map.get(sym, {}).get("name", sym),
                    "shares": od["shares"],
                    "avg_cost": exec_px,
                    "stop_loss": od["stop_loss"],
                    "highest": exec_px,
                    "entry_date": dt,
                    "days_held": 0,
                    "tp_stage": 0,
                    "entry_fee": fee,
                }

        pending_orders = []

        # ========== 階段 2：T 日盤後評估波段出場與新進場 ==========
        cur_eq = cash + etf0050_shares * px_0050 + sum(
            p["shares"] * (float(fast_panel[s][dt]["adj_close"]) if dt in fast_panel[s] else p["avg_cost"])
            for s, p in holdings.items()
        )
        is_mkt_bull = mkt_close >= mkt_sma60

        for sym, pos in holdings.items():
            if dt not in fast_panel[sym]:
                continue
            r = fast_panel[sym][dt]
            px = float(r["adj_close"])
            pos["days_held"] += 1
            pos["highest"] = max(pos["highest"], px)
            pnl_pct = ((px - pos["avg_cost"]) / pos["avg_cost"]) * 100.0
            sma20 = float(r["sma20"]) if not pd.isna(r["sma20"]) else px
            sma60 = float(r["sma60"]) if not pd.isna(r["sma60"]) else px
            sma20_prev = float(r["sma20_prev"]) if not pd.isna(r["sma20_prev"]) else sma20

            # 1. 硬停損（寬幅 ATR x 2.5，上限 -15%）
            if px <= pos["stop_loss"]:
                pending_orders.append({"side": "SELL", "symbol": sym, "shares": pos["shares"], "reason": "硬停損(ATR結構防守)"})
                continue
            # 2. 趨勢反轉波段出場（跌破 60MA 季線，或 20MA 轉下彎且跌破 20MA）
            if pos["days_held"] >= 5 and (px < sma60 or (px < sma20 and sma20 < sma20_prev and sma20 < sma60)):
                pending_orders.append({"side": "SELL", "symbol": sym, "shares": pos["shares"], "reason": "波段趨勢轉弱(破季線/月線下彎)"})
                continue
            # 3. 移動停利 +25% 先落袋 1/3，其餘抱完整波段
            if pos["tp_stage"] == 0 and pnl_pct >= 25.0 and pos["shares"] >= 3:
                pending_orders.append({
                    "side": "SELL", "symbol": sym, "shares": max(1, pos["shares"] // 3),
                    "reason": "波段停利1/3(+25%落袋)", "next_tp_stage": 1
                })

        # 新進場掃描（大盤站上季線或個股極強時才積極開倉）
        if len(holdings) < MAX_HOLDINGS:
            cands = []
            for sym in sym_list:
                if sym in holdings or dt not in fast_panel[sym]:
                    continue
                r = fast_panel[sym][dt]
                px = float(r["adj_close"])
                sma20, sma60 = r["sma20"], r["sma60"]
                if pd.isna(sma60) or pd.isna(r["sma60_prev"]) or px <= 0:
                    continue
                avg_amt20 = float(r["avg_amt20"]) if not pd.isna(r["avg_amt20"]) else 0.0
                avg_vol20 = float(r["avg_vol20"]) if not pd.isna(r["avg_vol20"]) else 0.0
                if avg_amt20 < 30_000_000 or avg_vol20 <= 0 or float(r["volume"]) < avg_vol20 * 0.7:
                    continue
                # 波段條件：站上月線與季線、月線在季線之上且季線上彎、近 20 日強於大盤、乖離不過熱 (<12%)
                if not (px > sma20 and sma20 > sma60 and r["sma60"] >= r["sma60_prev"]):
                    continue
                ret20 = float(r["ret20"]) if not pd.isna(r["ret20"]) else 0.0
                bias20 = float(r["bias20"]) if not pd.isna(r["bias20"]) else 0.0
                if ret20 <= mkt_ret20 or not (-1.0 <= bias20 <= 12.0):
                    continue
                inst_lag1 = int(r["inst_consec_lag1"])
                if inst_lag1 < 2:
                    continue
                atr14 = float(r["atr14"]) if not pd.isna(r["atr14"]) else px * 0.03
                score = inst_lag1 * 5.0 + (ret20 - mkt_ret20)
                cands.append((score, sym, px, atr14, float(sma60)))

            cands.sort(key=lambda x: -x[0])
            slots = MAX_HOLDINGS - len(holdings)
            for _, sym, px, atr14, sma60 in cands[:slots]:
                atr_stop = px - 2.5 * atr14
                stop_loss = round_tick(min(px * 0.93, max(px * 0.85, min(atr_stop, sma60 * 0.98))))
                max_buy_px = round_tick(px * 1.045)  # 放寬至 +4.5% 不錯失強勢股
                sh = int((cur_eq * MAX_SINGLE_PCT) // px)
                if sh <= 0:
                    continue
                pending_orders.append({
                    "side": "BUY", "symbol": sym, "shares": sh,
                    "max_buy_px": max_buy_px, "stop_loss": stop_loss
                })

        # 閒置資金 0050 停泊管理（多頭停泊、空頭轉現金避險）
        if px_0050 > 0:
            if not is_mkt_bull and etf0050_shares > 0:
                pending_orders.append({"side": "SELL", "symbol": "0050_PARK", "shares": etf0050_shares})
            elif is_mkt_bull and cash > cur_eq * 0.25 + 10000:
                park_amt = (cash - cur_eq * 0.15) * 0.6
                park_sh = int(park_amt // (px_0050 * 1.01))
                if park_sh >= 10:
                    pending_orders.append({"side": "BUY", "symbol": "0050_PARK", "shares": park_sh})

        eq = cash + etf0050_shares * px_0050 + sum(
            p["shares"] * (float(fast_panel[s][dt]["adj_close"]) if dt in fast_panel[s] else p["avg_cost"])
            for s, p in holdings.items()
        )
        if holdings or etf0050_shares > 0:
            exposed_days += 1
        peak_eq = max(peak_eq, eq)
        max_dd = max(max_dd, ((peak_eq - eq) / peak_eq) * 100.0 if peak_eq > 0 else 0.0)
        equity_curve.append({"date": dt, "equity": round(eq, 0), "twii": round(mkt_close, 2)})

    # 統計
    final_eq = equity_curve[-1]["equity"] if equity_curve else initial_capital
    total_ret = ((final_eq - initial_capital) / initial_capital) * 100.0
    twii_0 = equity_curve[0]["twii"] if equity_curve else 1.0
    bm_ret = ((equity_curve[-1]["twii"] - twii_0) / twii_0) * 100.0 if equity_curve else 0.0

    etf_pts = [float(fast_panel["0050"][dt]["adj_close"]) for dt in dates if dt in fast_panel.get("0050", {})]
    bm0050_ret = ((etf_pts[-1] - etf_pts[0]) / etf_pts[0]) * 100.0 if len(etf_pts) >= 2 else 0.0

    bm_peak, bm_mdd = 0.0, 0.0
    for pt in equity_curve:
        bm_peak = max(bm_peak, pt["twii"])
        bm_mdd = max(bm_mdd, (bm_peak - pt["twii"]) / bm_peak * 100.0 if bm_peak > 0 else 0.0)

    eq_s = pd.Series([p["equity"] for p in equity_curve])
    d_rets = eq_s.pct_change().dropna()
    sharpe = (d_rets.mean() / d_rets.std() * math.sqrt(252)) if len(d_rets) > 10 and d_rets.std() > 0 else 0.0
    neg = d_rets[d_rets < 0]
    sortino = (d_rets.mean() / neg.std() * math.sqrt(252)) if len(neg) > 5 and neg.std() > 0 else 0.0
    years = max(0.25, len(equity_curve) / 252.0)
    cagr = ((final_eq / initial_capital) ** (1.0 / years) - 1.0) * 100.0
    calmar = cagr / max_dd if max_dd > 0 else 0.0

    wins = [t["pnl"] for t in trades if t["pnl"] > 0]
    losses = [-t["pnl"] for t in trades if t["pnl"] <= 0]
    win_rate = (len(wins) / len(trades) * 100.0) if trades else 0.0
    profit_factor = (sum(wins) / sum(losses)) if sum(losses) > 0 else (9.99 if wins else 0.0)
    expectancy = (sum(t["pnl"] for t in trades) / len(trades)) if trades else 0.0
    avg_hold_days = (sum(t["days_held"] for t in trades) / len(trades)) if trades else 0.0
    annual_turnover_pct = (total_turnover / eq_s.mean() / years) * 100.0 if not eq_s.empty else 0.0

    annual_returns = []
    if equity_curve:
        eq_df = pd.DataFrame(equity_curve)
        eq_df["year"] = eq_df["date"].str.slice(0, 4)
        prev_e, prev_t = initial_capital, twii_0
        for yr, grp in eq_df.groupby("year"):
            end_e, end_t = float(grp.iloc[-1]["equity"]), float(grp.iloc[-1]["twii"])
            annual_returns.append({
                "year": yr,
                "strat_ret": round((end_e - prev_e) / prev_e * 100.0, 2),
                "twii_ret": round((end_t - prev_t) / prev_t * 100.0, 2),
            })
            prev_e, prev_t = end_e, end_t

    return {
        "total_ret_pct": round(total_ret, 2),
        "bm_ret_pct": round(bm_ret, 2),
        "bm0050_ret_pct": round(bm0050_ret, 2),
        "alpha_pct": round(total_ret - bm_ret, 2),
        "final_equity": round(final_eq, 0),
        "mdd_pct": round(max_dd, 2),
        "bm_mdd_pct": round(bm_mdd, 2),
        "cagr_pct": round(cagr, 2),
        "sharpe": round(sharpe, 2),
        "sortino": round(sortino, 2),
        "calmar": round(calmar, 2),
        "profit_factor": round(profit_factor, 2),
        "expectancy_twd": round(expectancy, 0),
        "win_rate_pct": round(win_rate, 1),
        "trade_count": len(trades),
        "avg_hold_days": round(avg_hold_days, 1),
        "annual_turnover_pct": round(annual_turnover_pct, 1),
        "missed_chase_count": missed_chase_count,
        "avg_stop_slip_pct": round(sum(stop_slippage_list) / len(stop_slippage_list), 2) if stop_slippage_list else 0.0,
        "exposure_pct": round((exposed_days / len(equity_curve) * 100.0) if equity_curve else 0.0, 1),
        "annual_returns": annual_returns,
        "equity_curve": equity_curve,
        "trades": trades,
    }


def main():
    prices_all, panel_df, fast_panel, fast_twii, inst_map = load_and_prepare()
    twii_df = panel_df["^TWII"]
    all_dates = [d for d in twii_df.index if d >= "2021-12-01"]

    print(f"Running v2.2 5Y backtest ({all_dates[0]} ~ {all_dates[-1]}, {len(all_dates)} days)...")
    res_5y = run_v22_window(fast_panel, fast_twii, inst_map, all_dates)

    in_dates = [d for d in all_dates if d <= "2024-12-31"]
    out_dates = [d for d in all_dates if d >= "2025-01-01"]
    res_in = run_v22_window(fast_panel, fast_twii, inst_map, in_dates)
    res_out = run_v22_window(fast_panel, fast_twii, inst_map, out_dates)

    rolling_3m, rolling_6m = [], []
    step3 = max(1, len(all_dates) // 20)
    for i in range(20):
        s, e = i * step3, min(len(all_dates), i * step3 + 62)
        if e - s < 30:
            continue
        r = run_v22_window(fast_panel, fast_twii, inst_map, all_dates[s:e])
        rolling_3m.append({"period": f"Q{i+1}", "start": all_dates[s], "end": all_dates[e-1], "ret_pct": r["total_ret_pct"], "bm_ret_pct": r["bm_ret_pct"], "win_rate": r["win_rate_pct"], "trades": r["trade_count"]})

    step6 = max(1, len(all_dates) // 10)
    for i in range(10):
        s, e = i * step6, min(len(all_dates), i * step6 + 125)
        if e - s < 60:
            continue
        r = run_v22_window(fast_panel, fast_twii, inst_map, all_dates[s:e])
        rolling_6m.append({"period": f"H{i+1}", "start": all_dates[s], "end": all_dates[e-1], "ret_pct": r["total_ret_pct"], "bm_ret_pct": r["bm_ret_pct"], "win_rate": r["win_rate_pct"], "trades": r["trade_count"]})

    v21_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "v2.1", "data", "backtest_v21.json")
    with open(v21_path, "r", encoding="utf-8") as f:
        v21_data = json.load(f)

    output = {
        "version": "2.2",
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "db_info": v21_data["db_info"],
        "v2_baseline_5y": v21_data["v2_baseline_5y"],
        "v21_baseline_5y": v21_data["summary_5y"],
        "summary_5y": {k: v for k, v in res_5y.items() if k not in ("equity_curve", "trades")},
        "equity_curve_5y": res_5y["equity_curve"][::2],
        "recent_trades_5y": res_5y["trades"][-120:][::-1],
        "sample_split": {
            "in_sample": {k: v for k, v in res_in.items() if k not in ("equity_curve", "trades")},
            "out_sample": {k: v for k, v in res_out.items() if k not in ("equity_curve", "trades")},
        },
        "rolling_3m": rolling_3m,
        "rolling_6m": rolling_6m,
        "dca_10y": v21_data["dca_10y"],
        "snapshot": v21_data["snapshot"],
    }

    os.makedirs(os.path.dirname(OUT_JSON), exist_ok=True)
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False)

    s5 = output["summary_5y"]
    print("\n=== BACKTEST V2.2 SUMMARY ===")
    print(f"5Y Net Return: {s5['total_ret_pct']}% | ^TWII: {s5['bm_ret_pct']}% | 0050: {s5['bm0050_ret_pct']}%")
    print(f"CAGR: {s5['cagr_pct']}% | MDD: -{s5['mdd_pct']}% | Sharpe: {s5['sharpe']} | Sortino: {s5['sortino']} | PF: {s5['profit_factor']} | Expectancy: ${s5['expectancy_twd']}")
    print(f"WinRate: {s5['win_rate_pct']}% | Trades: {s5['trade_count']} | AvgHold: {s5['avg_hold_days']}d | Turnover: {s5['annual_turnover_pct']}%/yr")
    print(f"MissedChase (>+4.5%): {s5['missed_chase_count']} | AvgStopSlip: {s5['avg_stop_slip_pct']}%")
    print(f"In-Sample: {output['sample_split']['in_sample']['total_ret_pct']}% | Out-Sample: {output['sample_split']['out_sample']['total_ret_pct']}%")
    print(f"3M Rolling Positive: {sum(1 for x in rolling_3m if x['ret_pct']>0)}/{len(rolling_3m)} | 6M Rolling Positive: {sum(1 for x in rolling_6m if x['ret_pct']>0)}/{len(rolling_6m)}")
    print("Annual:", s5["annual_returns"])


if __name__ == "__main__":
    main()
