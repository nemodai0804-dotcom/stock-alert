"""信用買い（ロングオンリー）バックテスト

シグナル条件は monitor.py と同一（common.compute_signals）。日足の終値ベースで判定する。

使い方:
    python backtest.py                       # 直近3年・エントリー2パターン・全決済ルール
    python backtest.py --years 2
    python backtest.py --start 2023-01-01 --end 2025-12-31
    python backtest.py --entry next_open     # close / next_open / both
    python backtest.py --limit 50 --cache    # 先頭50銘柄で試す＋取得データをキャッシュ
"""
from __future__ import annotations

import argparse
import logging
import os
import pickle
import sys

import numpy as np
import pandas as pd

from common import BASE_DIR, VOL_MULTIPLIER, compute_signals, download_daily, load_universe, now_jst, setup_logging

logger = logging.getLogger("bb3sigma")

# ===================== 設定（ここを変えて比較） =====================
DEFAULT_YEARS = 3
WARMUP_DAYS = 60                 # 指標計算用に検証開始日より前を余分に取得（暦日）
MARGIN_RATE_ANNUAL = 0.028       # 信用買い金利（年率）
COMMISSION_ROUNDTRIP = 0.0       # 往復手数料率（例: 0.001 = 0.1%）。無料コースなら0
ENTRY_MODES = ["close", "next_open"]   # close=シグナル日終値 / next_open=翌営業日始値

# 保有日数はすべて「エントリー日から数えてN営業日後」の終値
EXIT_RULES = [
    {"name": "hold_1d", "type": "hold", "days": 1},
    {"name": "hold_3d", "type": "hold", "days": 3},
    {"name": "hold_5d", "type": "hold", "days": 5},
    # 終値判定: 終値ベースで +tp / -sl に達した日の終値で決済
    {"name": "tp5_sl3_close", "type": "tpsl", "tp": 0.05, "sl": 0.03, "max_days": 5, "judge": "close"},
    # 指値判定: 高値/安値が到達した時点で指値・逆指値価格で約定（窓開けは始値で約定）
    {"name": "tp5_sl3_limit", "type": "tpsl", "tp": 0.05, "sl": 0.03, "max_days": 5, "judge": "limit"},
]
RESULT_DIR = os.path.join(BASE_DIR, "results")


# ===================== 1トレードのシミュレーション =====================
def simulate_trade(dates, O, H, L, C, i: int, entry_mode: str, rule: dict) -> dict | None:
    """シグナル日 index i のトレードを1本計算。データ不足（未決済）は None。"""
    n = len(C)
    if entry_mode == "close":
        e, ep, first = i, C[i], i + 1
    else:
        e = i + 1
        if e >= n:
            return None
        ep, first = O[e], e
    if not np.isfinite(ep) or ep <= 0:
        return None

    if rule["type"] == "hold":
        x = e + rule["days"]
        if x >= n:
            return None
        xp, reason = C[x], "time"
    else:
        last = e + rule["max_days"]
        if last >= n:
            return None
        tp_px, sl_px = ep * (1 + rule["tp"]), ep * (1 - rule["sl"])
        x = None
        for d in range(first, last + 1):
            if rule["judge"] == "limit":
                if d > e and np.isfinite(O[d]):          # 寄り付きで窓を開けて飛び越えた場合
                    if O[d] <= sl_px:
                        x, xp, reason = d, O[d], "sl_gap"
                        break
                    if O[d] >= tp_px:
                        x, xp, reason = d, O[d], "tp_gap"
                        break
                if L[d] <= sl_px:                        # 同日に両方到達なら保守的に損切り優先
                    x, xp, reason = d, sl_px, "sl"
                    break
                if H[d] >= tp_px:
                    x, xp, reason = d, tp_px, "tp"
                    break
            else:
                r = C[d] / ep - 1
                if r >= rule["tp"]:
                    x, xp, reason = d, C[d], "tp"
                    break
                if r <= -rule["sl"]:
                    x, xp, reason = d, C[d], "sl"
                    break
        if x is None:
            x, xp, reason = last, C[last], "time"

    if not np.isfinite(xp):
        return None
    gross = xp / ep - 1
    cal_days = max((dates[x] - dates[e]).days, 1)       # 日計りも1日分として概算
    interest = MARGIN_RATE_ANNUAL * cal_days / 365
    net = gross - interest - COMMISSION_ROUNDTRIP
    return {
        "entry_date": dates[e].date(), "entry_price": round(float(ep), 2),
        "exit_date": dates[x].date(), "exit_price": round(float(xp), 2),
        "exit_reason": reason, "hold_bdays": x - e, "hold_caldays": cal_days,
        "gross_ret_pct": gross * 100, "interest_pct": interest * 100, "net_ret_pct": net * 100,
    }


# ===================== 集計 =====================
def summarize(trades: pd.DataFrame) -> pd.DataFrame:
    rows = []
    for (em, rule), g in trades.groupby(["entry_mode", "exit_rule"], sort=False):
        g = g.sort_values(["exit_date", "entry_date"])
        net = g["net_ret_pct"].to_numpy() / 100
        gross = g["gross_ret_pct"].to_numpy() / 100
        wins, losses = net[net > 0].sum(), -net[net < 0].sum()
        curve = np.cumsum(net)                               # 単利（1トレード同額投入）
        mdd = float(np.max(np.maximum.accumulate(np.r_[0, curve])[1:] - curve)) if len(curve) else 0.0
        reasons = g["exit_reason"].value_counts().to_dict()
        rows.append({
            "entry_mode": em, "exit_rule": rule, "trades": len(g),
            "win_rate_%": (net > 0).mean() * 100,
            "avg_gross_%": gross.mean() * 100,
            "avg_net_%": net.mean() * 100,
            "PF_net": wins / losses if losses > 0 else np.inf,
            "cum_gross_%": gross.sum() * 100,
            "cum_net_%": net.sum() * 100,
            "compound_net_%": (np.prod(1 + net) - 1) * 100,
            "max_dd_%pt": mdd * 100,
            "interest_total_%": g["interest_pct"].sum(),
            "exit_reasons": " ".join(f"{k}:{v}" for k, v in sorted(reasons.items())),
        })
    return pd.DataFrame(rows)


