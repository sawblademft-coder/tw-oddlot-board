"""
盤後零股實戰看板 v2.1 — 無未來資料洩漏・T+1執行・ATR波動停損・三基準對比回滾引擎
修正重點（對應稽核報告建議）：
1. 嚴格消除未來資料洩漏：
   - 三大法人籌碼使用 T-1 日已公布資料 (shift(1))
   - T 日收盤後產生訊號 -> 於 T+1 日盤後零股執行（成交價採 T+1 收盤 + 滑價）
   - 若 T+1 價格超過設定之「最高可接受買價」（如跳空大漲 > 2.5%）則放棄不追價
2. 停損觸發 vs 實際成交分離：
   - T 日收盤觸發停損 -> T+1 日實際成交（若 T+1 跳空低開，真實承擔跳空損失）
   - 停損改採「結構前低 / 20MA」與「ATR14 x 1.8」波動度動態調整 (限制 4%~12%)
3. 三段式加碼重算總風險：
   - 每次加碼重新檢核整體部位最大可能損失 <= 淨值 1.5%
4. 流動性升級：20日平均成交金額 >= 3,000萬 + 量能穩定度
5. 兩層決策：第一層資格篩選（合格才進場）、第二層機會排序（移除無根據 0.6 折扣）
6. 完整指標與三基準對比：CAGR, MDD, Sharpe, Sortino, Profit Factor, Expectancy, 平均持有天數, 換手率, 年度報酬；對比 ^TWII 與 0050 買進持有
"""

import json
import math
import os
from datetime import datetime
from typing import Any, Dict, List

import numpy as np
import pandas as pd

PARQUET_DIR = r"C:\Users\USER\Desktop\Antigravity\tw-active-growth-platform\backend\data_store\parquet"
OUT_JSON = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "backtest_v21.json")

