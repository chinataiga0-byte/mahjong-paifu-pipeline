"""Player anonymization, statistics aggregation, percentile style classification, and reporting."""

from __future__ import annotations

import bisect
import csv
import hashlib
import json
import math
import os
import tarfile
import urllib.parse
import zipfile
import zlib
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .parser import TEYAKU_YAKU_IDS, MjlogRejectError, ParsedGame, parse_mjlog

# Reference statistics from Tenhou Phoenix Room 4p hanchan aka-ari (2023, koba::blog).
PHOENIX_REFERENCE_STATS: dict[str, float] = {
    "agari_rate": 0.211,
    "houjuu_rate": 0.124,
    "furo_rate": 0.326,
    "riichi_rate": 0.184,
    "avg_agari_points": 5789.0,
}

STYLE_VECTOR_FIELDS: tuple[str, ...] = (
    "furo_rate",
    "riichi_rate",
    "houjuu_rate",
    "avg_agari_points",
    "teyaku_rate",
)

PLAYER_STATS_FIELDNAMES = (
    "player_id",
    "games",
    "houou_games",
    "tokujou_games",
    "max_dan",
    "max_rate",
    "total_rounds",
    "furo_rounds",
    "riichi_rounds",
    "agari_count",
    "houjuu_rounds",
    "total_agari_points",
    "teyaku_hits",
    "furo_rate",
    "riichi_rate",
    "agari_rate",
    "houjuu_rate",
    "avg_agari_points",
    "teyaku_rate",
)

PLAYER_STYLES_FIELDNAMES = (
    "player_id",
    "style",
    "games",
    "houou_games",
    "tokujou_games",
    "max_dan",
    "max_rate",
    "furo_rate",
    "riichi_rate",
    "agari_rate",
    "houjuu_rate",
    "avg_agari_points",
    "teyaku_rate",
    "pct_furo_rate",
    "pct_riichi_rate",
    "pct_agari_rate",
    "pct_houjuu_rate",
    "pct_avg_agari_points",
    "pct_teyaku_rate",
    "z_furo_rate",
    "z_riichi_rate",
    "z_houjuu_rate",
    "z_avg_agari_points",
    "z_teyaku_rate",
    "z_agari_rate",
    "style_vector",
)


@dataclass(frozen=True)
class PlayerStatsRow:
    """Aggregated per-player statistics keyed by SHA-256 anonymized ID."""

    player_id: str
    games: int
    houou_games: int
    tokujou_games: int
    max_dan: int
    max_rate: float
    total_rounds: int
    furo_rounds: int
    riichi_rounds: int
    agari_count: int
    houjuu_rounds: int
    total_agari_points: int
    teyaku_hits: int
    furo_rate: float
    riichi_rate: float
    agari_rate: float
    houjuu_rate: float
    avg_agari_points: float
    teyaku_rate: float


@dataclass(frozen=True)
class PlayerStyleRow:
    """Style label, empirical percentiles, and 5D Z-score vector for a qualified player."""

    player_id: str
    style: str
    games: int
    houou_games: int
    tokujou_games: int
    max_dan: int
    max_rate: float
    furo_rate: float
    riichi_rate: float
    agari_rate: float
    houjuu_rate: float
    avg_agari_points: float
    teyaku_rate: float
    pct_furo_rate: float
    pct_riichi_rate: float
    pct_agari_rate: float
    pct_houjuu_rate: float
    pct_avg_agari_points: float
    pct_teyaku_rate: float
    z_furo_rate: float
    z_riichi_rate: float
    z_houjuu_rate: float
    z_avg_agari_points: float
    z_teyaku_rate: float
    z_agari_rate: float
    style_vector: tuple[float, float, float, float, float]


def anonymize_player_name(raw_or_decoded_name: str, *, already_decoded: bool = True) -> str:
    """URL-decode (if needed) and hash a player name with SHA-256."""
    decoded = (
        raw_or_decoded_name
        if already_decoded
        else urllib.parse.unquote(raw_or_decoded_name, encoding="utf-8")
    )
    return hashlib.sha256(decoded.encode("utf-8")).hexdigest()