# ===================== メイン =====================
def main() -> int:
    p = argparse.ArgumentParser(description="BB+3σ押し目シグナルの信用買いバックテスト")
    p.add_argument("--years", type=float, default=DEFAULT_YEARS)
    p.add_argument("--start", help="検証開始日 YYYY-MM-DD（指定時は --years より優先）")
    p.add_argument("--end", help="検証終了日 YYYY-MM-DD（省略時は今日）")
    p.add_argument("--entry", choices=["close", "next_open", "both"], default="both")
    p.add_argument("--vol-mult", type=float, default=VOL_MULTIPLIER, help="出来高倍率")
    p.add_argument("--limit", type=int, default=0, help="先頭N銘柄のみ（動作確認用）")
    p.add_argument("--cache", action="store_true", help="取得データを results/cache に保存・再利用")
    args = p.parse_args()
    setup_logging()

    end = pd.Timestamp(args.end) if args.end else pd.Timestamp(now_jst().date())
    start = pd.Timestamp(args.start) if args.start else end - pd.DateOffset(months=int(args.years * 12))
    entries = ENTRY_MODES if args.entry == "both" else [args.entry]

    uni = load_universe()
    if args.limit:
        uni = uni.head(args.limit)
    meta = uni.set_index("ticker")[["code", "name"]].to_dict("index")
    tickers = list(meta)
    logger.info("検証期間 %s〜%s / %d銘柄 / 出来高倍率 %.1f", start.date(), end.date(), len(tickers), args.vol_mult)

    os.makedirs(RESULT_DIR, exist_ok=True)
    cache_path = os.path.join(RESULT_DIR, "cache",
                              f"daily_{start:%Y%m%d}_{end:%Y%m%d}_{len(tickers)}.pkl")
    if args.cache and os.path.exists(cache_path):
        with open(cache_path, "rb") as f:
            data = pickle.load(f)
        logger.info("キャッシュ読込: %s", cache_path)
    else:
        # 分割・配当調整済み価格で検証（auto_adjust=True）
        data = download_daily(
            tickers,
            start=(start - pd.Timedelta(days=WARMUP_DAYS)).strftime("%Y-%m-%d"),
            end=(end + pd.Timedelta(days=1)).strftime("%Y-%m-%d"),
            auto_adjust=True,
        )
        if args.cache:
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            with open(cache_path, "wb") as f:
                pickle.dump(data, f)

    signals, trades = [], []
    for t, df in data.items():
        if len(df) < 25:
            continue
        s = compute_signals(df, vol_mult=args.vol_mult)
        mask = s["signal"].to_numpy() & (s.index >= start) & (s.index <= end)
        idx = np.flatnonzero(mask)
        if not len(idx):
            continue
        dates = s.index
        O, H, L, C = (s[c].to_numpy(dtype=float) for c in ["Open", "High", "Low", "Close"])
        for i in idx:
            base = {"code": meta[t]["code"], "name": meta[t]["name"], "signal_date": dates[i].date()}
            signals.append({**base, "close": C[i], "high": H[i], "bb_upper": s["bb_upper"].iat[i],
                            "prev_close": s["prev_close"].iat[i], "vol_ratio": s["vol_ratio"].iat[i]})
            for em in entries:
                for rule in EXIT_RULES:
                    tr = simulate_trade(dates, O, H, L, C, i, em, rule)
                    if tr:
                        trades.append({**base, "entry_mode": em, "exit_rule": rule["name"], **tr})

    stamp = now_jst().strftime("%Y%m%d_%H%M")
    sig_df = pd.DataFrame(signals).sort_values("signal_date") if signals else pd.DataFrame()
    sig_df.to_csv(os.path.join(RESULT_DIR, f"signals_{stamp}.csv"), index=False, encoding="utf-8-sig")
    print(f"\n=== シグナル総数: {len(sig_df)}回（{sig_df['code'].nunique() if len(sig_df) else 0}銘柄） ===")
    if not trades:
        print("決済まで完了したトレードがありません。期間や銘柄数を見直してください。")
        return 0

    tr_df = pd.DataFrame(trades).sort_values(["entry_mode", "exit_rule", "signal_date", "code"])
    tr_df.to_csv(os.path.join(RESULT_DIR, f"trades_{stamp}.csv"), index=False,
                 encoding="utf-8-sig", float_format="%.4f")
    summary = summarize(tr_df)
    summary.to_csv(os.path.join(RESULT_DIR, f"summary_{stamp}.csv"), index=False,
                   encoding="utf-8-sig", float_format="%.3f")

    print(f"信用金利 年{MARGIN_RATE_ANNUAL * 100:.1f}%（暦日割り） / 往復手数料 {COMMISSION_ROUNDTRIP * 100:.2f}%")
    with pd.option_context("display.width", 250, "display.max_columns", 30,
                           "display.float_format", "{:,.2f}".format):
        print(summary.to_string(index=False))
    print(f"\n出力先: {RESULT_DIR}/ (signals_/trades_/summary_{stamp}.csv)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
