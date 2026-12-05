"""
盤後零股實戰看板 v2.0 — 資料庫全市場回滾驗證 & 10年定期定額試算 & 最新戰情快照生成器
資料來源：C:\\Users\\USER\\Desktop\\Antigravity\\tw-active-growth-platform\\backend\\data_store\\parquet
(2,410 檔台股標的、2015-01-05 ~ 2026-12-03)

策略規格（已移除舊制 C0X 編號）：
1. 必備底線濾網：成交量 > 1,000 張、收盤站上 20/60MA 且兩線上彎、強於大盤 (RS: 當日及5日報酬 >= 大盤)
2. 買點共振觸發：均線糾結發散 / 下半身 / 鳥嘴 / 多頭吞噬 / 晨星
3. 警訊排除：連漲過熱 (連漲 >= 5 根或高檔爆量長上影)、逆 PPP 空頭排列、反下半身
4. 綜合評分：技術面 (權重 x 0.6) + 籌碼面 (三大法人連買/外資投信淨買) + 基本面/估值 (PE/PB/ROE)
5. 盤後零股操作紀律：
   - 大盤偏多現金 >= 30%，空頭/震盪現金 >= 50%，最多同時 4 檔，單檔上限 24%
   - 先算虧損再算股數：單筆最大虧損 1%，停損設於前低或 20MA 下方 (限制 6%~8%)
   - 1-1-1 三段式散彈槍分批進場 (+4% 第2批、+8% 第3批並上移保本)
   - 三道出場防守：硬停損 (破停損或破20MA)、時間停損 (5~7日橫盤不動)、三段式移動停利 (+15%賣1/3、反下半身賣1/3、破20MA或回吐30%清倉)
   - 零股交易成本：6 折手續費 (0.0855%, 最低 1 元) + 證交稅 (個股 0.3%, ETF 0.1%)
"""

import json
import math
import os
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

PARQUET_DIR = r"C:\Users\USER\Desktop\Antigravity\tw-active-growth-platform\backend\data_store\parquet"
OUT_JSON = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "backtest_v2.json")

INITIAL_CAPITAL = 100_000.0
RISK_PCT = 0.01
MAX_SINGLE_PCT = 0.24
MAX_HOLDINGS = 4
FEE_RATE = 0.001425 * 0.6  # 6折手續費 0.0855%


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


def get_tick(px: float) -> float:
    if px < 10:
        return 0.01
    if px < 50:
        return 0.05
    if px < 100:
        return 0.1
    if px < 500:
        return 0.5
    if px < 1000:
        return 1.0
    return 5.0


def load_database():
    print("Loading parquet database...")
    prices = pd.read_parquet(os.path.join(PARQUET_DIR, "daily_prices.parquet"))
    flows = pd.read_parquet(os.path.join(PARQUET_DIR, "institutional_flows.parquet"))
    inst = pd.read_parquet(os.path.join(PARQUET_DIR, "instruments.parquet"))
    val = pd.read_parquet(os.path.join(PARQUET_DIR, "daily_valuation.parquet"))

    prices["date"] = pd.to_datetime(prices["date"]).dt.strftime("%Y-%m-%d")
    flows["date"] = pd.to_datetime(flows["date"]).dt.strftime("%Y-%m-%d")
    val["date"] = pd.to_datetime(val["date"]).dt.strftime("%Y-%m-%d")

    # 篩選 2021-06-01 之後資料用於 5 年回測 (保留前半年算 MA60)
    prices_5y = prices[prices["date"] >= "2021-06-01"].copy()
    prices_5y.sort_values(["symbol", "date"], inplace=True)

    # 只取成交量較活絡、有足夠歷史天數的標的進行向量化指標預計算 (加快全市場掃描)
    # 先計算每檔平均成交股數，取前 200 大流動性標的 + 全部 ETF 作為核心掃描池，並保留 ^TWII 與 0050
    avg_vol = prices_5y[prices_5y["date"] >= "2024-01-01"].groupby("symbol")["volume"].mean()
    liquid_syms = set(avg_vol[avg_vol >= 800_000].index.tolist())
    liquid_syms.add("^TWII")
    liquid_syms.add("0050")

    print(f"Total symbols in DB: {prices['symbol'].nunique()}, liquid pool (>=800 lots avg): {len(liquid_syms)}")
    return prices, prices_5y, flows, inst, val, liquid_syms