def aggregate_player_stats(games: Iterable[ParsedGame]) -> list[PlayerStatsRow]:
    """Aggregate per-player metrics from parsed games (deduplicated by non-empty log_id)."""
    buckets: dict[str, dict[str, Any]] = {}
    seen_log_ids: set[str] = set()

    for game in games:
        if game.log_id:
            if game.log_id in seen_log_ids:
                continue
            seen_log_ids.add(game.log_id)

        seat_to_pid: dict[int, str] = {}
        for player in game.players:
            pid = anonymize_player_name(player.decoded_name, already_decoded=True)
            seat_to_pid[player.seat] = pid
            b = buckets.get(pid)
            if b is None:
                b = {
                    "games": 0,
                    "houou_games": 0,
                    "tokujou_games": 0,
                    "max_dan": player.dan,
                    "max_rate": player.rate,
                    "total_rounds": 0,
                    "furo_rounds": 0,
                    "riichi_rounds": 0,
                    "agari_count": 0,
                    "houjuu_rounds": 0,
                    "total_agari_points": 0,
                    "teyaku_hits": 0,
                }
                buckets[pid] = b
            b["games"] += 1
            if game.rule.table_tier == "houou":
                b["houou_games"] += 1
            elif game.rule.table_tier == "tokujou":
                b["tokujou_games"] += 1
            if player.dan > b["max_dan"]:
                b["max_dan"] = player.dan
            if player.rate > b["max_rate"]:
                b["max_rate"] = player.rate

        for rnd in game.rounds:
            for seat in range(4):
                pid = seat_to_pid[seat]
                b = buckets[pid]
                b["total_rounds"] += 1
                if seat in rnd.furo_seats:
                    b["furo_rounds"] += 1
                if seat in rnd.riichi_seats:
                    b["riichi_rounds"] += 1
                if seat in rnd.houjuu_seats:
                    b["houjuu_rounds"] += 1
            for agari in rnd.agari_list:
                b = buckets[seat_to_pid[agari.who]]
                b["agari_count"] += 1
                b["total_agari_points"] += agari.points
                if any(y_id in TEYAKU_YAKU_IDS for y_id in agari.yaku_ids):
                    b["teyaku_hits"] += 1

    rows: list[PlayerStatsRow] = []
    for pid in sorted(buckets.keys()):
        b = buckets[pid]
        tr = b["total_rounds"]
        ac = b["agari_count"]
        rows.append(
            PlayerStatsRow(
                player_id=pid,
                games=b["games"],
                houou_games=b["houou_games"],
                tokujou_games=b["tokujou_games"],
                max_dan=b["max_dan"],
                max_rate=round(float(b["max_rate"]), 2),
                total_rounds=tr,
                furo_rounds=b["furo_rounds"],
                riichi_rounds=b["riichi_rounds"],
                agari_count=ac,
                houjuu_rounds=b["houjuu_rounds"],
                total_agari_points=b["total_agari_points"],
                teyaku_hits=b["teyaku_hits"],
                furo_rate=b["furo_rounds"] / tr if tr > 0 else 0.0,
                riichi_rate=b["riichi_rounds"] / tr if tr > 0 else 0.0,
                agari_rate=ac / tr if tr > 0 else 0.0,
                houjuu_rate=b["houjuu_rounds"] / tr if tr > 0 else 0.0,
                avg_agari_points=b["total_agari_points"] / ac if ac > 0 else 0.0,
                teyaku_rate=b["teyaku_hits"] / ac if ac > 0 else 0.0,
            )
        )
    return rows


