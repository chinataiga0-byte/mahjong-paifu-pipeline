# mahjong-paifu-pipeline

天鳳公式牌譜アーカイブ（`scc` / `.mjlog`）を規約・負荷制御に沿って収集し、匿名化されたタイプ別プレイヤースタッツ・スタイルベクトル（`speed` / `attack` / `hyper_attack` / `defense` / `teyaku` / `balance`）を集計するパイプラインです。

> **重要（利用規約）**: 天鳳の牌譜・インデックスの再配布は禁止されています。また、自作麻雀ゲームなど「天鳳での対戦を必要としないサービス」への応用は、無償・有償を問わず事前に `support@c-egg.com` へ許諾確認が必要です。詳細は [docs/data_policy.md](docs/data_policy.md) を参照してください。

## 構成

- `docs/data_policy.md`: 公式アーカイブ公開範囲・利用規約・アクセス制御ポリシー
- `src/paifu_collector/`
  - `parser.py`: gzip/平文XML両対応の `.mjlog` パーサ（`GO` タグ判定、暗槓除外、ダブロン/流局判定、破損・途中欠損・過大切断除外）
  - `collector.py`: `manifest.csv` + `state.json` によるレジューム管理、FileIndex 20分周期制御、`size` 差分スキップ、1.5秒以上待機・指数バックオフ・連続エラー停止、`tar.gz`/`zip` バッチ化、日時順 `split` 付与
  - `stats.py`: URLデコード + SHA-256匿名化、`player_stats.csv`・`player_styles.csv`（パーセンタイル分類 + 5次元Zスコアベクトル）・妥当性レポート生成
- `scripts/build_notebook.py`: 上記ロジックを単体バンドルした4セル構成のColabノートブック生成スクリプト
- `notebooks/collect_paifu_colab.ipynb`: `git clone` 不要でColabから「すべて実行」するだけで動く自己完結型ノートブック（初期設定は `MODE = "batch"`・`RUN_HOURS = 8.0` の8時間レジューム収集）
- `tests/`: モック `.mjlog`・モックHTTPを用いたオフライン全件テスト

## テスト実行

```bash
python3 -m pytest -v
```

## ノートブック再生成

```bash
python3 scripts/build_notebook.py
```

## Colab での利用

1. `notebooks/collect_paifu_colab.ipynb` を Colab で開き、「すべて実行」するだけで本番8時間レジューム収集（`MODE = "batch"`・`RUN_HOURS = 8.0`）が走ります（Google Drive 保存先: `/content/drive/MyDrive/mahjong_ai/paifu/`）。
2. 稼働時間を調整したい場合はセル2先頭の `RUN_HOURS` を変更してください（例: `1.0` / `4.0` / `8.0`、`None` なら5,000半荘単位）。100半荘スモークテストを行う場合は `MODE = "smoke"` に変更します。
