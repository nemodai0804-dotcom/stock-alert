# BB+3σ押し目シグナル監視 & 信用買いバックテスト

東証プライム・時価総額1,000億円以上の銘柄から「ボリンジャーバンド+3σ到達 → 前日終値割れ ＋ 出来高急増」を場中に検知して LINE に通知し、同じ条件を過去データで信用買い（ロングのみ）検証するツールです。

## 構成

```
.
├── common.py                 # 共通: データ取得・シグナル判定・LINE送信・休場判定
├── update_universe.py        # 週次: プライム×時価総額1,000億円以上 → data/universe.csv
├── monitor.py                # 場中: シグナル検知 → LINEに1通でまとめて通知
├── backtest.py               # 検証: 信用買いバックテスト → results/*.csv
├── requirements.txt
├── data/universe.csv         # 自動生成（週次ワークフローがコミット）
└── .github/workflows/
    ├── monitor.yml           # 平日 9:00〜15:30 JST 15分おき
    └── update_universe.yml   # 毎週土曜 6:00 JST
```

シグナル判定は `common.compute_signals()` に1か所だけ実装しており、監視とバックテストで同じロジックを使います。

## シグナル条件（日足）

当日を含む20本の終値（場中の当日分は15分ディレイの現在値）で計算します。

| # | 条件 | 定数 |
|---|---|---|
| 1 | 当日高値 ≧ 20日SMA + 3σ | `BB_WINDOW`, `BB_SIGMA`, `BB_DDOF` |
| 2 | 現在値 ≦ 前日終値 | — |
| 3 | 当日出来高 ≧ 直近20営業日（当日除く）平均 × 2.0 | `VOL_AVG_WINDOW`, `VOL_MULTIPLIER` |

σは一般的なチャートソフトと同じ母標準偏差（`BB_DDOF = 0`）です。定数はすべて `common.py` 冒頭にあります。

---

## セットアップ

### 1. LINE Messaging API の準備