def iter_archived_games(save_dir: str | Path, *, allow_tokujou: bool = False) -> Iterable[ParsedGame]:
    """Stream ParsedGame objects directly from tar.gz/zip archives listed in manifest.csv."""
    base = Path(save_dir)
    manifest_path = base / "manifest.csv"
    if not manifest_path.is_file():
        return

    members_by_archive: dict[str, list[tuple[str, str, str]]] = {}
    with manifest_path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            archive_rel = row.get("archive_file", "")
            member_name = row.get("member_name", "")
            log_id = row.get("log_id", "")
            match_time = row.get("match_time", "")
            if not archive_rel or not member_name:
                continue
            members_by_archive.setdefault(archive_rel, []).append((member_name, log_id, match_time))

    seen_ids: set[str] = set()
    for archive_rel, items in sorted(members_by_archive.items()):
        archive_path = base / archive_rel
        if not archive_path.is_file():
            continue
        wanted = {member_name: (log_id, match_time) for member_name, log_id, match_time in items}
        if archive_rel.endswith(".tar.gz") or archive_rel.endswith(".tgz"):
            try:
                tf_ctx = tarfile.open(archive_path, mode="r:gz")
            except (tarfile.TarError, EOFError, OSError):
                continue
            with tf_ctx as tf:
                try:
                    members = tf.getmembers()
                except (tarfile.TarError, EOFError, OSError):
                    continue
                for member in members:
                    if not member.isfile() or member.name not in wanted:
                        continue
                    log_id, match_time = wanted[member.name]
                    if log_id in seen_ids:
                        continue
                    try:
                        extracted = tf.extractfile(member)
                        if extracted is None:
                            continue
                        raw = extracted.read()
                    except (tarfile.TarError, EOFError, OSError):
                        continue
                    seen_ids.add(log_id)
                    try:
                        game = parse_mjlog(
                            raw,
                            log_id=log_id,
                            match_time=match_time,
                            allow_tokujou=allow_tokujou,
                        )
                    except MjlogRejectError:
                        continue
                    yield game
        elif archive_rel.endswith(".zip"):
            try:
                zf_ctx = zipfile.ZipFile(archive_path, mode="r")
            except (zipfile.BadZipFile, EOFError, OSError):
                continue
            with zf_ctx as zf:
                for info in zf.infolist():
                    if info.is_dir() or info.filename not in wanted:
                        continue
                    log_id, match_time = wanted[info.filename]
                    if log_id in seen_ids:
                        continue
                    try:
                        raw = zf.read(info)
                    except (zipfile.BadZipFile, EOFError, OSError, zlib.error):
                        continue
                    seen_ids.add(log_id)
                    try:
                        game = parse_mjlog(
                            raw,
                            log_id=log_id,
                            match_time=match_time,
                            allow_tokujou=allow_tokujou,
                        )
                    except MjlogRejectError:
                        continue
                    yield game


def aggregate_from_save_dir(save_dir: str | Path, *, allow_tokujou: bool = False) -> list[PlayerStatsRow]:
    """Aggregate player_stats rows from all archived games under save_dir."""
    return aggregate_player_stats(iter_archived_games(save_dir, allow_tokujou=allow_tokujou))


def _empirical_percentiles(values: list[float]) -> list[float]:
    n = len(values)
    if n == 0:
        return []
    sorted_vals = sorted(values)
    result: list[float] = []
    for v in values:
        left = bisect.bisect_left(sorted_vals, v)
        right = bisect.bisect_right(sorted_vals, v)
        result.append((left + 0.5 * (right - left)) / n)
    return result


def _z_scores(values: list[float]) -> list[float]:
    n = len(values)
    if n == 0:
        return []
    mean = sum(values) / n
    variance = sum((x - mean) ** 2 for x in values) / n
    std = math.sqrt(variance)
    if std == 0.0:
        return [0.0] * n
    return [(x - mean) / std for x in values]


def _assign_style_label(
    pct_furo: float,
    pct_riichi: float,
    pct_agari: float,
    pct_houjuu: float,
    pct_points: float,
    pct_teyaku: float,
) -> str:
    if pct_houjuu >= 0.75 and max(pct_riichi, pct_agari, pct_furo) >= 0.70:
        return "hyper_attack"
    if pct_teyaku >= 0.75:
        return "teyaku"
    if pct_furo >= 0.70 and pct_points <= 0.55:
        return "speed"
    if pct_houjuu <= 0.25:
        return "defense"
    if pct_riichi >= 0.70 or (pct_agari >= 0.65 and pct_points >= 0.60):
        return "attack"
    return "balance"


