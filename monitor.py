"""場中監視: BB+3σ到達 → 前日終値割れ（押し目）＋出来高急増 を検知して LINE に1通で通知

使い方:
    python monitor.py                 # 通常（休場日・時間外は自動スキップ）
    python monitor.py --force         # 時間/休場チェックを無視し、各銘柄の最新足で判定
    python monitor.py --force --dry-run   # 送信せず標準出力に表示（動作確認用）
    python monitor.py --test-notify   # LINE 疎通テスト（テスト文を1通送信）
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import time as dtime, timedelta

import pandas as pd

from common import (
    BASE_DIR, BB_SIGMA, BB_WINDOW, VOL_AVG_WINDOW,
    compute_signals, download_daily, is_tse_holiday, load_universe,
    now_jst, send_line_push, setup_logging,
)

logger = logging.getLogger("bb3sigma")

# ===================== 設定 =====================
MARKET_START = dtime(9, 0)
MARKET_END = dtime(15, 50)        # 15:30引け＋15分ディレイ＋cron遅延を考慮した余裕
DOWNLOAD_PERIOD = "3mo"           # 20営業日＋α を確保
MIN_TODAY_RATIO = 0.3             # 当日足のある銘柄がこの割合未満なら「休場/未更新」とみなす
STATE_PATH = os.path.join(BASE_DIR, "state", "monitor_state.json")
HISTORY_KEEP_DAYS = 14
MONTHLY_SEND_LIMIT = 200          # LINE 無料枠（コミュニケーションプラン）
MONTHLY_SEND_RESERVE = 5          # テスト送信用に残しておく通数


# ===================== 状態管理（重複通知防止） =====================
def load_state() -> dict:
    if os.path.exists(STATE_PATH):
        try:
            with open(STATE_PATH, encoding="utf-8") as f:
                st = json.load(f)
            st.setdefault("notified", {})
            st.setdefault("monthly_sent", {})
            return st
        except (json.JSONDecodeError, OSError) as e:
            logger.warning("状態ファイル読込失敗(%s)。新規作成します。", e)
    return {"notified": {}, "monthly_sent": {}}


def save_state(state: dict) -> None:
    today = now_jst().date()
    cutoff = (today - timedelta(days=HISTORY_KEEP_DAYS)).isoformat()
    state["notified"] = {d: v for d, v in state["notified"].items() if d >= cutoff}
    months = sorted(state["monthly_sent"])[-3:]
    state["monthly_sent"] = {m: state["monthly_sent"][m] for m in months}
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


# ===================== メッセージ =====================
def fmt_px(x: float) -> str:
    return f"{x:,.0f}" if abs(x - round(x)) < 1e-6 else f"{x:,.1f}"


def build_message(hits: list[dict], now) -> str:
    lines = [
        f"📈 BB+{BB_SIGMA:g}σ押し目シグナル {len(hits)}件",
        f"{now:%m/%d %H:%M} JST時点（約15分ディレイ）",
    ]
    for h in sorted(hits, key=lambda x: x["vol_ratio"], reverse=True):
        lines += [
            "",
            f"■ {h['code']} {h['name']}",
            f" 現在 {fmt_px(h['price'])}（前日比 {h['chg_pct']:+.2f}%）",
            f" 高値 {fmt_px(h['high'])} ≧ +{BB_SIGMA:g}σ {fmt_px(h['upper'])}",
            f" 出来高 {h['vol_ratio']:.1f}倍（{VOL_AVG_WINDOW}日平均比）",
        ]
        if h["bar_date"] != now.date().isoformat():
            lines.append(f" ※{h['bar_date']}の足で判定")
    lines += ["", "※自動検知の参考情報です。売買はご自身の判断で。"]
    return "\n".join(lines)


# ===================== メイン =====================
def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--force", action="store_true", help="時間/休場チェックを無視して最新足で判定")
    p.add_argument("--dry-run", action="store_true", help="LINE送信せず表示のみ（履歴も更新しない）")
    p.add_argument("--test-notify", action="store_true", help="LINEにテストメッセージを送信")
    p.add_argument("--limit", type=int, default=0, help="先頭N銘柄のみ処理（動作確認用）")
    args = p.parse_args()
    setup_logging()

    now = now_jst()
    today = now.date()

    if args.test_notify:
        send_line_push(f"✅ テスト通知\n{now:%Y-%m-%d %H:%M} JST\nGitHub Actions → LINE の疎通OKです。")
        logger.info("テスト通知を送信しました。")
        return 0

    if not args.force:
        if is_tse_holiday(today):
            logger.info("%s は休場日のためスキップ", today)
            return 0
        if not (MARKET_START <= now.time() <= MARKET_END):
            logger.info("取引時間外(%s)のためスキップ", now.strftime("%H:%M"))
            return 0

    uni = load_universe()
    if args.limit:
        uni = uni.head(args.limit)
    meta = uni.set_index("ticker")[["code", "name"]].to_dict("index")
    tickers = list(meta)
    logger.info("監視対象 %d銘柄のデータを取得します", len(tickers))

    data = download_daily(tickers, period=DOWNLOAD_PERIOD, auto_adjust=False)

    today_ts = pd.Timestamp(today)
    with_today = [t for t, df in data.items() if df.index[-1] == today_ts]
    ratio = len(with_today) / max(len(tickers), 1)
    logger.info("取得 %d銘柄 / うち当日足あり %d銘柄 (%.0f%%)", len(data), len(with_today), ratio * 100)
    if not args.force and ratio < MIN_TODAY_RATIO:
        logger.info("当日データが更新されていないため（休場・寄り前・障害）スキップ")
        return 0
    targets = list(data) if args.force else with_today

    need = max(BB_WINDOW, VOL_AVG_WINDOW + 1)
    hits = []
    for t in targets:
        df = data[t]
        if len(df) < need:
            continue
        last = compute_signals(df.tail(need + 5)).iloc[-1]
        if not bool(last["signal"]):
            continue
        hits.append({
            "ticker": t,
            "code": meta[t]["code"],
            "name": meta[t]["name"],
            "bar_date": last.name.date().isoformat(),
            "price": float(last["Close"]),
            "high": float(last["High"]),
            "upper": float(last["bb_upper"]),
            "chg_pct": (float(last["Close"]) / float(last["prev_close"]) - 1) * 100,
            "vol_ratio": float(last["vol_ratio"]),
        })
    logger.info("シグナル該当: %d銘柄 %s", len(hits), [h["code"] for h in hits])

    state = load_state()
    new_hits = [h for h in hits if h["ticker"] not in state["notified"].get(h["bar_date"], [])]
    if not new_hits:
        logger.info("新規通知対象なし（該当なし or 本日通知済み）")
        save_state(state)
        return 0

    msg = build_message(new_hits, now)
    if args.dry_run:
        print("----- DRY RUN（送信しません）-----")
        print(msg)
        return 0

    month = today.strftime("%Y-%m")
    sent = state["monthly_sent"].get(month, 0)
    if sent >= MONTHLY_SEND_LIMIT - MONTHLY_SEND_RESERVE:
        logger.warning("今月の送信数 %d が上限に近いため送信を見送ります", sent)
        print(msg)
        return 0

    send_line_push(msg)
    for h in new_hits:
        state["notified"].setdefault(h["bar_date"], []).append(h["ticker"])
    state["monthly_sent"][month] = sent + 1
    save_state(state)
    logger.info("LINE送信完了（%d銘柄 / 今月 %d通目）", len(new_hits), sent + 1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