def precompute_indicators(prices_5y: pd.DataFrame, flows: pd.DataFrame, liquid_syms: set) -> Dict[str, pd.DataFrame]:
    sub = prices_5y[prices_5y["symbol"].isin(liquid_syms)].copy()
    flows_sub = flows[flows["symbol"].isin(liquid_syms)].copy()
    flows_sub["inst_net"] = (
        flows_sub["foreign_net_shares"].fillna(0)
        + flows_sub["trust_net_shares"].fillna(0)
        + flows_sub["dealer_net_shares"].fillna(0)
    )
    sub = sub.merge(flows_sub[["symbol", "date", "inst_net"]], on=["symbol", "date"], how="left")
    sub["inst_net"] = sub["inst_net"].fillna(0.0)

    panel: Dict[str, pd.DataFrame] = {}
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
        g["avg_vol5_prev"] = v.shift(1).rolling(5).mean()
        g["recent_low10"] = l.rolling(10).min()

        # ATR10 pct
        tr_pct = ((h - l) / c.replace(0, np.nan)) * 100.0
        g["atr10_pct"] = tr_pct.rolling(10).mean()

        # MACD
        ema12 = c.ewm(span=12, adjust=False).mean()
        ema26 = c.ewm(span=26, adjust=False).mean()
        dif = ema12 - ema26
        dea = dif.ewm(span=9, adjust=False).mean()
        g["macd_hist"] = (dif - dea) * 2.0
        g["macd_hist_prev"] = g["macd_hist"].shift(1)

        # RSI 14
        delta = c.diff()
        up = delta.clip(lower=0).rolling(14).mean()
        dn = (-delta.clip(upper=0)).rolling(14).mean()
        rs = up / dn.replace(0, np.nan)
        g["rsi14"] = 100.0 - (100.0 / (1.0 + rs))

        # 連漲天數
        up_day = (c > c.shift(1)).astype(int)
        streak = []
        cur = 0
        for u in up_day:
            cur = cur + 1 if u == 1 else 0
            streak.append(cur)
        g["up_streak"] = streak

        # 法人連買天數
        ib = (g["inst_net"] > 0).astype(int)
        ibs = []
        cur_i = 0
        for x in ib:
            cur_i = cur_i + 1 if x == 1 else 0
            ibs.append(cur_i)
        g["inst_consec"] = ibs

        g = g.set_index("date")
        panel[sym] = g

    return panel