1. [LINE Official Account Manager](https://manager.line.biz/) で LINE公式アカウントを作成します（無料のコミュニケーションプランで可）。
2. 公式アカウントの「設定 → Messaging API」で **Messaging APIを利用する** を押し、プロバイダーを選んで有効化します。
3. [LINE Developers コンソール](https://developers.line.biz/console/) を開き、作成されたチャネルを選択します。
4. **チャネルアクセストークン**: 「Messaging API設定」タブ最下部の「チャネルアクセストークン（長期）」で発行 → これが `LINE_CHANNEL_ACCESS_TOKEN`。
5. **ユーザーID**: 「チャネル基本設定」タブ最下部の「あなたのユーザーID」（`U` で始まる33文字）→ これが `LINE_USER_ID`。
6. 「Messaging API設定」タブの QRコードで、自分のスマホのLINEからこの公式アカウントを**友だち追加**します（追加しないと届きません）。
7. 任意: Official Account Manager の「応答設定」で自動応答メッセージをオフにしておくと快適です。

無料枠は月200通です。本ツールは1回の実行で該当銘柄を1通にまとめ、同一営業日・同一銘柄は1回しか通知しません。さらに当月の送信数が `MONTHLY_SEND_LIMIT - MONTHLY_SEND_RESERVE`（既定195通）に達すると送信を止めます。

### 2. GitHub リポジトリの準備

1. このフォルダ一式を GitHub リポジトリに push します。
2. **Settings → Secrets and variables → Actions → New repository secret** で次の2つを登録します。
   - `LINE_CHANNEL_ACCESS_TOKEN`
   - `LINE_USER_ID`
3. **Settings → Actions → General → Workflow permissions** を「Read and write permissions」にします（週次ワークフローが `data/universe.csv` をコミットするため）。

### 3. 初回の銘柄リスト生成

**Actions → Update Universe (weekly) → Run workflow** を実行します。完了すると `data/universe.csv` がコミットされます（時価総額の取得に約1,600銘柄分アクセスするため、15〜40分程度かかります）。

ローカルで作る場合:

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python update_universe.py              # data/universe.csv を生成
python update_universe.py --limit 30   # お試し（data/universe_test.csv に出力）
```

取得失敗が多く抽出数が300銘柄未満になった場合は、壊れたリストで上書きしないよう異常終了します。一時的に時価総額が取れなかった銘柄は、前回リストに載っていれば前回値で残します（`stale=True`）。

### 4. 通知の動作確認

**Actions → Monitor BB+3sigma Pullback → Run workflow** でモードを選びます。

| モード | 内容 |
|---|---|
| `test-notify` | テスト文を1通送信（LINE疎通確認） |
| `dry-run` | 時間・休場チェックを無視して各銘柄の最新足で判定し、結果をログに表示（送信なし） |
| `force` | `dry-run` と同じ判定で実際に送信 |
| `normal` | スケジュール実行と同じ |

ローカルでは次のとおりです。

```bash
export LINE_CHANNEL_ACCESS_TOKEN=xxxx
export LINE_USER_ID=Uxxxx
python monitor.py --test-notify
python monitor.py --force --dry-run --limit 100
```

以後は平日 9:00〜15:30 JST に15分おきで自動実行されます。

---

## バックテスト

```bash
python backtest.py                                   # 直近3年・2エントリー×5決済ルール
python backtest.py --years 2
python backtest.py --start 2023-01-01 --end 2025-12-31
python backtest.py --entry next_open                 # close / next_open / both
python backtest.py --vol-mult 3.0                    # 出来高倍率を変えて比較
python backtest.py --limit 50 --cache                # 少数銘柄で試す・データをキャッシュ
```

### 出力（`results/`）

| ファイル | 内容 |
|---|---|
| `signals_*.csv` | 条件に合致した全シグナル（銘柄・日付・終値・+3σ・出来高倍率） |
| `trades_*.csv` | 全トレード明細（エントリー/決済の日付・価格、決済理由、保有日数、損益率、金利） |
| `summary_*.csv` | エントリー方法×決済ルールごとの集計（画面にも表示） |

### ルール

- 取引は**信用買いのみ**です。空売りはしません。
- エントリーは `close`（シグナル日の終値）と `next_open`（翌営業日の始値）の2種類です。
- 保有日数はすべて**エントリー日から数えたN営業日後の終値**です。

| 決済ルール | 内容 |
|---|---|
| `hold_1d` / `hold_3d` / `hold_5d` | N営業日後の終値で決済 |
| `tp5_sl3_close` | 終値が +5% 以上 / −3% 以下になった日の終値で決済。未到達なら5営業日目の終値 |
| `tp5_sl3_limit` | 高値が +5%、安値が −3% に触れた時点でその価格で約定（指値・逆指値想定）。寄り付きで窓を開けて超えた場合は始値で約定。同じ日に両方触れた場合は保守的に損切り扱い。未到達なら5営業日目の終値 |

`backtest.py` 冒頭の `EXIT_RULES` を編集すれば、利確・損切り幅や日数を変えたルールを追加できます。

### 集計指標

| 列 | 意味 |
|---|---|
| `trades` / `win_rate_%` | 総トレード数 / 勝率（金利控除後で勝ち） |
| `avg_gross_%` / `avg_net_%` | 平均損益率（金利控除前 / 控除後） |
| `PF_net` | プロフィットファクター（控除後の総利益 ÷ 総損失） |
| `cum_gross_%` / `cum_net_%` | 累計リターン（1トレード同額投入の単利合計） |
| `compound_net_%` | 決済日順に全額を回した場合の複利（ポジションの重複を考慮しない参考値） |
| `max_dd_%pt` | 単利累計曲線の最大ドローダウン（1トレードの投入額に対する%pt） |
| `interest_total_%` | 控除した信用金利の合計 |

信用金利は年2.8% × 保有暦日数 ÷ 365 の概算で、日計りも1日分とします。手数料は `COMMISSION_ROUNDTRIP`（既定0）で設定できます。

---

## 運用上の注意

- **レート制限**: `yf.download()` で100銘柄ずつ一括取得し、バッチ間に3秒スリープ、取得漏れは指数バックオフで再試行します。429が頻発する場合は `common.py` の `DOWNLOAD_BATCH_SIZE` を下げるか、`DOWNLOAD_SLEEP_SEC` を上げてください。GitHub Actions のIPは共有のため、手元のPCよりも制限を受けやすいことがあります。
- **重複通知防止**: 通知済みの銘柄は `state/monitor_state.json` に記録し、Actions のキャッシュで次回実行へ引き継ぎます。キャッシュが消えた場合（7日以上未使用など）は、その日に限り再通知される可能性があります。
- **休場日**: 土日・祝日（`jpholiday`）・12/31〜1/3 はスキップします。臨時休場やデータ未更新の日は、当日の足がある銘柄が30%未満であればスキップします。寄り直後（9:00台前半）は15分ディレイのため当日足がまだなく、スキップされるのが正常です。
- **cron の遅延**: GitHub Actions のスケジュール実行は混雑時に数分〜十数分遅れたり、まれに間引かれたりします。そのため受付時間は 15:50 までにしています。
- **実行時間（無料枠）**: 1回2〜4分 × 1日27回 × 月約20営業日で、月1,000〜2,000分程度です。privateリポジトリの無料枠（月2,000分）を超えそうなら、publicリポジトリにするか cron を30分間隔にしてください。
- **60日ルール**: リポジトリに60日間コミットがないとスケジュール実行が自動停止しますが、週次の銘柄リスト更新コミットで通常は回避できます。

## バックテストの解釈上の注意

- **場中検知と検証のズレ**: 監視は場中の途中経過（その時点の高値・現在値・途中までの出来高）で判定しますが、バックテストは確定した日足で判定します。場中に一度条件を満たしても引けでは外れることがあり、その逆もあります。出来高条件は、場中の途中出来高を20日平均（1日分）と比べるため、後場ほど成立しやすくなります。
- **生存者バイアス**: 現在のユニバース（現時点の時価総額1,000億円以上）で過去を検証しているため、上場廃止や時価総額が縮小した銘柄は含まれません。
- **価格調整**: バックテストは分割・配当調整済み価格（`auto_adjust=True`）、監視は分割調整のみの実価格を使います。
- **約定の仮定**: スリッページや板の厚さは考慮していません。`limit` 判定は日足の高安値だけで判定するため、同日内の到達順序はわかりません（損切り優先で保守的に処理しています）。
- yfinance は Yahoo! Finance の非公式APIです。仕様変更でデータが取れなくなる場合があるほか、値の欠損や誤りもありえます。

本ツールは情報提供を目的としたもので、投資助言ではありません。売買の判断はご自身の責任で行ってください。