def classify_player_styles(
    stats_rows: list[PlayerStatsRow],
    *,
    min_games: int = 30,
    allow_tokujou_upper: bool = True,
) -> list[PlayerStyleRow]:
    """Classify qualified players using population percentiles and compute 5D Z-score vectors."""
    candidates = [r for r in stats_rows if r.games >= min_games]
    if not candidates:
        return []

    has_houou = any(r.houou_games > 0 for r in candidates)
    population = [
        r
        for r in candidates
        if r.houou_games > 0
        or (
            allow_tokujou_upper
            and (r.max_dan >= 16 or r.max_rate >= 2000.0 or not has_houou)
        )
    ]
    if not population:
        return []

    furo_vals = [r.furo_rate for r in population]
    riichi_vals = [r.riichi_rate for r in population]
    agari_vals = [r.agari_rate for r in population]
    houjuu_vals = [r.houjuu_rate for r in population]
    points_vals = [r.avg_agari_points for r in population]
    teyaku_vals = [r.teyaku_rate for r in population]

    pct_furo = _empirical_percentiles(furo_vals)
    pct_riichi = _empirical_percentiles(riichi_vals)
    pct_agari = _empirical_percentiles(agari_vals)
    pct_houjuu = _empirical_percentiles(houjuu_vals)
    pct_points = _empirical_percentiles(points_vals)
    pct_teyaku = _empirical_percentiles(teyaku_vals)

    z_furo = _z_scores(furo_vals)
    z_riichi = _z_scores(riichi_vals)
    z_houjuu = _z_scores(houjuu_vals)
    z_points = _z_scores(points_vals)
    z_teyaku = _z_scores(teyaku_vals)
    z_agari = _z_scores(agari_vals)

    styled: list[PlayerStyleRow] = []
    for i, r in enumerate(population):
        style = _assign_style_label(
            pct_furo[i],
            pct_riichi[i],
            pct_agari[i],
            pct_houjuu[i],
            pct_points[i],
            pct_teyaku[i],
        )
        vec = (
            round(z_furo[i], 6),
            round(z_riichi[i], 6),
            round(z_houjuu[i], 6),
            round(z_points[i], 6),
            round(z_teyaku[i], 6),
        )
        styled.append(
            PlayerStyleRow(
                player_id=r.player_id,
                style=style,
                games=r.games,
                houou_games=r.houou_games,
                tokujou_games=r.tokujou_games,
                max_dan=r.max_dan,
                max_rate=r.max_rate,
                furo_rate=r.furo_rate,
                riichi_rate=r.riichi_rate,
                agari_rate=r.agari_rate,
                houjuu_rate=r.houjuu_rate,
                avg_agari_points=r.avg_agari_points,
                teyaku_rate=r.teyaku_rate,
                pct_furo_rate=pct_furo[i],
                pct_riichi_rate=pct_riichi[i],
                pct_agari_rate=pct_agari[i],
                pct_houjuu_rate=pct_houjuu[i],
                pct_avg_agari_points=pct_points[i],
                pct_teyaku_rate=pct_teyaku[i],
                z_furo_rate=z_furo[i],
                z_riichi_rate=z_riichi[i],
                z_houjuu_rate=z_houjuu[i],
                z_avg_agari_points=z_points[i],
                z_teyaku_rate=z_teyaku[i],
                z_agari_rate=z_agari[i],
                style_vector=vec,
            )
        )
    return styled