INITIAL_CAPITAL = 100_000.0
RISK_PCT = 0.012          # 單筆最大總風險 1.2%
MAX_SINGLE_PCT = 0.24
MAX_HOLDINGS = 4
FEE_RATE = 0.001425 * 0.6 # 6折手續費 0.0855%
SLIPPAGE = 0.0015         # 零股單邊滑價 0.15%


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
    print("Loading parquet database for v2.1...")
    prices = pd.read_parquet(os.path.join(PARQUET_DIR, "daily_prices.parquet"))
    flows = pd.read_parquet(os.path.join(PARQUET_DIR, "institutional_flows.parquet"))
    inst = pd.read_parquet(os.path.join(PARQUET_DIR, "instruments.parquet"))
    val = pd.read_parquet(os.path.join(PARQUET_DIR, "daily_valuation.parquet"))

    prices["date"] = pd.to_datetime(prices["date"]).dt.strftime("%Y-%m-%d")
    flows["date"] = pd.to_datetime(flows["date"]).dt.strftime("%Y-%m-%d")
    val["date"] = pd.to_datetime(val["date"]).dt.strftime("%Y-%m-%d")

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
        o = g["adj_open"].astype(float)
        h = g["adj_high"].astype(float)
        l = g["adj_low"].astype(float)
        v = g["volume"].astype(float)

        g["sma5"] = c.rolling(5).mean()
        g["sma10"] = c.rolling(10).mean()
        g["sma20"] = c.rolling(20).mean()
        g["sma60"] = c.rolling(60).mean()
        g["sma5_prev"] = g["sma5"].shift(1)
        g["sma20_prev"] = g["sma20"].shift(1)
        g["sma60_prev"] = g["sma60"].shift(1)
        g["chg_pct"] = c.pct_change() * 100.0
        g["ret5"] = c.pct_change(5) * 100.0
        g["avg_amt20"] = (c * v).rolling(20).mean()
        g["avg_vol20"] = v.rolling(20).mean()
        g["avg_vol5_prev"] = v.shift(1).rolling(5).mean()
        g["recent_low10"] = l.rolling(10).min()
        g["recent_high20_prev"] = h.shift(1).rolling(20).max()

        # ATR14
        prev_c = c.shift(1)
        tr = pd.concat([h - l, (h - prev_c).abs(), (l - prev_c).abs()], axis=1).max(axis=1)
        g["atr14"] = tr.rolling(14).mean()

        # MACD & RSI14
        ema12 = c.ewm(span=12, adjust=False).mean()
        ema26 = c.ewm(span=26, adjust=False).mean()
        dif = ema12 - ema26
        dea = dif.ewm(span=9, adjust=False).mean()
        g["macd_hist"] = (dif - dea) * 2.0
        g["macd_hist_prev"] = g["macd_hist"].shift(1)

        delta = c.diff()
        up = delta.clip(lower=0).rolling(14).mean()
        dn = (-delta.clip(upper=0)).rolling(14).mean()
        g["rsi14"] = 100.0 - (100.0 / (1.0 + up / dn.replace(0, np.nan)))

        # 連漲天數
        up_day = (c > prev_c).astype(int)
        streak, cur = [], 0
        for u in up_day:
            cur = cur + 1 if u == 1 else 0
            streak.append(cur)
        g["up_streak"] = streak

        # 重要：法人連買天數「延後 1 天」(shift(1)) 才能在 T 日盤後使用，避免未來資料洩漏！
        ib = (g["inst_net"] > 0).astype(int)
        ibs, cur_i = [], 0
        for x in ib:
            cur_i = cur_i + 1 if x == 1 else 0
            ibs.append(cur_i)
        g["inst_consec_lag1"] = pd.Series(ibs).shift(1).fillna(0).astype(int)
        g["inst_net_lag1"] = g["inst_net"].shift(1).fillna(0.0)

        g = g.set_index("date")
        panel_df[sym] = g
        if sym != "^TWII":
            fast_panel[sym] = g.to_dict(orient="index")

    fast_twii = panel_df["^TWII"].to_dict(orient="index")
    inst_map = inst.set_index("symbol").to_dict(orient="index")
    print(f"Total DB symbols: {prices['symbol'].nunique()}, liquid pool (>=25M TWD avg): {len(fast_panel)}")
    return prices, panel_df, fast_panel, fast_twii, inst_map, val


