"""Generate standalone 4-cell Colab notebook bundling src/paifu_collector."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = ROOT / "src" / "paifu_collector"
OUTPUT_PATH = ROOT / "notebooks" / "collect_paifu_colab.ipynb"

_RELATIVE_IMPORT_RE = re.compile(r"^\s*from\s+\.[A-Za-z0-9_.]+\s+import\s+")
_FUTURE_IMPORT_RE = re.compile(r"^\s*from\s+__future__\s+import\s+annotations\s*$")


def _strip_internal_imports(source: str) -> str:
    """Remove __future__ and package-relative imports (handling multiline parenthesized blocks)."""
    lines = source.splitlines()
    kept: list[str] = []
    skipping_parens = False

    for line in lines:
        if skipping_parens:
            if ")" in line:
                skipping_parens = False
            continue
        if _FUTURE_IMPORT_RE.match(line):
            continue
        if _RELATIVE_IMPORT_RE.match(line):
            if "(" in line and ")" not in line:
                skipping_parens = True
            continue
        kept.append(line)

    return "\n".join(kept).strip()


def _to_source_lines(code: str) -> list[str]:
    text = code.rstrip() + "\n"
    return [line + "\n" for line in text.split("\n")[:-1]]


def build_bundle_code() -> str:
    parts = [
        "from __future__ import annotations",
        "",
        "import os",
        "import time as _time",
        "from pathlib import Path",
        "",
        "# 1. Google Drive マウント（Colab実行時のみ・マウント済みならスキップ＋自動リトライ1回）",
        "IN_COLAB = False",
        "try:",
        "    from google.colab import drive as _colab_drive  # type: ignore",
        "    IN_COLAB = True",
        "except ImportError:",
        "    _colab_drive = None",
        "    print('ローカル環境のため Google Drive マウントをスキップしました。', flush=True)",
        "",
        "if _colab_drive is not None:",
        "    if os.path.isdir('/content/drive/MyDrive'):",
        "        print('Google Drive は既にマウント済みです。', flush=True)",
        "    else:",
        "        _last_mount_err = None",
        "        for _attempt in range(1, 3):",
        "            try:",
        "                _colab_drive.mount('/content/drive')",
        "                _last_mount_err = None",
        "                break",
        "            except Exception as _exc:",
        "                _last_mount_err = _exc",
        "                if _attempt < 2:",
        "                    print(f'[リトライ {_attempt}/1] Google Drive マウントに失敗 ({type(_exc).__name__})。3秒後に再試行します...', flush=True)",
        "                    _time.sleep(3)",
        "        if _last_mount_err is not None:",
        "            raise RuntimeError(",
        "                'Google Drive のマウントに失敗しました。iPhone の Brave では以下の3点を確認してください:\\n'",
        "                '1. 画面右下のライオンアイコンから colab.research.google.com の Shields を OFF にする（または Safari / Chrome で開く）\\n'",
        "                '2. 右上が Reconnect 表示ならタップして再接続してから「すべて実行」を押す\\n'",
        "                '3. Google Drive の許可ポップアップが出るまで別アプリへ切り替えず、全項目にチェックを入れて許可する\\n'",
        "                f'元のエラー: {type(_last_mount_err).__name__}: {_last_mount_err}'",
        "            ) from _last_mount_err",
        "",
        "# 2. 必要ライブラリ確認（本パイプラインはPython標準ライブラリのみで動作）",
        "print('準備完了: 標準ライブラリのみで自己完結動作します（git clone不要）。', flush=True)",
        "",
    ]

    for module_name in ("parser.py", "collector.py", "stats.py"):
        module_src = (SRC_DIR / module_name).read_text(encoding="utf-8")
        cleaned = _strip_internal_imports(module_src)
        parts.append(f"# === Bundled from src/paifu_collector/{module_name} ===")
        parts.append(cleaned)
        parts.append("")

    return "\n".join(parts)


CELL_2_CONFIG = '''# === 設定セル（編集なしで「すべて実行」するだけで本番8時間収集が走ります） ===
RUN_HOURS = 8.0  # ★ 1回の稼働時間（時間単位。例: 1.0 / 2.5 / 5.0 / 8.0。None なら5,000半荘単位）
MODE = "batch"   # 本番収集: "batch" / 100半荘動作テスト: "smoke"
AUTO_DISCONNECT = True
SAVE_DIR = os.environ.get("PAIFU_SAVE_DIR", "/content/drive/MyDrive/mahjong_ai/paifu/")
ALLOW_TOKUJOU = False  # ローカル保有の特上卓牌譜を含める場合のみ True
MIN_INTERVAL_SEC = 1.6  # 天鳳規約遵守のため 1.5秒以上必須
TARGET_TOTAL_GAMES = 50000
INCLUDE_OLD_INDEX = True

if MODE == "smoke":
    TARGET_NEW_GAMES = 100
    EFFECTIVE_MAX_TOTAL = 100
    MAX_RUNTIME_SEC = None
    ARCHIVE_CHUNK_SIZE = 100
    MIN_GAMES_FOR_STYLE = 2
    PROGRESS_EVERY = 10
elif MODE == "batch":
    if RUN_HOURS is not None and RUN_HOURS <= 0:
        raise ValueError(f"RUN_HOURS must be > 0 or None, got {RUN_HOURS!r}")
    MAX_RUNTIME_SEC = float(RUN_HOURS) * 3600.0 if RUN_HOURS is not None else None
    TARGET_NEW_GAMES = TARGET_TOTAL_GAMES if MAX_RUNTIME_SEC is not None else 5000
    EFFECTIVE_MAX_TOTAL = TARGET_TOTAL_GAMES
    ARCHIVE_CHUNK_SIZE = 1000
    MIN_GAMES_FOR_STYLE = 30
    PROGRESS_EVERY = 100
else:
    raise ValueError(f"Unknown MODE: {MODE!r}. Use 'smoke' or 'batch'.")

os.makedirs(SAVE_DIR, exist_ok=True)
print(
    f"MODE={MODE} | RUN_HOURS={RUN_HOURS} | TARGET_NEW_GAMES={TARGET_NEW_GAMES} | "
    f"MAX_TOTAL={EFFECTIVE_MAX_TOTAL} | ARCHIVE_CHUNK_SIZE={ARCHIVE_CHUNK_SIZE} | "
    f"MIN_GAMES_FOR_STYLE={MIN_GAMES_FOR_STYLE} | PROGRESS_EVERY={PROGRESS_EVERY} | "
    f"SAVE_DIR={SAVE_DIR}"
)
'''

CELL_3_RUN = '''# === 収集・アーカイブ化・匿名スタッツ集計・妥当性レポート ===
client = PoliteHttpClient(
    min_interval_sec=MIN_INTERVAL_SEC,
    user_agent=DEFAULT_USER_AGENT,
    timeout_sec=15.0,
    max_retries=3,
    base_backoff_sec=2.0,
    max_consecutive_errors=5,
)
collector = PaifuCollector(
    SAVE_DIR,
    http_client=client,
    allow_tokujou=ALLOW_TOKUJOU,
    archive_chunk_size=ARCHIVE_CHUNK_SIZE,
    archive_format="tar.gz",
)

summary = collector.collect(
    target_new_games=TARGET_NEW_GAMES,
    max_total_games=EFFECTIVE_MAX_TOTAL,
    include_old_index=INCLUDE_OLD_INDEX,
    progress_every=PROGRESS_EVERY,
    progress_fn=lambda msg: print(msg, flush=True),
    catch_interrupt=True,
    max_runtime_sec=MAX_RUNTIME_SEC,
)

if summary.stopped_by_time_limit:
    print(f"[時間到達] 設定した稼働時間 ({RUN_HOURS:g}時間) に到達したため、ここまでの取得分を保存し集計レポートを表示します。", flush=True)
if summary.stopped_by_user:
    print("[中断保存] 手動停止を検知しました。ここまでの取得分を保存し、集計レポートを表示します。", flush=True)
if summary.stopped_due_to_errors:
    print(f"[警告] 連続エラーのため安全停止しました: {summary.stop_reason}", flush=True)
if summary.used_cached_index:
    print("[情報] FileIndex取得から20分以内のためキャッシュを使用しました。", flush=True)

stats_rows = aggregate_from_save_dir(SAVE_DIR, allow_tokujou=ALLOW_TOKUJOU)
style_rows = classify_player_styles(
    stats_rows,
    min_games=MIN_GAMES_FOR_STYLE,
    allow_tokujou_upper=True,
)

stats_csv_path = Path(SAVE_DIR) / "player_stats.csv"
styles_csv_path = Path(SAVE_DIR) / "player_styles.csv"
write_player_stats_csv(stats_rows, stats_csv_path)
write_player_styles_csv(style_rows, styles_csv_path)

report_rejected_counts = (
    summary.rejected_counts
    if summary.attempted_parses > 0
    else dict(collector.state.get("rejected_counts", {}))
)
report = build_validity_report(
    attempted_parses=summary.attempted_parses,
    valid_parses=summary.valid_parses,
    rejected_counts=report_rejected_counts,
    stats_rows=stats_rows,
    style_rows=style_rows,
    manifest_rows=collector.manifest_rows,
    elapsed_sec=summary.elapsed_sec,
    newly_collected=summary.newly_collected,
    total_collected=summary.total_collected,
    target_total_games=TARGET_TOTAL_GAMES,
    min_interval_sec=MIN_INTERVAL_SEC,
    run_hours=(float(RUN_HOURS) if MODE == "batch" and RUN_HOURS is not None else None),
)

print(format_validity_report(report), flush=True)
print(f"保存先: manifest={collector.manifest_path}, stats={stats_csv_path}, styles={styles_csv_path}", flush=True)
if summary.archives_created:
    print(f"作成アーカイブ: {summary.archives_created}", flush=True)
'''

CELL_4_DISCONNECT = '''# === 完了後の Drive 同期フラッシュ ＆ ランタイム自動切断 ===
if AUTO_DISCONNECT and not getattr(summary, "stopped_by_user", False):
    try:
        from google.colab import drive as _colab_drive  # type: ignore
        if hasattr(_colab_drive, "flush_and_unmount"):
            print("Google Drive への書き込みを同期フラッシュしています...", flush=True)
            _colab_drive.flush_and_unmount()
    except Exception as _flush_exc:
        print(f"[情報] Drive フラッシュ完了/スキップ: {_flush_exc}", flush=True)
    try:
        from google.colab import runtime as _colab_runtime  # type: ignore
        print("処理完了: Colabランタイムを自動切断します。", flush=True)
        _colab_runtime.unassign()
    except ImportError:
        print("AUTO_DISCONNECT=True（Colab外環境のため切断をスキップ）", flush=True)
elif getattr(summary, "stopped_by_user", False):
    print("手動停止されたため、ランタイム接続を維持します。", flush=True)
else:
    print("AUTO_DISCONNECT=False のためランタイム接続を維持します。", flush=True)
'''


def make_code_cell(code: str, cell_id: str) -> dict:
    return {
        "cell_type": "code",
        "execution_count": None,
        "id": cell_id,
        "metadata": {},
        "outputs": [],
        "source": _to_source_lines(code),
    }


def main() -> None:
    cell_1_code = build_bundle_code()
    notebook = {
        "cells": [
            make_code_cell(cell_1_code, "cell-1-mount-and-bundle"),
            make_code_cell(CELL_2_CONFIG, "cell-2-config"),
            make_code_cell(CELL_3_RUN, "cell-3-collect-and-report"),
            make_code_cell(CELL_4_DISCONNECT, "cell-4-auto-disconnect"),
        ],
        "metadata": {
            "kernelspec": {
                "display_name": "Python 3",
                "language": "python",
                "name": "python3",
            },
            "language_info": {
                "name": "python",
                "version": "3.12",
            },
            "colab": {
                "name": "collect_paifu_colab.ipynb",
                "provenance": [],
            },
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }
    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(json.dumps(notebook, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"Generated {OUTPUT_PATH} with {len(notebook['cells'])} cells.")


if __name__ == "__main__":
    main()
