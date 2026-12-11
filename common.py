"""共通処理: データ取得 / 指標計算 / シグナル判定 / LINE通知 / 休場判定

monitor.py と backtest.py が同じ判定ロジックを使うよう、条件はすべてここに集約する。
"""
from __future__ import annotations

import logging
import os
import time
import uuid
from datetime import date, datetime
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import requests
import yfinance as yf

JST = ZoneInfo("Asia/Tokyo")
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
UNIVERSE_PATH = os.path.join(BASE_DIR, "data", "universe.csv")

# ===================== シグナル判定パラメータ =====================
BB_WINDOW = 20          # ボリンジャーバンド期間（当日を含む20本）
BB_SIGMA = 3.0          # +3σ
BB_DDOF = 0             # 0=母標準偏差（一般的なチャートソフト準拠） / 1=標本標準偏差
VOL_AVG_WINDOW = 20     # 出来高平均の期間（当日を除く直近20営業日）
VOL_MULTIPLIER = 2.0    # 出来高急増の倍率

# ===================== ダウンロード設定 =====================
DOWNLOAD_BATCH_SIZE = 100   # 1回の yf.download に渡す銘柄数
DOWNLOAD_SLEEP_SEC = 3.0    # バッチ間スリープ（秒）
DOWNLOAD_MAX_RETRIES = 3    # 取得漏れ銘柄の再試行回数
DOWNLOAD_THREADS = 8        # バッチ内の同時接続数（増やすと429が出やすい）

# ===================== LINE =====================
LINE_PUSH_URL = "https://api.line.me/v2/bot/message/push"
LINE_TEXT_LIMIT = 5000      # テキストメッセージの最大文字数

logger = logging.getLogger("bb3sigma")


def setup_logging(level: int = logging.INFO) -> None:
    logging.basicConfig(level=level, format="%(asctime)s [%(levelname)s] %(message)s")
    # yfinance の個別エラー出力は多すぎるので抑制（取得漏れは自前でログ出力）
    logging.getLogger("yfinance").setLevel(logging.CRITICAL)


def now_jst() -> datetime:
    return datetime.now(JST)


# ===================== 休場判定 =====================
def is_tse_holiday(d: date) -> bool:
    """土日・祝日・年末年始(12/31〜1/3)を休場とみなす。

    臨時休場などはここでは判定できないため、monitor.py 側で
    「当日の足が更新されているか」も併せてチェックする。
    """
    if d.weekday() >= 5:
        return True
    if (d.month, d.day) in {(1, 1), (1, 2), (1, 3), (12, 31)}:
        return True
    try:
        import jpholiday
        return bool(jpholiday.is_holiday(d))
    except ImportError:
        logger.warning("jpholiday 未インストールのため祝日判定をスキップ")
        return False


# ===================== ユニバース =====================
def load_universe(path: str = UNIVERSE_PATH) -> pd.DataFrame:
    if not os.path.exists(path):
        raise FileNotFoundError(
            f"{path} がありません。先に `python update_universe.py` を実行してください。"
        )
    df = pd.read_csv(path, dtype={"code": str})
    if df.empty:
        raise ValueError(f"{path} が空です。")
    return df


# ===================== データ取得 =====================
def _normalize(df: pd.DataFrame) -> pd.DataFrame:
    """インデックスを JST の日付(00:00)にそろえ、OHLCV だけを残す。"""
    df = df.copy()
    idx = pd.to_datetime(df.index)
    if idx.tz is not None:
        idx = idx.tz_convert(JST).tz_localize(None)
    df.index = idx.normalize()
    df = df[~df.index.duplicated(keep="last")]
    cols = [c for c in ["Open", "High", "Low", "Close", "Volume"] if c in df.columns]
    df = df[cols].apply(pd.to_numeric, errors="coerce")
    return df.dropna(subset=["Close"]).sort_index()


def _split_download(raw: pd.DataFrame | None, tickers: list[str]) -> dict[str, pd.DataFrame]:
    """yf.download の結果を {ticker: DataFrame} に分解する。"""
    out: dict[str, pd.DataFrame] = {}
    if raw is None or raw.empty:
        return out
    if isinstance(raw.columns, pd.MultiIndex):
        # group_by="ticker" なら level0 が銘柄。念のため逆順にも対応。
        if "Close" in set(raw.columns.get_level_values(0)):
            raw = raw.swaplevel(0, 1, axis=1)
        level0 = set(raw.columns.get_level_values(0))
        for t in tickers:
            if t not in level0:
                continue
            sub = raw[t]
            if "Close" not in sub.columns:
                continue
            sub = _normalize(sub)
            if len(sub):
                out[t] = sub
    elif len(tickers) == 1 and "Close" in raw.columns:
        sub = _normalize(raw)
        if len(sub):
            out[tickers[0]] = sub
    return out