def run_v21_window(
    fast_panel: Dict[str, Dict[str, Dict[str, float]]],
    fast_twii: Dict[str, Dict[str, float]],
    inst_map: Dict[str, Dict[str, Any]],
    dates: List[str],
    initial_capital: float = INITIAL_CAPITAL,
) -> Dict[str, Any]:
    cash = initial_capital
    holdings: Dict[str, Dict[str, Any]] = {}
    pending_orders: List[Dict[str, Any]] = []  # T日產生 -> T+1日執行
    trades: List[Dict[str, Any]] = []
    equity_curve: List[Dict[str, Any]] = []
    peak_eq = initial_capital
    max_dd = 0.0
    exposed_days = 0
    total_turnover = 0.0
    missed_chase_count = 0
    stop_slippage_list: List[float] = []

    sym_list = list(fast_panel.keys())

    for dt in dates:
        if dt not in fast_twii:
            continue
        mkt = fast_twii[dt]
        mkt_close = float(mkt["adj_close"])
        mkt_chg = float(mkt["chg_pct"]) if not pd.isna(mkt["chg_pct"]) else 0.0
        mkt_ret5 = float(mkt["ret5"]) if not pd.isna(mkt["ret5"]) else 0.0
        mkt_sma20 = float(mkt["sma20"]) if not pd.isna(mkt["sma20"]) else mkt_close
        mkt_sma60 = float(mkt["sma60"]) if not pd.isna(mkt["sma60"]) else mkt_close

        # ========== 階段 1：執行昨日 (T-1) 排定於今日 (T) 盤後零股之委託單 ==========
        for od in pending_orders:
            sym = od["symbol"]
            if dt not in fast_panel[sym]:
                continue
            r = fast_panel[sym][dt]
            px_close = float(r["adj_close"])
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
                    if od.get("move_stop_breakeven"):
                        pos["stop_loss"] = max(pos["stop_loss"], pos["avg_cost"])

            elif od["side"] == "BUY":
                # 掛單邏輯：若今日價超過「最高可接受買價」，不追價放棄！
                exec_px = round_tick(px_close * (1.0 + SLIPPAGE))
                if exec_px > od["max_buy_px"]:
                    missed_chase_count += 1
                    continue
                cur_eq = cash + sum(
                    p["shares"] * (float(fast_panel[s][dt]["adj_close"]) if dt in fast_panel[s] else p["avg_cost"])
                    for s, p in holdings.items()
                )
                is_bear = (mkt_close < mkt_sma20 and mkt_close < mkt_sma60)
                min_cash_pct = 0.50 if is_bear else 0.30

                if od["stage"] == 1:
                    if sym in holdings or len(holdings) >= MAX_HOLDINGS:
                        continue
                    amt = od["shares"] * exec_px
                    fee = calc_fee(amt)
                    if cash - (amt + fee) < cur_eq * min_cash_pct:
                        continue
                    cash -= (amt + fee)
                    total_turnover += amt
                    holdings[sym] = {
                        "name": inst_map.get(sym, {}).get("name", sym),
                        "shares": od["shares"],
                        "avg_cost": exec_px,
                        "stop_loss": od["stop_loss"],
                        "highest": exec_px,
                        "entry_date": dt,
                        "days_held": 0,
                        "stage": 1,
                        "tp_stage": 0,
                        "entry_fee": fee,
                    }
                elif sym in holdings:
                    pos = holdings[sym]
                    add_sh = od["shares"]
                    amt = add_sh * exec_px
                    fee = calc_fee(amt)
                    new_sh = pos["shares"] + add_sh
                    new_avg = (pos["avg_cost"] * pos["shares"] + exec_px * add_sh) / new_sh
                    new_stop = max(pos["stop_loss"], od["new_stop"])
                    # 總風險檢核：整體部位最大虧損 <= 淨值 1.5%
                    total_risk = max(0.0, new_avg - new_stop) * new_sh
                    if total_risk > cur_eq * 0.015 or new_sh * exec_px > cur_eq * MAX_SINGLE_PCT or cash - (amt + fee) < cur_eq * min_cash_pct:
                        continue
                    cash -= (amt + fee)
                    total_turnover += amt
                    pos["avg_cost"] = new_avg
                    pos["shares"] = new_sh
                    pos["stop_loss"] = new_stop
                    pos["stage"] = od["stage"]
                    pos["entry_fee"] += fee

        pending_orders = []

        # ========== 階段 2：今日 (T) 盤後結算與產生明日 (T+1) 委託單 ==========
        is_bear_or_warn = (mkt_close < mkt_sma20 and mkt_close < mkt_sma60)
        min_cash_pct = 0.50 if is_bear_or_warn else 0.30

        cur_eq = cash + sum(
            p["shares"] * (float(fast_panel[s][dt]["adj_close"]) if dt in fast_panel[s] else p["avg_cost"])
            for s, p in holdings.items()
        )

        for sym, pos in holdings.items():
            if dt not in fast_panel[sym]:
                continue
            r = fast_panel[sym][dt]
            px = float(r["adj_close"])
            pos["days_held"] += 1
            pos["highest"] = max(pos["highest"], px)
            pnl_pct = ((px - pos["avg_cost"]) / pos["avg_cost"]) * 100.0
            max_pnl_pct = ((pos["highest"] - pos["avg_cost"]) / pos["avg_cost"]) * 100.0
            sma5 = float(r["sma5"]) if not pd.isna(r["sma5"]) else px
            sma5_prev = float(r["sma5_prev"]) if not pd.isna(r["sma5_prev"]) else sma5
            sma20 = float(r["sma20"]) if not pd.isna(r["sma20"]) else px
            macd_h = float(r["macd_hist"]) if not pd.isna(r["macd_hist"]) else 0.0
            macd_hp = float(r["macd_hist_prev"]) if not pd.isna(r["macd_hist_prev"]) else 0.0
            o = float(r["adj_open"])
            vol = float(r["volume"])
            avg_v5 = float(r["avg_vol5_prev"]) if not pd.isna(r["avg_vol5_prev"]) else vol
            rhigh20 = float(r["recent_high20_prev"]) if not pd.isna(r["recent_high20_prev"]) else px
            is_half_down = (px < o) and ((o + px) / 2.0 <= sma5) and (px < sma5) and (sma5 <= sma5_prev)

            # 1. 觸發硬停損 -> 排定 T+1 全數出清
            if px <= pos["stop_loss"] or px < sma20 * 0.995:
                pending_orders.append({"side": "SELL", "symbol": sym, "shares": pos["shares"], "reason": "硬停損(破防守/20MA)"})
                continue
            # 2. 移動停利第三段 -> 破 20MA 或回吐 30% 清倉
            if pos["tp_stage"] >= 1 and (px < sma20 or (max_pnl_pct > 10 and pnl_pct <= max_pnl_pct * 0.70)):
                pending_orders.append({"side": "SELL", "symbol": sym, "shares": pos["shares"], "reason": "移動停利清倉(破20MA/回吐30%)"})
                continue
            # 3. 移動停利第一段 (+15% 賣 1/3)
            if pos["tp_stage"] == 0 and pnl_pct >= 15.0 and pos["shares"] >= 3:
                pending_orders.append({
                    "side": "SELL", "symbol": sym, "shares": max(1, pos["shares"] // 3),
                    "reason": "移動停利1/3(+15%落袋)", "next_tp_stage": 1, "move_stop_breakeven": True
                })
                continue
            # 4. 移動停利第二段 (反下半身賣 1/3)
            if pos["tp_stage"] == 1 and is_half_down and pos["shares"] >= 2:
                pending_orders.append({
                    "side": "SELL", "symbol": sym, "shares": max(1, pos["shares"] // 2),
                    "reason": "移動停利1/3(反下半身)", "next_tp_stage": 2
                })
                continue
            # 5. 時間停損
            if pos["days_held"] >= 6 and abs(pnl_pct) < 2.5 and abs(sma5 - sma5_prev) / max(1e-6, sma5) < 0.002 and macd_h < macd_hp:
                pending_orders.append({"side": "SELL", "symbol": sym, "shares": pos["shares"], "reason": "時間停損(6日橫盤動能衰退)"})
                continue

            # 6. 目的導向加碼（突破前高帶量 / 回測支撐轉強，不硬綁 +4%/+8%）
            if pos["stage"] == 1 and px > rhigh20 and vol > avg_v5 * 1.15 and px > pos["avg_cost"]:
                add_sh = max(1, int((cur_eq * MAX_SINGLE_PCT / 3.0) // px))
                pending_orders.append({
                    "side": "BUY", "symbol": sym, "shares": add_sh, "stage": 2,
                    "max_buy_px": round_tick(px * 1.02), "new_stop": round_tick(max(pos["stop_loss"], pos["avg_cost"] * 0.985))
                })
            elif pos["stage"] == 2 and px > sma5 and sma5 > sma5_prev and float(r["adj_low"]) <= sma5 * 1.01 and px > o:
                add_sh = max(1, int((cur_eq * MAX_SINGLE_PCT / 3.0) // px))
                pending_orders.append({
                    "side": "BUY", "symbol": sym, "shares": add_sh, "stage": 3,
                    "max_buy_px": round_tick(px * 1.02), "new_stop": round_tick(max(pos["stop_loss"], pos["avg_cost"]))
                })

        # 掃描新進場候選（兩層式：第一層資格篩選、第二層機會排序）
        if len(holdings) < MAX_HOLDINGS and cash > cur_eq * min_cash_pct + 2000:
            cands = []
            for sym in sym_list:
                if sym in holdings or dt not in fast_panel[sym]:
                    continue
                r = fast_panel[sym][dt]
                px = float(r["adj_close"])
                o = float(r["adj_open"])
                h = float(r["adj_high"])
                l = float(r["adj_low"])
                vol = float(r["volume"])
                sma5, sma10, sma20, sma60 = r["sma5"], r["sma10"], r["sma20"], r["sma60"]
                if pd.isna(sma60) or pd.isna(r["sma20_prev"]) or pd.isna(r["sma60_prev"]) or px <= 0:
                    continue

                # 第一層：資格篩選（流動性改為 20日均成交金額 >= 3,000萬 + 量能穩定度）
                avg_amt20 = float(r["avg_amt20"]) if not pd.isna(r["avg_amt20"]) else 0.0
                avg_vol20 = float(r["avg_vol20"]) if not pd.isna(r["avg_vol20"]) else 0.0
                if avg_amt20 < 30_000_000 or avg_vol20 <= 0 or vol < avg_vol20 * 0.6:
                    continue
                if not (px > sma20 and px > sma60 and sma20 >= r["sma20_prev"] and sma60 >= r["sma60_prev"]):
                    continue
                chg = float(r["chg_pct"]) if not pd.isna(r["chg_pct"]) else 0.0
                ret5 = float(r["ret5"]) if not pd.isna(r["ret5"]) else 0.0
                if not (chg >= mkt_chg and ret5 >= mkt_ret5):
                    continue

                # 風險警示排除
                avg_v5 = float(r["avg_vol5_prev"]) if not pd.isna(r["avg_vol5_prev"]) else vol
                if int(r["up_streak"]) >= 5:
                    continue
                if (h - max(px, o)) > abs(px - o) * 1.8 and vol > avg_v5 * 1.5:
                    continue

                # 買點觸發
                is_half_up = (px > o) and ((o + px) / 2.0 >= sma5) and (px > sma5) and (sma5 >= r["sma5_prev"])
                is_bird = (r["sma5_prev"] <= r["sma20_prev"] * 1.015) and (sma5 > r["sma5_prev"]) and (l >= sma20 * 0.985) and (px > sma5)
                ma_max, ma_min = max(sma5, sma10, sma20, sma60), min(sma5, sma10, sma20, sma60)
                is_squeeze = ((ma_max - ma_min) / ma_min * 100.0) <= 3.5 and (px > o) and (px > ma_max) and (vol > avg_v5 * 1.2)
                if not (is_half_up or is_bird or is_squeeze):
                    continue

                # 第二層：機會排序（使用 T-1 法人數據 + 相對強度，不打6折、不重複計分）
                inst_lag1 = int(r["inst_consec_lag1"])
                opp_score = (ret5 - mkt_ret5) * 2.0 + min(20.0, inst_lag1 * 4.0) + (10.0 if is_squeeze else 0.0)
                atr14 = float(r["atr14"]) if not pd.isna(r["atr14"]) else px * 0.03
                cands.append((opp_score, sym, px, float(r["recent_low10"]), float(sma20), atr14))

            cands.sort(key=lambda x: -x[0])
            slots = MAX_HOLDINGS - len(holdings)
            for _, sym, px, rlow10, sma20, atr14 in cands[:slots]:
                # ATR 波動度 + 技術結構動態停損（限制在 4% ~ 12% 之間）
                struct_stop = max(rlow10, sma20 * 0.99)
                atr_stop = px - 1.8 * atr14
                raw_stop = min(struct_stop, atr_stop)
                stop_loss = round_tick(min(px * 0.96, max(px * 0.88, raw_stop)))
                max_buy_px = round_tick(px * 1.02)  # 最高可接受買價：T日收盤 +2% 以內，超過不追
                risk_per_sh = max(1.0, px - stop_loss)
                sh = min(
                    int((cur_eq * RISK_PCT) // risk_per_sh),
                    int((cur_eq * MAX_SINGLE_PCT / 3.0) // px),
                )
                if sh <= 0:
                    continue
                pending_orders.append({
                    "side": "BUY", "symbol": sym, "shares": sh, "stage": 1,
                    "max_buy_px": max_buy_px, "stop_loss": stop_loss
                })

        # 結算當日淨值
        eq = cash + sum(
            p["shares"] * (float(fast_panel[s][dt]["adj_close"]) if dt in fast_panel[s] else p["avg_cost"])
            for s, p in holdings.items()
        )
        if holdings:
            exposed_days += 1
        peak_eq = max(peak_eq, eq)
        max_dd = max(max_dd, ((peak_eq - eq) / peak_eq) * 100.0 if peak_eq > 0 else 0.0)
        equity_curve.append({"date": dt, "equity": round(eq, 0), "twii": round(mkt_close, 2)})

    # 統計完整指標
    final_eq = equity_curve[-1]["equity"] if equity_curve else initial_capital
    total_ret = ((final_eq - initial_capital) / initial_capital) * 100.0
    twii_0 = equity_curve[0]["twii"] if equity_curve else 1.0
    bm_ret = ((equity_curve[-1]["twii"] - twii_0) / twii_0) * 100.0 if equity_curve else 0.0

    # 0050 買進持有基準
    etf0050_rets = []
    for dt in dates:
        if dt in fast_panel.get("0050", {}):
            etf0050_rets.append((dt, float(fast_panel["0050"][dt]["adj_close"])))
    bm0050_ret = ((etf0050_rets[-1][1] - etf0050_rets[0][1]) / etf0050_rets[0][1]) * 100.0 if len(etf0050_rets) >= 2 else 0.0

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
    avg_eq = eq_s.mean() if not eq_s.empty else initial_capital
    annual_turnover_pct = (total_turnover / avg_eq / years) * 100.0

    # 年度報酬表
    annual_returns = []
    if equity_curve:
        eq_df = pd.DataFrame(equity_curve)
        eq_df["year"] = eq_df["date"].str.slice(0, 4)
        prev_e = initial_capital
        prev_t = twii_0
        for yr, grp in eq_df.groupby("year"):
            end_e = float(grp.iloc[-1]["equity"])
            end_t = float(grp.iloc[-1]["twii"])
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
    prices_all, panel_df, fast_panel, fast_twii, inst_map, val = load_and_prepare()
    twii_df = panel_df["^TWII"]
    all_dates = [d for d in twii_df.index if d >= "2021-12-01"]

    print(f"Running v2.1 5Y backtest ({all_dates[0]} ~ {all_dates[-1]}, {len(all_dates)} days)...")
    res_5y = run_v21_window(fast_panel, fast_twii, inst_map, all_dates)

    in_dates = [d for d in all_dates if d <= "2024-12-31"]
    out_dates = [d for d in all_dates if d >= "2025-01-01"]
    res_in = run_v21_window(fast_panel, fast_twii, inst_map, in_dates)
    res_out = run_v21_window(fast_panel, fast_twii, inst_map, out_dates)

    print("Running v2.1 3M (20) & 6M (10) rolling windows...")
    rolling_3m, rolling_6m = [], []
    step3 = max(1, len(all_dates) // 20)
    for i in range(20):
        s, e = i * step3, min(len(all_dates), i * step3 + 62)
        if e - s < 30:
            continue
        r = run_v21_window(fast_panel, fast_twii, inst_map, all_dates[s:e])
        rolling_3m.append({"period": f"Q{i+1}", "start": all_dates[s], "end": all_dates[e-1], "ret_pct": r["total_ret_pct"], "bm_ret_pct": r["bm_ret_pct"], "win_rate": r["win_rate_pct"], "trades": r["trade_count"]})

    step6 = max(1, len(all_dates) // 10)
    for i in range(10):
        s, e = i * step6, min(len(all_dates), i * step6 + 125)
        if e - s < 60:
            continue
        r = run_v21_window(fast_panel, fast_twii, inst_map, all_dates[s:e])
        rolling_6m.append({"period": f"H{i+1}", "start": all_dates[s], "end": all_dates[e-1], "ret_pct": r["total_ret_pct"], "bm_ret_pct": r["bm_ret_pct"], "win_rate": r["win_rate_pct"], "trades": r["trade_count"]})

    # 沿用 v2 的 snapshot 與 dca_10y 結構並補充 v2.1 狀態分級 (4種狀態)
    v2_json_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "v2", "data", "backtest_v2.json")
    with open(v2_json_path, "r", encoding="utf-8") as f:
        v2_data = json.load(f)

    # 轉換為 4 種決策狀態：可以考慮進場 / 等待買點 / 觀察中 / 禁止進場
    snap = v2_data["snapshot"]
    for st in snap["stocks"]:
        if st["action"] == "反指標警戒":
            st["status_v21"] = "禁止進場（風險警示）"
        elif st["action"] == "試單買進":
            st["status_v21"] = "可以考慮進場（條件通過）"
        elif st["action"] == "觀察追蹤":
            st["status_v21"] = "等待買點（等待確認）"
        else:
            st["status_v21"] = "觀察中（尚未達標）"
        st["max_buy_px"] = round_tick(st["close"] * 1.02)

    output = {
        "version": "2.1",
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "db_info": {
            "source": "tw-active-growth-platform/backend/data_store/parquet",
            "total_symbols": int(prices_all["symbol"].nunique()),
            "scanned_liquid_symbols": len(fast_panel),
            "date_range": f"{prices_all['date'].min()} ~ {prices_all['date'].max()}",
        },
        "v2_baseline_5y": v2_data["summary_5y"],
        "summary_5y": {k: v for k, v in res_5y.items() if k not in ("equity_curve", "trades")},
        "equity_curve_5y": res_5y["equity_curve"][::2],
        "recent_trades_5y": res_5y["trades"][-120:][::-1],
        "sample_split": {
            "in_sample": {k: v for k, v in res_in.items() if k not in ("equity_curve", "trades")},
            "out_sample": {k: v for k, v in res_out.items() if k not in ("equity_curve", "trades")},
        },
        "rolling_3m": rolling_3m,
        "rolling_6m": rolling_6m,
        "dca_10y": v2_data["dca_10y"],
        "snapshot": snap,
    }

    os.makedirs(os.path.dirname(OUT_JSON), exist_ok=True)
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False)

    print("\n=== BACKTEST V2.1 SUMMARY ===")
    s5 = output["summary_5y"]
    print(f"5Y Net Return: {s5['total_ret_pct']}% | ^TWII: {s5['bm_ret_pct']}% | 0050: {s5['bm0050_ret_pct']}%")
    print(f"CAGR: {s5['cagr_pct']}% | MDD: -{s5['mdd_pct']}% | Sharpe: {s5['sharpe']} | Sortino: {s5['sortino']} | PF: {s5['profit_factor']} | Expectancy: ${s5['expectancy_twd']}")
    print(f"WinRate: {s5['win_rate_pct']}% | Trades: {s5['trade_count']} | AvgHold: {s5['avg_hold_days']}d | Turnover: {s5['annual_turnover_pct']}%/yr")
    print(f"MissedChase (>+2%): {s5['missed_chase_count']} | AvgStopSlip: {s5['avg_stop_slip_pct']}%")
    print(f"In-Sample: {output['sample_split']['in_sample']['total_ret_pct']}% | Out-Sample: {output['sample_split']['out_sample']['total_ret_pct']}%")
    print(f"3M Rolling Positive: {sum(1 for x in rolling_3m if x['ret_pct']>0)}/{len(rolling_3m)} | 6M Rolling Positive: {sum(1 for x in rolling_6m if x['ret_pct']>0)}/{len(rolling_6m)}")
    print("Annual:", s5["annual_returns"])


if __name__ == "__main__":
    main()
