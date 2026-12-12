"""監視対象ユニバースの更新（週1回想定）

1. JPX「東証上場銘柄一覧」(data_j.xls) からプライム（内国株式）を抽出
2. yfinance で各銘柄の時価総額を取得
3. 時価総額 1,000億円以上を data/universe.csv に保存

使い方:
    python update_universe.py            # 通常実行
    python update_universe.py --limit 30 # 動作確認用（先頭30銘柄のみ・保存先は別ファイル）
"""
from __future__ import annotations

import argparse
import io
import logging
import math
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pandas as pd
import requests
import yfinance as yf

from common import UNIVERSE_PATH, now_jst, setup_logging

logger = logging.getLogger("bb3sigma")

# ===================== 設定 =====================
JPX_PAGE_URL = "https://www.jpx.co.jp/markets/statistics-equities/misc/01.html"
JPX_XLS_URL = "https://www.jpx.co.jp/markets/statistics-equities/misc/tvdivq0000001vg2-att/data_j.xlsx"
MARKET_FILTER = "プライム（内国株式）"
MIN_MARKET_CAP = 100_000_000_000   # 1,000億円
MCAP_BATCH_SIZE = 40               # 時価総額取得のバッチサイズ
MCAP_WORKERS = 4                   # 同時接続数（増やすと429が出やすい）
MCAP_BATCH_SLEEP = 4.0             # バッチ間スリープ（秒）
MCAP_RETRIES = 3
MIN_EXPECTED_COUNT = 300           # これ未満なら取得失敗とみなし上書きしない（安全装置）
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; bb3sigma-universe/1.0)"}


def _download_jpx_xls() -> bytes:
    try:
        r = requests.get(JPX_XLS_URL, headers=HEADERS, timeout=60)
        r.raise_for_status()
        return r.content
    except requests.RequestException as e:
        logger.warning("固定URLで取得失敗(%s)。一覧ページからリンクを探します。", e)
    page = requests.get(JPX_PAGE_URL, headers=HEADERS, timeout=60)
    page.raise_for_status()
    m = re.search(r'href="([^"]*data_j\.xls)"', page.text)
    if not m:
        raise RuntimeError("JPXページに data_j.xls へのリンクが見つかりません。")
    url = requests.compat.urljoin(JPX_PAGE_URL, m.group(1))
    r = requests.get(url, headers=HEADERS, timeout=60)
    r.raise_for_status()
    return r.content


def fetch_prime_list() -> pd.DataFrame:
    raw = pd.read_excel(io.BytesIO(_download_jpx_xls()), dtype={"コード": str})
    df = raw[raw["市場・商品区分"] == MARKET_FILTER].copy()
    # 2024年以降の英字入りコード（例: 130A）にも対応
    df["code"] = df["コード"].astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    df["ticker"] = df["code"] + ".T"
    df = df.rename(columns={"銘柄名": "name", "33業種区分": "sector"})
    logger.info("プライム（内国株式）: %d銘柄", len(df))
    return df[["code", "ticker", "name", "sector"]].reset_index(drop=True)


def _valid(x) -> bool:
    return x is not None and isinstance(x, (int, float)) and not math.isnan(x) and x > 0


def get_market_cap(ticker: str) -> float | None:
    for attempt in range(MCAP_RETRIES):
        try:
            fi = yf.Ticker(ticker).fast_info
            mc = fi.market_cap
            if _valid(mc):
                return float(mc)
            shares, price = fi.shares, fi.last_price
            if _valid(shares) and _valid(price):
                return float(shares) * float(price)
            return None
        except Exception as e:
            wait = 5 * (2 ** attempt)
            logger.debug("%s 時価総額取得失敗(%s) %ds後に再試行", ticker, e, wait)
            time.sleep(wait)
    return None


def fetch_market_caps(tickers: list[str]) -> dict[str, float | None]:
    result: dict[str, float | None] = {}
    batches = [tickers[i:i + MCAP_BATCH_SIZE] for i in range(0, len(tickers), MCAP_BATCH_SIZE)]
    with ThreadPoolExecutor(max_workers=MCAP_WORKERS) as ex:
        for bi, batch in enumerate(batches, 1):
            for t, mc in zip(batch, ex.map(get_market_cap, batch)):
                result[t] = mc
            ok = sum(1 for v in result.values() if v)
            logger.info("時価総額取得 %d/%d バッチ（成功累計 %d/%d）", bi, len(batches), ok, len(result))
            if bi < len(batches):
                time.sleep(MCAP_BATCH_SLEEP)
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="プライム×時価総額1,000億円以上のユニバースを更新")
    parser.add_argument("--limit", type=int, default=0, help="動作確認用に先頭N銘柄だけ処理")
    parser.add_argument("--output", default=UNIVERSE_PATH)
    args = parser.parse_args()
    setup_logging()

    prime = fetch_prime_list()
    if args.limit:
        prime = prime.head(args.limit)
        if args.output == UNIVERSE_PATH:
            args.output = UNIVERSE_PATH.replace(".csv", "_test.csv")

    caps = fetch_market_caps(prime["ticker"].tolist())
    prime["market_cap"] = prime["ticker"].map(caps)

    # 取得失敗銘柄は、前回リストに入っていれば前回値で残す（一時的なエラーで脱落させない）
    prev = None
    if os.path.exists(UNIVERSE_PATH):
        prev = pd.read_csv(UNIVERSE_PATH, dtype={"code": str}).set_index("ticker")
    failed = prime["market_cap"].isna()
    prime["stale"] = False
    if prev is not None and failed.any():
        for i in prime.index[failed]:
            t = prime.at[i, "ticker"]
            if t in prev.index:
                prime.at[i, "market_cap"] = prev.at[t, "market_cap"]
                prime.at[i, "stale"] = True
    logger.info("時価総額取得失敗: %d銘柄（うち前回値で補完 %d）", int(failed.sum()), int(prime["stale"].sum()))

    uni = prime[prime["market_cap"] >= MIN_MARKET_CAP].copy()
    uni = uni.sort_values("market_cap", ascending=False)
    uni["market_cap_oku"] = (uni["market_cap"] / 1e8).round(0).astype("int64")
    uni["updated_at"] = now_jst().strftime("%Y-%m-%d %H:%M")
    cols = ["code", "ticker", "name", "sector", "market_cap", "market_cap_oku", "stale", "updated_at"]

    if not args.limit and len(uni) < MIN_EXPECTED_COUNT:
        logger.error("抽出数 %d が安全下限 %d 未満。取得失敗の可能性があるため上書きしません。",
                     len(uni), MIN_EXPECTED_COUNT)
        return 1

    os.makedirs(os.path.dirname(args.output), exist_ok=True)
    uni[cols].to_csv(args.output, index=False, encoding="utf-8")
    logger.info("保存: %s（%d銘柄 / 時価総額%.0f億円以上）", args.output, len(uni), MIN_MARKET_CAP / 1e8)
    return 0


if __name__ == "__main__":
    sys.exit(main())