def download_daily(tickers: list[str], **kwargs) -> dict[str, pd.DataFrame]:
    """日足をバッチ分割＋スリープ＋再試行で一括取得する。

    kwargs は yf.download にそのまま渡す（period / start / end / auto_adjust など）。
    """
    kwargs.setdefault("interval", "1d")
    kwargs.setdefault("auto_adjust", False)
    result: dict[str, pd.DataFrame] = {}
    batches = [tickers[i:i + DOWNLOAD_BATCH_SIZE] for i in range(0, len(tickers), DOWNLOAD_BATCH_SIZE)]

    for bi, batch in enumerate(batches, 1):
        pending = list(batch)
        for attempt in range(DOWNLOAD_MAX_RETRIES):
            try:
                raw = yf.download(
                    pending, group_by="ticker", threads=DOWNLOAD_THREADS,
                    progress=False, **kwargs,
                )
                got = _split_download(raw, pending)
            except Exception as e:  # レート制限(YFRateLimitError)等
                logger.warning("batch %d/%d attempt %d 失敗: %s", bi, len(batches), attempt + 1, e)
                got = {}
            result.update(got)
            pending = [t for t in pending if t not in got]
            if not pending:
                break
            wait = DOWNLOAD_SLEEP_SEC * (2 ** (attempt + 1))
            logger.info("batch %d: %d銘柄取得漏れ → %.0f秒後に再試行", bi, len(pending), wait)
            time.sleep(wait)
        if pending:
            logger.warning("batch %d: 取得できなかった銘柄 %d件: %s", bi, len(pending), ",".join(pending[:20]))
        logger.info("batch %d/%d 完了（累計 %d銘柄）", bi, len(batches), len(result))
        if bi < len(batches):
            time.sleep(DOWNLOAD_SLEEP_SEC)
    return result


# ===================== シグナル判定 =====================
def compute_signals(df: pd.DataFrame, vol_mult: float = VOL_MULTIPLIER) -> pd.DataFrame:
    """日足 DataFrame に指標と判定列を付けて返す。

    各行 t について:
      1. High[t] >= SMA20(Close[t-19..t]) + 3σ
      2. Close[t] <= Close[t-1]          （場中は Close[t] = 現在値）
      3. Volume[t] >= mean(Volume[t-20..t-1]) * vol_mult
    """
    out = df.copy()
    close = out["Close"]
    mid = close.rolling(BB_WINDOW, min_periods=BB_WINDOW).mean()
    sd = close.rolling(BB_WINDOW, min_periods=BB_WINDOW).std(ddof=BB_DDOF)
    out["bb_mid"] = mid
    out["bb_upper"] = mid + BB_SIGMA * sd
    out["prev_close"] = close.shift(1)
    out["vol_avg"] = out["Volume"].shift(1).rolling(VOL_AVG_WINDOW, min_periods=VOL_AVG_WINDOW).mean()
    out["vol_ratio"] = out["Volume"] / out["vol_avg"].replace(0, np.nan)

    out["cond_band"] = out["High"] >= out["bb_upper"]
    out["cond_pullback"] = close <= out["prev_close"]
    out["cond_volume"] = out["Volume"] >= out["vol_avg"] * vol_mult
    out["signal"] = (
        out["cond_band"] & out["cond_pullback"] & out["cond_volume"]
        & out[["bb_upper", "prev_close", "vol_avg"]].notna().all(axis=1)
    )
    return out


# ===================== LINE 通知 =====================
def send_line_push(text: str) -> None:
    """LINE Messaging API の Push メッセージを1通送る。"""
    token = os.environ.get("LINE_CHANNEL_ACCESS_TOKEN")
    user_id = os.environ.get("LINE_USER_ID")
    if not token or not user_id:
        raise RuntimeError("環境変数 LINE_CHANNEL_ACCESS_TOKEN / LINE_USER_ID が未設定です。")

    if len(text) > LINE_TEXT_LIMIT:
        text = text[: LINE_TEXT_LIMIT - 20] + "\n…（文字数上限のため省略）"

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        # 再送時の二重配信防止（同じキーの再送は 409 で弾かれる）
        "X-Line-Retry-Key": str(uuid.uuid4()),
    }
    body = {"to": user_id, "messages": [{"type": "text", "text": text}]}

    last_err = ""
    for attempt in range(3):
        try:
            r = requests.post(LINE_PUSH_URL, headers=headers, json=body, timeout=20)
        except requests.RequestException as e:
            last_err = str(e)
            time.sleep(2 * (attempt + 1))
            continue
        if r.status_code == 200:
            return
        if r.status_code == 409:  # 同じ Retry-Key で既に受理済み
            return
        last_err = f"{r.status_code} {r.text}"
        if r.status_code == 429 and "monthly limit" in r.text.lower():
            break  # 月間上限到達は再試行しても無駄
        if r.status_code == 429 or r.status_code >= 500:
            time.sleep(2 * (attempt + 1))
            continue
        break
    raise RuntimeError(f"LINE送信失敗: {last_err}")