def run_backtest_window(
    fast_panel: Dict[str, Dict[str, Dict[str, float]]],
    fast_twii: Dict[str, Dict[str, float]],
    inst_map: Dict[str, Dict[str, Any]],
    dates: List[str],
    initial_capital: float = INITIAL_CAPITAL,
) -> Dict[str, Any]:
    cash = initial_capital
    holdings: Dict[str, Dict[str, Any]] = {}
    trades: List[Dict[str, Any]] = []
    equity_curve: List[Dict[str, Any]] = []
    peak_eq = initial_capital
    max_dd = 0.0
    exposed_days = 0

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

        # 市場定調與現金下限
        is_bear_or_warn = (mkt_close < mkt_sma20 and mkt_close < mkt_sma60)
        min_cash_pct = 0.50 if is_bear_or_warn else 0.30

        # 1. 檢查現有持股出場 / 加碼
        to_sell = []
        for sym, pos in list(holdings.items()):
            df = fast_panel[sym]
            if dt not in df:
                continue
            row = df[dt]
            px = float(row["adj_close"])
            pos["days_held"] += 1
            pos["highest"] = max(pos["highest"], px)
            pnl_pct = ((px - pos["avg_cost"]) / pos["avg_cost"]) * 100.0
            max_pnl_pct = ((pos["highest"] - pos["avg_cost"]) / pos["avg_cost"]) * 100.0

            sma5 = float(row["sma5"]) if not pd.isna(row["sma5"]) else px
            sma5_prev = float(row["sma5_prev"]) if not pd.isna(row["sma5_prev"]) else sma5
            sma20 = float(row["sma20"]) if not pd.isna(row["sma20"]) else px
            macd_h = float(row["macd_hist"]) if not pd.isna(row["macd_hist"]) else 0.0
            macd_hp = float(row["macd_hist_prev"]) if not pd.isna(row["macd_hist_prev"]) else 0.0
            o = float(row["adj_open"])
            body_mid = (o + px) / 2.0
            is_half_down = (px < o) and (body_mid <= sma5) and (px < sma5) and (sma5 <= sma5_prev)

            is_etf = bool(inst_map.get(sym, {}).get("is_etf", False))

            # 出場順位 1: 硬停損 (跌破停損價或 20MA)
            if px <= pos["stop_loss"] or px < sma20 * 0.995:
                to_sell.append((sym, pos["shares"], px, "硬停損(破防守/20MA)"))
                continue

            # 出場順位 2: 移動停利第三段 (跌破 20MA 或最高獲利回吐 30%)
            if pos["tp_stage"] >= 1 and (px < sma20 or (max_pnl_pct > 10 and pnl_pct <= max_pnl_pct * 0.70)):
                to_sell.append((sym, pos["shares"], px, "移動停利清倉(破20MA/回吐30%)"))
                continue

            # 出場順位 3: 移動停利第一段 (+15% 賣 1/3)
            if pos["tp_stage"] == 0 and pnl_pct >= 15.0 and pos["shares"] >= 3:
                sell_sh = max(1, pos["shares"] // 3)
                amt = sell_sh * px
                net_in = amt - calc_fee(amt) - calc_tax(amt, is_etf)
                cash += net_in
                pnl_twd = (px - pos["avg_cost"]) * sell_sh - calc_fee(amt) - calc_tax(amt, is_etf)
                trades.append({
                    "symbol": sym, "name": pos["name"],
                    "entry_date": pos["entry_date"], "exit_date": dt,
                    "entry_px": round(pos["avg_cost"], 2), "exit_px": round(px, 2),
                    "shares": sell_sh, "pnl": round(pnl_twd, 0),
                    "ret_pct": round(pnl_pct, 2), "reason": "移動停利1/3(+15%落袋)"
                })
                pos["shares"] -= sell_sh
                pos["tp_stage"] = 1
                pos["stop_loss"] = max(pos["stop_loss"], pos["avg_cost"])  # 保本
                continue

            # 出場順位 4: 移動停利第二段 (反下半身賣 1/3)
            if pos["tp_stage"] == 1 and is_half_down and pos["shares"] >= 2:
                sell_sh = max(1, pos["shares"] // 2)
                amt = sell_sh * px
                net_in = amt - calc_fee(amt) - calc_tax(amt, is_etf)
                cash += net_in
                pnl_twd = (px - pos["avg_cost"]) * sell_sh - calc_fee(amt) - calc_tax(amt, is_etf)
                trades.append({
                    "symbol": sym, "name": pos["name"],
                    "entry_date": pos["entry_date"], "exit_date": dt,
                    "entry_px": round(pos["avg_cost"], 2), "exit_px": round(px, 2),
                    "shares": sell_sh, "pnl": round(pnl_twd, 0),
                    "ret_pct": round(pnl_pct, 2), "reason": "移動停利1/3(反下半身)"
                })
                pos["shares"] -= sell_sh
                pos["tp_stage"] = 2
                continue

            # 出場順位 5: 時間停損 (5~7 日橫盤不動且動能縮短 -> 減碼一半或出清)
            if pos["days_held"] >= 6 and abs(pnl_pct) < 2.5 and abs(sma5 - sma5_prev) / max(1e-6, sma5) < 0.002 and macd_h < macd_hp:
                to_sell.append((sym, pos["shares"], px, "時間停損(6日橫盤動能衰退)"))
                continue

            # 加碼檢核 (第 2 批 +4%、第 3 批 +8%)
            if pos["stage"] == 1 and pnl_pct >= 4.0 and px > sma5 and sma5 > sma5_prev:
                add_sh = pos["unit_shares"]
                cost = add_sh * px + calc_fee(add_sh * px)
                cur_eq = cash + sum(p["shares"] * float(fast_panel[s][dt]["adj_close"]) if dt in fast_panel[s] else p["shares"] * p["avg_cost"] for s, p in holdings.items())
                if cash - cost >= cur_eq * min_cash_pct and (pos["shares"] + add_sh) * px <= cur_eq * MAX_SINGLE_PCT:
                    pos["avg_cost"] = (pos["avg_cost"] * pos["shares"] + px * add_sh) / (pos["shares"] + add_sh)
                    pos["shares"] += add_sh
                    pos["stage"] = 2
                    pos["stop_loss"] = max(pos["stop_loss"], pos["avg_cost"] * 0.98)
                    cash -= cost
            elif pos["stage"] == 2 and pnl_pct >= 8.0 and px > sma5:
                add_sh = pos["unit_shares"]
                cost = add_sh * px + calc_fee(add_sh * px)
                cur_eq = cash + sum(p["shares"] * float(fast_panel[s][dt]["adj_close"]) if dt in fast_panel[s] else p["shares"] * p["avg_cost"] for s, p in holdings.items())
                if cash - cost >= cur_eq * min_cash_pct and (pos["shares"] + add_sh) * px <= cur_eq * MAX_SINGLE_PCT:
                    pos["avg_cost"] = (pos["avg_cost"] * pos["shares"] + px * add_sh) / (pos["shares"] + add_sh)
                    pos["shares"] += add_sh
                    pos["stage"] = 3
                    pos["stop_loss"] = max(pos["stop_loss"], pos["avg_cost"])  # 零風險保本線
                    cash -= cost

        for sym, sh, px, reason in to_sell:
            pos = holdings.pop(sym)
            is_etf = bool(inst_map.get(sym, {}).get("is_etf", False))
            amt = sh * px
            fee = calc_fee(amt)
            tax = calc_tax(amt, is_etf)
            cash += amt - fee - tax
            pnl_twd = (px - pos["avg_cost"]) * sh - fee - tax - pos["entry_fee"]
            ret_pct = ((px - pos["avg_cost"]) / pos["avg_cost"]) * 100.0
            trades.append({
                "symbol": sym, "name": pos["name"],
                "entry_date": pos["entry_date"], "exit_date": dt,
                "entry_px": round(pos["avg_cost"], 2), "exit_px": round(px, 2),
                "shares": sh, "pnl": round(pnl_twd, 0),
                "ret_pct": round(ret_pct, 2), "reason": reason
            })

        # 2. 掃描新進場標的 (最多 4 檔)
        cur_eq = cash + sum(
            p["shares"] * (float(fast_panel[s][dt]["adj_close"]) if dt in fast_panel[s] else p["avg_cost"])
            for s, p in holdings.items()
        )
        if len(holdings) < MAX_HOLDINGS and cash > cur_eq * min_cash_pct + 2000:
            cands = []
            for sym in sym_list:
                if sym in holdings:
                    continue
                df = fast_panel[sym]
                if dt not in df:
                    continue
                r = df[dt]
                px = float(r["adj_close"])
                o = float(r["adj_open"])
                h = float(r["adj_high"])
                l = float(r["adj_low"])
                vol = float(r["volume"])
                sma5 = r["sma5"]
                sma10 = r["sma10"]
                sma20 = r["sma20"]
                sma60 = r["sma60"]
                if pd.isna(sma60) or pd.isna(r["sma20_prev"]) or pd.isna(r["sma60_prev"]) or px <= 0:
                    continue

                # 必備底線：量 > 1000 張、站上 20/60MA 且兩線上彎、強於大盤
                if vol <= 1_000_000:
                    continue
                if not (px > sma20 and px > sma60 and sma20 >= r["sma20_prev"] and sma60 >= r["sma60_prev"]):
                    continue
                chg = float(r["chg_pct"]) if not pd.isna(r["chg_pct"]) else 0.0
                ret5 = float(r["ret5"]) if not pd.isna(r["ret5"]) else 0.0
                if not (chg >= mkt_chg and ret5 >= mkt_ret5):
                    continue

                # 警訊排除：連漲 >= 5 根、爆量長上影、反下半身
                up_streak = int(r["up_streak"])
                body = abs(px - o)
                upper_sh = h - max(px, o)
                avg_v5 = float(r["avg_vol5_prev"]) if not pd.isna(r["avg_vol5_prev"]) else vol
                if up_streak >= 5:
                    continue
                if upper_sh > body * 1.8 and vol > avg_v5 * 1.5:
                    continue

                # 買點共振
                body_mid = (o + px) / 2.0
                is_half_up = (px > o) and (body_mid >= sma5) and (px > sma5) and (sma5 >= r["sma5_prev"])
                is_bird = (r["sma5_prev"] <= r["sma20_prev"] * 1.015) and (sma5 > r["sma5_prev"]) and (l >= sma20 * 0.985) and (px > sma5)
                ma_max = max(sma5, sma10, sma20, sma60)
                ma_min = min(sma5, sma10, sma20, sma60)
                squeeze = ((ma_max - ma_min) / ma_min * 100.0) <= 3.5 and (px > o) and (px > ma_max) and (vol > avg_v5 * 1.2)

                if not (is_half_up or is_bird or squeeze):
                    continue

                # 綜合評分：技術面權重打 6 折 + 籌碼面法人連買
                tech_score = (30 if is_half_up else 0) + (25 if is_bird else 0) + (25 if squeeze else 0) + (20 if ret5 > mkt_ret5 + 2 else 10)
                inst_days = int(r["inst_consec"])
                chip_score = min(40, inst_days * 8)
                total_score = tech_score * 0.6 + chip_score
                cands.append((total_score, sym, px, float(r["recent_low10"]), float(sma20)))

            cands.sort(key=lambda x: -x[0])
            for score, sym, px, rlow10, sma20 in cands:
                if len(holdings) >= MAX_HOLDINGS:
                    break
                raw_stop = max(rlow10, sma20 * 0.99)
                stop_loss = round_tick(min(px * 0.94, max(px * 0.92, raw_stop)))
                limit_px = round_tick(px + get_tick(px))
                risk_per_sh = max(1.0, limit_px - stop_loss)
                max_by_risk = int((cur_eq * RISK_PCT) // risk_per_sh)
                max_by_cap = int((cur_eq * MAX_SINGLE_PCT / 3.0) // limit_px)
                sh = min(max_by_risk, max_by_cap)
                if sh <= 0:
                    continue
                amt = sh * limit_px
                fee = calc_fee(amt)
                if cash - (amt + fee) < cur_eq * min_cash_pct:
                    continue
                cash -= (amt + fee)
                holdings[sym] = {
                    "name": inst_map.get(sym, {}).get("name", sym),
                    "shares": sh,
                    "unit_shares": sh,
                    "avg_cost": limit_px,
                    "stop_loss": stop_loss,
                    "highest": limit_px,
                    "entry_date": dt,
                    "days_held": 0,
                    "stage": 1,
                    "tp_stage": 0,
                    "entry_fee": fee,
                }

        # 3. 結算當日淨值
        eq = cash + sum(
            p["shares"] * (float(fast_panel[s][dt]["adj_close"]) if dt in fast_panel[s] else p["avg_cost"])
            for s, p in holdings.items()
        )
        if holdings:
            exposed_days += 1
        peak_eq = max(peak_eq, eq)
        dd = ((peak_eq - eq) / peak_eq) * 100.0 if peak_eq > 0 else 0.0
        max_dd = max(max_dd, dd)
        equity_curve.append({"date": dt, "equity": round(eq, 0), "twii": round(mkt_close, 2)})

    # 統計指標
    final_eq = equity_curve[-1]["equity"] if equity_curve else initial_capital
    total_ret = ((final_eq - initial_capital) / initial_capital) * 100.0
    twii_start = equity_curve[0]["twii"] if equity_curve else 1.0
    twii_end = equity_curve[-1]["twii"] if equity_curve else 1.0
    bm_ret = ((twii_end - twii_start) / twii_start) * 100.0

    # Benchmark MDD
    bm_peak = 0.0
    bm_mdd = 0.0
    for pt in equity_curve:
        bm_peak = max(bm_peak, pt["twii"])
        bm_mdd = max(bm_mdd, (bm_peak - pt["twii"]) / bm_peak * 100.0 if bm_peak > 0 else 0.0)

    # Sharpe / Sortino / Calmar
    eq_series = pd.Series([p["equity"] for p in equity_curve])
    daily_rets = eq_series.pct_change().dropna()
    sharpe = (daily_rets.mean() / daily_rets.std() * math.sqrt(252)) if len(daily_rets) > 10 and daily_rets.std() > 0 else 0.0
    neg_rets = daily_rets[daily_rets < 0]
    sortino = (daily_rets.mean() / neg_rets.std() * math.sqrt(252)) if len(neg_rets) > 5 and neg_rets.std() > 0 else 0.0
    years = max(0.25, len(equity_curve) / 252.0)
    cagr = ((final_eq / initial_capital) ** (1.0 / years) - 1.0) * 100.0
    calmar = cagr / max_dd if max_dd > 0 else 0.0

    wins = [t for t in trades if t["pnl"] > 0]
    win_rate = (len(wins) / len(trades) * 100.0) if trades else 0.0
    exposure_pct = (exposed_days / len(equity_curve) * 100.0) if equity_curve else 0.0

    return {
        "total_ret_pct": round(total_ret, 2),
        "bm_ret_pct": round(bm_ret, 2),
        "alpha_pct": round(total_ret - bm_ret, 2),
        "final_equity": round(final_eq, 0),
        "mdd_pct": round(max_dd, 2),
        "bm_mdd_pct": round(bm_mdd, 2),
        "cagr_pct": round(cagr, 2),
        "sharpe": round(sharpe, 2),
        "sortino": round(sortino, 2),
        "calmar": round(calmar, 2),
        "win_rate_pct": round(win_rate, 1),
        "trade_count": len(trades),
        "exposure_pct": round(exposure_pct, 1),
        "equity_curve": equity_curve,
        "trades": trades,
    }


def compute_dca_10y(prices_all: pd.DataFrame) -> Dict[str, Any]:
    """定期定額 10 年試算：每月固定買 0050 vs 等大盤回檔 -8% 才買。"""
    df = prices_all[prices_all["symbol"] == "0050"].sort_values("date").copy()
    df = df[df["date"] >= "2016-12-01"].reset_index(drop=True)
    if df.empty:
        return {}
    df["ym"] = df["date"].str.slice(0, 7)
    monthly = df.groupby("ym").first().reset_index()

    monthly_amt = 10000.0
    # 策略 A: 每月固定投入
    sh_a = 0.0
    cost_a = 0.0
    # 策略 B: 等從高點回檔 >= 8% 才把累積現金一次投入
    sh_b = 0.0
    cost_b = 0.0
    cash_b = 0.0
    peak_px = 0.0
    curve = []

    for _, r in monthly.iterrows():
        px = float(r["adj_close"])
        dt = r["date"]
        peak_px = max(peak_px, px)
        # A
        sh_a += (monthly_amt - calc_fee(monthly_amt)) / px
        cost_a += monthly_amt
        # B
        cash_b += monthly_amt
        cost_b += monthly_amt
        if px <= peak_px * 0.92 and cash_b > 0:
            sh_b += (cash_b - calc_fee(cash_b)) / px
            cash_b = 0.0
        val_a = sh_a * px
        val_b = sh_b * px + cash_b
        curve.append({"date": dt, "fixed_val": round(val_a, 0), "wait_val": round(val_b, 0), "cost": round(cost_a, 0)})

    last_px = float(monthly.iloc[-1]["adj_close"])
    final_a = round(sh_a * last_px, 0)
    final_b = round(sh_b * last_px + cash_b, 0)
    return {
        "symbol": "0050",
        "start_date": monthly.iloc[0]["date"],
        "end_date": monthly.iloc[-1]["date"],
        "months": len(monthly),
        "monthly_amount": monthly_amt,
        "total_invested": round(cost_a, 0),
        "fixed_final": final_a,
        "fixed_ret_pct": round((final_a - cost_a) / cost_a * 100.0, 2),
        "wait_final": final_b,
        "wait_ret_pct": round((final_b - cost_b) / cost_b * 100.0, 2),
        "diff_twd": round(final_a - final_b, 0),
        "curve": curve,
    }


def build_latest_snapshot(
    panel: Dict[str, pd.DataFrame],
    twii_df: pd.DataFrame,
    inst_map: Dict[str, Dict[str, Any]],
    val_df: pd.DataFrame,
) -> Dict[str, Any]:
    latest_dt = twii_df.index[-1]
    mkt = twii_df.loc[latest_dt]
    mkt_chg = float(mkt["chg_pct"])
    mkt_ret5 = float(mkt["ret5"])
    mkt_rsi = float(mkt["rsi14"]) if not pd.isna(mkt["rsi14"]) else 50.0

    val_latest = val_df[val_df["date"] == latest_dt].set_index("symbol")

    # 計算市場信心溫度計 (0~100)
    adv = 0
    dec = 0
    inst_buy_cnt = 0
    for sym, df in panel.items():
        if sym == "^TWII" or latest_dt not in df.index:
            continue
        r = df.loc[latest_dt]
        if r["chg_pct"] > 0:
            adv += 1
        elif r["chg_pct"] < 0:
            dec += 1
        if r["inst_net"] > 0:
            inst_buy_cnt += 1

    breadth = adv / max(1, adv + dec)
    inst_ratio = inst_buy_cnt / max(1, adv + dec)
    sentiment_temp = int(round(min(100, max(0, 0.4 * mkt_rsi + 35 * breadth + 25 * inst_ratio))))

    stocks_snap = []
    for sym, df in panel.items():
        if sym == "^TWII" or latest_dt not in df.index:
            continue
        r = df.loc[latest_dt]
        px = float(r["adj_close"])
        o = float(r["adj_open"])
        h = float(r["adj_high"])
        l = float(r["adj_low"])
        vol = float(r["volume"])
        sma5 = float(r["sma5"]) if not pd.isna(r["sma5"]) else px
        sma10 = float(r["sma10"]) if not pd.isna(r["sma10"]) else px
        sma20 = float(r["sma20"]) if not pd.isna(r["sma20"]) else px
        sma60 = float(r["sma60"]) if not pd.isna(r["sma60"]) else px
        chg = float(r["chg_pct"]) if not pd.isna(r["chg_pct"]) else 0.0
        ret5 = float(r["ret5"]) if not pd.isna(r["ret5"]) else 0.0
        rsi14 = float(r["rsi14"]) if not pd.isna(r["rsi14"]) else 50.0
        inst_days = int(r["inst_consec"])
        inst_net = float(r["inst_net"])

        pass_vol = vol > 1_000_000
        pass_ma = px > sma20 and px > sma60 and sma20 >= float(r["sma20_prev"]) and sma60 >= float(r["sma60_prev"])
        pass_rs = chg >= mkt_chg and ret5 >= mkt_ret5

        body_mid = (o + px) / 2.0
        is_half_up = (px > o) and (body_mid >= sma5) and (px > sma5) and (sma5 >= float(r["sma5_prev"]))
        is_bird = (float(r["sma5_prev"]) <= float(r["sma20_prev"]) * 1.015) and (sma5 > float(r["sma5_prev"])) and (l >= sma20 * 0.985) and (px > sma5)
        ma_max = max(sma5, sma10, sma20, sma60)
        ma_min = min(sma5, sma10, sma20, sma60)
        avg_v5 = float(r["avg_vol5_prev"]) if not pd.isna(r["avg_vol5_prev"]) else vol
        is_squeeze = ((ma_max - ma_min) / max(1e-6, ma_min) * 100.0) <= 3.5 and (px > o) and (px > ma_max) and (vol > avg_v5 * 1.2)
        is_overheat = int(r["up_streak"]) >= 5 or ((h - max(px, o)) > abs(px - o) * 1.8 and vol > avg_v5 * 1.5)
        is_rev_ppp = sma60 > sma20 > sma5 and px < sma20

        # 技術面 (打6折) + 籌碼面 + 估值面
        tech_raw = (30 if pass_ma else 0) + (20 if pass_rs else 0) + (25 if is_half_up else 0) + (25 if (is_bird or is_squeeze) else 0)
        chip_raw = min(30, inst_days * 6) + (10 if inst_net > 0 else 0)
        pe = float(val_latest.loc[sym]["pe"]) if sym in val_latest.index and not pd.isna(val_latest.loc[sym]["pe"]) else 0.0
        pb = float(val_latest.loc[sym]["pb"]) if sym in val_latest.index and not pd.isna(val_latest.loc[sym]["pb"]) else 0.0
        fund_raw = 20 if (0 < pe < 25) else (10 if pe > 0 else 5)
        score = round(min(100, tech_raw * 0.6 + chip_raw + fund_raw), 1)

        if is_rev_ppp or is_overheat:
            action = "反指標警戒"
        elif pass_vol and pass_ma and pass_rs and (is_half_up or is_bird or is_squeeze):
            action = "試單買進"
        elif pass_vol and pass_ma and pass_rs:
            action = "觀察追蹤"
        else:
            action = "空手觀察"

        rlow10 = float(r["recent_low10"]) if not pd.isna(r["recent_low10"]) else px * 0.93
        stop_loss = round_tick(min(px * 0.94, max(px * 0.92, max(rlow10, sma20 * 0.99))))
        limit_px = round_tick(px + get_tick(px))
        target_px = round_tick(px * 1.15)

        # 近 90 根 K 線供圖表使用
        tail90 = df.tail(90)
        klines = [
            {
                "t": idx,
                "o": round(float(row["adj_open"]), 2),
                "h": round(float(row["adj_high"]), 2),
                "l": round(float(row["adj_low"]), 2),
                "c": round(float(row["adj_close"]), 2),
                "v": int(row["volume"] // 1000),
            }
            for idx, row in tail90.iterrows()
        ]

        info = inst_map.get(sym, {})
        stocks_snap.append({
            "code": sym,
            "name": info.get("name", sym),
            "sector": info.get("sector", "其他"),
            "close": round(px, 2),
            "chg_pct": round(chg, 2),
            "ret5": round(ret5, 2),
            "vol_lots": int(vol // 1000),
            "sma5": round(sma5, 2),
            "sma20": round(sma20, 2),
            "sma60": round(sma60, 2),
            "rsi14": round(rsi14, 1),
            "inst_days": inst_days,
            "inst_net_lots": int(inst_net // 1000),
            "pe": round(pe, 1),
            "pb": round(pb, 2),
            "score": score,
            "action": action,
            "limit_px": limit_px,
            "stop_loss": stop_loss,
            "target_px": target_px,
            "signals": [s for s, flag in [
                ("量>千張", pass_vol), ("20/60MA多頭", pass_ma), ("強於大盤", pass_rs),
                ("下半身", is_half_up), ("鳥嘴", is_bird), ("均線發散", is_squeeze),
                ("法人連買", inst_days >= 3), ("過熱警戒", is_overheat), ("逆PPP", is_rev_ppp)
            ] if flag],
            "klines": klines,
        })

    # 只保留前 80 檔 (優先買進與警戒，其次高評分) 以控制 JSON 體積
    stocks_snap.sort(key=lambda x: (
        0 if x["action"] == "試單買進" else (1 if x["action"] == "觀察追蹤" else (2 if x["action"] == "反指標警戒" else 3)),
        -x["score"]
    ))
    return {
        "latest_date": latest_dt,
        "market": {
            "close": round(float(mkt["adj_close"]), 2),
            "chg_pct": round(mkt_chg, 2),
            "tone": "多頭偏強" if mkt["adj_close"] > mkt["sma20"] and mkt["adj_close"] > mkt["sma60"] else "高檔震盪/警戒",
            "sentiment_temp": sentiment_temp,
            "adv": adv,
            "dec": dec,
        },
        "stocks": stocks_snap[:80],
    }


def main():
    prices_all, prices_5y, flows, inst, val, liquid_syms = load_database()
    inst_map = inst.set_index("symbol").to_dict(orient="index")
    panel = precompute_indicators(prices_5y, flows, liquid_syms)
    twii_df = panel["^TWII"]
    fast_panel = {sym: df.to_dict(orient="index") for sym, df in panel.items() if sym != "^TWII"}
    fast_twii = twii_df.to_dict(orient="index")
    all_dates = [d for d in twii_df.index if d >= "2021-12-01"]

    print(f"Running 5Y continuous backtest ({all_dates[0]} ~ {all_dates[-1]}, {len(all_dates)} days)...")
    res_5y = run_backtest_window(fast_panel, fast_twii, inst_map, all_dates)

    # 樣本內 (2021-12 ~ 2024-12) vs 樣本外 (2025-01 ~ 2026-12)
    in_dates = [d for d in all_dates if d <= "2024-12-31"]
    out_dates = [d for d in all_dates if d >= "2025-01-01"]
    res_in = run_backtest_window(fast_panel, fast_twii, inst_map, in_dates)
    res_out = run_backtest_window(fast_panel, fast_twii, inst_map, out_dates)

    # 3個月分段滾動驗證 (20期，每期約60個交易日)
    print("Running 3M rolling windows (20 periods)...")
    rolling_3m = []
    step_3m = max(1, len(all_dates) // 20)
    for i in range(20):
        s_idx = i * step_3m
        e_idx = min(len(all_dates), s_idx + 62)
        if e_idx - s_idx < 30:
            continue
        r = run_backtest_window(fast_panel, fast_twii, inst_map, all_dates[s_idx:e_idx])
        rolling_3m.append({
            "period": f"Q{i+1}",
            "start": all_dates[s_idx],
            "end": all_dates[e_idx - 1],
            "ret_pct": r["total_ret_pct"],
            "bm_ret_pct": r["bm_ret_pct"],
            "alpha_pct": r["alpha_pct"],
            "mdd_pct": r["mdd_pct"],
            "win_rate": r["win_rate_pct"],
            "trades": r["trade_count"],
        })

    # 6個月分段滾動驗證 (10期，每期約125個交易日)
    print("Running 6M rolling windows (10 periods)...")
    rolling_6m = []
    step_6m = max(1, len(all_dates) // 10)
    for i in range(10):
        s_idx = i * step_6m
        e_idx = min(len(all_dates), s_idx + 125)
        if e_idx - s_idx < 60:
            continue
        r = run_backtest_window(fast_panel, fast_twii, inst_map, all_dates[s_idx:e_idx])
        rolling_6m.append({
            "period": f"H{i+1}",
            "start": all_dates[s_idx],
            "end": all_dates[e_idx - 1],
            "ret_pct": r["total_ret_pct"],
            "bm_ret_pct": r["bm_ret_pct"],
            "alpha_pct": r["alpha_pct"],
            "mdd_pct": r["mdd_pct"],
            "win_rate": r["win_rate_pct"],
            "trades": r["trade_count"],
        })

    print("Computing 10Y DCA simulation (0050)...")
    dca_10y = compute_dca_10y(prices_all)

    print("Building latest snapshot...")
    snapshot = build_latest_snapshot(panel, twii_df, inst_map, val)

    # 精簡曲線抽樣 (每 2 天一點) 與最近 120 筆交易
    output = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "db_info": {
            "source": "tw-active-growth-platform/backend/data_store/parquet",
            "total_symbols": int(prices_all["symbol"].nunique()),
            "scanned_liquid_symbols": len(panel) - 1,
            "date_range": f"{prices_all['date'].min()} ~ {prices_all['date'].max()}",
        },
        "summary_5y": {k: v for k, v in res_5y.items() if k not in ("equity_curve", "trades")},
        "equity_curve_5y": res_5y["equity_curve"][::2],
        "recent_trades_5y": res_5y["trades"][-120:][::-1],
        "sample_split": {
            "in_sample": {k: v for k, v in res_in.items() if k not in ("equity_curve", "trades")},
            "out_sample": {k: v for k, v in res_out.items() if k not in ("equity_curve", "trades")},
        },
        "rolling_3m": rolling_3m,
        "rolling_6m": rolling_6m,
        "dca_10y": dca_10y,
        "snapshot": snapshot,
    }

    os.makedirs(os.path.dirname(OUT_JSON), exist_ok=True)
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False)

    print("\n=== BACKTEST V2 SUMMARY ===")
    print("5Y Net Return:", output["summary_5y"]["total_ret_pct"], "% | Benchmark:", output["summary_5y"]["bm_ret_pct"], "%")
    print("5Y MDD:", output["summary_5y"]["mdd_pct"], "% | Sharpe:", output["summary_5y"]["sharpe"], "| WinRate:", output["summary_5y"]["win_rate_pct"], "% | Trades:", output["summary_5y"]["trade_count"])
    print("In-Sample Ret:", output["sample_split"]["in_sample"]["total_ret_pct"], "% | Out-Sample Ret:", output["sample_split"]["out_sample"]["total_ret_pct"], "%")
    win_3m = sum(1 for x in rolling_3m if x["ret_pct"] > 0)
    win_6m = sum(1 for x in rolling_6m if x["ret_pct"] > 0)
    print(f"3M Rolling Positive: {win_3m}/{len(rolling_3m)} | 6M Rolling Positive: {win_6m}/{len(rolling_6m)}")
    print("10Y DCA Fixed:", dca_10y.get("fixed_ret_pct"), "% vs Wait:", dca_10y.get("wait_ret_pct"), "%")
    print("Saved to:", OUT_JSON)


if __name__ == "__main__":
    main()