def write_player_stats_csv(rows: list[PlayerStatsRow], path: str | Path) -> None:
    """Atomically write player_stats.csv."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=PLAYER_STATS_FIELDNAMES)
        writer.writeheader()
        for r in rows:
            writer.writerow(
                {
                    "player_id": r.player_id,
                    "games": r.games,
                    "houou_games": r.houou_games,
                    "tokujou_games": r.tokujou_games,
                    "max_dan": r.max_dan,
                    "max_rate": f"{r.max_rate:.2f}",
                    "total_rounds": r.total_rounds,
                    "furo_rounds": r.furo_rounds,
                    "riichi_rounds": r.riichi_rounds,
                    "agari_count": r.agari_count,
                    "houjuu_rounds": r.houjuu_rounds,
                    "total_agari_points": r.total_agari_points,
                    "teyaku_hits": r.teyaku_hits,
                    "furo_rate": f"{r.furo_rate:.6f}",
                    "riichi_rate": f"{r.riichi_rate:.6f}",
                    "agari_rate": f"{r.agari_rate:.6f}",
                    "houjuu_rate": f"{r.houjuu_rate:.6f}",
                    "avg_agari_points": f"{r.avg_agari_points:.2f}",
                    "teyaku_rate": f"{r.teyaku_rate:.6f}",
                }
            )
    os.replace(tmp, out)


def write_player_styles_csv(rows: list[PlayerStyleRow], path: str | Path) -> None:
    """Atomically write player_styles.csv including 5D Z-score style_vector."""
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    with tmp.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=PLAYER_STYLES_FIELDNAMES)
        writer.writeheader()
        for r in rows:
            writer.writerow(
                {
                    "player_id": r.player_id,
                    "style": r.style,
                    "games": r.games,
                    "houou_games": r.houou_games,
                    "tokujou_games": r.tokujou_games,
                    "max_dan": r.max_dan,
                    "max_rate": f"{r.max_rate:.2f}",
                    "furo_rate": f"{r.furo_rate:.6f}",
                    "riichi_rate": f"{r.riichi_rate:.6f}",
                    "agari_rate": f"{r.agari_rate:.6f}",
                    "houjuu_rate": f"{r.houjuu_rate:.6f}",
                    "avg_agari_points": f"{r.avg_agari_points:.2f}",
                    "teyaku_rate": f"{r.teyaku_rate:.6f}",
                    "pct_furo_rate": f"{r.pct_furo_rate:.6f}",
                    "pct_riichi_rate": f"{r.pct_riichi_rate:.6f}",
                    "pct_agari_rate": f"{r.pct_agari_rate:.6f}",
                    "pct_houjuu_rate": f"{r.pct_houjuu_rate:.6f}",
                    "pct_avg_agari_points": f"{r.pct_avg_agari_points:.6f}",
                    "pct_teyaku_rate": f"{r.pct_teyaku_rate:.6f}",
                    "z_furo_rate": f"{r.z_furo_rate:.6f}",
                    "z_riichi_rate": f"{r.z_riichi_rate:.6f}",
                    "z_houjuu_rate": f"{r.z_houjuu_rate:.6f}",
                    "z_avg_agari_points": f"{r.z_avg_agari_points:.6f}",
                    "z_teyaku_rate": f"{r.z_teyaku_rate:.6f}",
                    "z_agari_rate": f"{r.z_agari_rate:.6f}",
                    "style_vector": json.dumps(list(r.style_vector)),
                }
            )
    os.replace(tmp, out)


def build_validity_report(
    *,
    attempted_parses: int,
    valid_parses: int,
    rejected_counts: dict[str, int],
    stats_rows: list[PlayerStatsRow],
    style_rows: list[PlayerStyleRow],
    manifest_rows: list[dict[str, Any]],
    elapsed_sec: float,
    newly_collected: int,
    total_collected: int,
    target_total_games: int = 50000,
    min_interval_sec: float = 1.6,
    run_hours: float | None = None,
) -> dict[str, Any]:
    """Compute a structured validity and ETA report for smoke/batch runs."""
    total_rounds = sum(r.total_rounds for r in stats_rows)
    total_agari = sum(r.agari_count for r in stats_rows)
    total_houjuu = sum(r.houjuu_rounds for r in stats_rows)
    total_furo = sum(r.furo_rounds for r in stats_rows)
    total_riichi = sum(r.riichi_rounds for r in stats_rows)
    total_points = sum(r.total_agari_points for r in stats_rows)
    total_teyaku = sum(r.teyaku_hits for r in stats_rows)

    remaining = max(0, target_total_games - total_collected)
    if newly_collected > 0 and elapsed_sec > 0:
        sec_per_game = max(elapsed_sec / newly_collected, min_interval_sec)
    else:
        sec_per_game = min_interval_sec
    eta_hours = (remaining * sec_per_game) / 3600.0
    eta_runs = (
        math.ceil(eta_hours / run_hours)
        if (run_hours is not None and run_hours > 0 and remaining > 0)
        else 0
    )

    split_counts = dict(sorted(Counter(str(r.get("split", "")) for r in manifest_rows).items()))
    style_counts = dict(sorted(Counter(r.style for r in style_rows).items()))

    report_attempted = attempted_parses
    report_valid = valid_parses
    if report_attempted == 0 and total_collected > 0:
        report_valid = total_collected
        report_attempted = total_collected + sum(int(v) for v in rejected_counts.values())

    return {
        "attempted_parses": report_attempted,
        "valid_parses": report_valid,
        "parse_success_rate": (report_valid / report_attempted) if report_attempted > 0 else 0.0,
        "rejected_counts": dict(sorted(rejected_counts.items())),
        "total_collected": total_collected,
        "newly_collected": newly_collected,
        "unique_players": len(stats_rows),
        "styled_players": len(style_rows),
        "total_player_rounds": total_rounds,
        "avg_agari_rate": (total_agari / total_rounds) if total_rounds > 0 else 0.0,
        "avg_houjuu_rate": (total_houjuu / total_rounds) if total_rounds > 0 else 0.0,
        "avg_furo_rate": (total_furo / total_rounds) if total_rounds > 0 else 0.0,
        "avg_riichi_rate": (total_riichi / total_rounds) if total_rounds > 0 else 0.0,
        "avg_agari_points": (total_points / total_agari) if total_agari > 0 else 0.0,
        "avg_teyaku_rate": (total_teyaku / total_agari) if total_agari > 0 else 0.0,
        "split_counts": split_counts,
        "style_counts": style_counts,
        "target_total_games": target_total_games,
        "remaining_games": remaining,
        "sec_per_game_est": sec_per_game,
        "eta_hours_to_target": eta_hours,
        "eta_batches_5000": math.ceil(remaining / 5000) if remaining > 0 else 0,
        "run_hours": run_hours,
        "eta_runs": eta_runs,
    }


def format_validity_report(report: dict[str, Any]) -> str:
    """Render a compact, mobile-friendly Japanese validity report."""
    ref = PHOENIX_REFERENCE_STATS
    run_hours = report.get("run_hours")
    if run_hours is not None and run_hours > 0:
        eta_line = (
            f"推定所要時間: 約 {report['eta_hours_to_target']:.1f} 時間 "
            f"({report['sec_per_game_est']:.2f} 秒/半荘, 残り {report['remaining_games']} 半荘 / "
            f"{run_hours:g}時間稼働×残り約 {report['eta_runs']} 回)"
        )
    else:
        eta_line = (
            f"推定所要時間: 約 {report['eta_hours_to_target']:.1f} 時間 "
            f"({report['sec_per_game_est']:.2f} 秒/半荘, 残り {report['remaining_games']} 半荘 / "
            f"約 {report['eta_batches_5000']} バッチ)"
        )
    lines = [
        "=== 収集・集計 妥当性レポート ===",
        f"正常パース率: {report['parse_success_rate'] * 100:.1f}% ({report['valid_parses']}/{report['attempted_parses']})",
        f"累計収集半荘: {report['total_collected']} / {report['target_total_games']} (今回新規: {report['newly_collected']})",
        f"除外内訳: {report['rejected_counts'] or 'なし'}",
        f"ユニーク匿名ID数: {report['unique_players']} (スタイル分類対象: {report['styled_players']})",
        "--- 全体スタッツ（括弧内は鳳凰卓2023年参考値） ---",
        f"平均和了率: {report['avg_agari_rate'] * 100:.2f}% ({ref['agari_rate'] * 100:.1f}%)",
        f"平均放銃率: {report['avg_houjuu_rate'] * 100:.2f}% ({ref['houjuu_rate'] * 100:.1f}%)",
        f"平均副露率(暗槓除外): {report['avg_furo_rate'] * 100:.2f}% ({ref['furo_rate'] * 100:.1f}%)",
        f"平均リーチ率: {report['avg_riichi_rate'] * 100:.2f}% ({ref['riichi_rate'] * 100:.1f}%)",
        f"平均和了打点: {report['avg_agari_points']:.0f} ({ref['avg_agari_points']:.0f})",
        f"手役傾向率: {report['avg_teyaku_rate'] * 100:.2f}%",
        f"split分布: {report['split_counts'] or 'なし'}",
        f"スタイル分布: {report['style_counts'] or '該当なし'}",
        "--- 50,000半荘までの推定 ---",
        eta_line,
    ]
    return "\n".join(lines)
