"""Tests for SHA-256 anonymization, player stats accuracy, style classification, and 5D Z-scores."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import math
import tarfile
import urllib.parse
import zipfile
from pathlib import Path

from paifu_collector.collector import PaifuCollector
from paifu_collector.parser import parse_mjlog
from paifu_collector.stats import (
    PlayerStatsRow,
    aggregate_from_save_dir,
    aggregate_player_stats,
    anonymize_player_name,
    classify_player_styles,
    write_player_stats_csv,
    write_player_styles_csv,
)

from conftest import (
    MELD_ANKAN_1M,
    MELD_CHI,
    MELD_PON,
    gzip_bytes,
    make_mjlog_xml,
    make_round_xml,
)


def test_anonymize_player_name_url_decodes_before_sha256() -> None:
    raw = urllib.parse.quote("麻雀太郎★", safe="")
    expected = hashlib.sha256("麻雀太郎★".encode("utf-8")).hexdigest()
    assert anonymize_player_name(raw, already_decoded=False) == expected
    assert anonymize_player_name("麻雀太郎★", already_decoded=True) == expected


def test_aggregate_player_stats_exact_rates_and_no_name_leak(tmp_path: Path) -> None:
    names = ("Secret_A", "Secret_B", "Secret_C", "Secret_D")
    # 2 rounds:
    # R0: Seat0 ankan only (NOT furo!), Seat1 chi + riichi + agari (honitsu=34, 8000) from Seat2,
    #     Seat3 double-ron agari (tanyao=8, 2000) from Seat2 -> Seat2 has 1 houjuu round!
    # R1: Seat2 pon + agari (yakuman=47 kokushi, 32000) tsumo -> 0 houjuu, teyaku_hit=1!
    r0 = make_round_xml(
        0,
        events_xml=f'<N who="0" m="{MELD_ANKAN_1M}"/><N who="1" m="{MELD_CHI}"/><REACH who="1" step="1"/>',
        end_xml=(
            '<AGARI ba="0,0" who="1" fromWho="2" ten="40,8000,1" yaku="1,1,34,2" sc="250,0,330,80,150,-100,270,20"/>'
            '<AGARI ba="0,0" who="3" fromWho="2" ten="30,2000,0" yaku="8,1,54,1" sc="250,0,330,0,150,0,270,0"/>'
        ),
    )
    r1 = make_round_xml(
        1,
        events_xml=f'<N who="2" m="{MELD_PON}"/>',
        end_xml=(
            '<AGARI ba="0,0" who="2" fromWho="2" ten="0,32000,5" yakuman="47" sc="170,-80,250,-80,470,320,190,-80"/>'
        ),
    )
    xml = make_mjlog_xml(names=names, rounds_xml=[r0, r1])
    game = parse_mjlog(xml, log_id="2026122900gm-00a9-0000-11111111")

    stats = aggregate_player_stats([game])
    by_pid = {r.player_id: r for r in stats}

    p0 = by_pid[anonymize_player_name("Secret_A")]
    p1 = by_pid[anonymize_player_name("Secret_B")]
    p2 = by_pid[anonymize_player_name("Secret_C")]
    p3 = by_pid[anonymize_player_name("Secret_D")]

    assert (p0.total_rounds, p0.furo_rounds, p0.furo_rate) == (2, 0, 0.0)
    assert (p1.furo_rounds, p1.riichi_rounds, p1.agari_count, p1.teyaku_hits) == (1, 1, 1, 1)
    assert math.isclose(p1.avg_agari_points, 8000.0)
    assert math.isclose(p1.teyaku_rate, 1.0)
    assert (p2.furo_rounds, p2.houjuu_rounds, p2.houjuu_rate, p2.agari_count, p2.teyaku_hits) == (1, 1, 0.5, 1, 1)
    assert math.isclose(p2.avg_agari_points, 32000.0)
    assert (p3.agari_count, p3.teyaku_hits, p3.teyaku_rate) == (1, 0, 0.0)

    # Roundtrip via archive + CSV ensuring zero raw name leakage
    collector = PaifuCollector(tmp_path, archive_chunk_size=5)
    collector.ingest_local_mjlogs([("2026122900gm-00a9-0000-11111111", "2026-12-29T00:00:00", gzip_bytes(xml))])
    from_dir = aggregate_from_save_dir(tmp_path)
    stats_csv = tmp_path / "player_stats.csv"
    write_player_stats_csv(from_dir, stats_csv)
    text = stats_csv.read_text(encoding="utf-8")
    for raw_name in names:
        assert raw_name not in text


def _make_stat(
    pid: str,
    games: int,
    furo: float,
    riichi: float,
    agari: float,
    houjuu: float,
    points: float,
    teyaku: float,
    houou_games: int | None = None,
) -> PlayerStatsRow:
    return PlayerStatsRow(
        player_id=pid,
        games=games,
        houou_games=games if houou_games is None else houou_games,
        tokujou_games=0,
        max_dan=17,
        max_rate=2100.0,
        total_rounds=games * 10,
        furo_rounds=int(games * 10 * furo),
        riichi_rounds=int(games * 10 * riichi),
        agari_count=max(1, int(games * 10 * agari)),
        houjuu_rounds=int(games * 10 * houjuu),
        total_agari_points=int(max(1, int(games * 10 * agari)) * points),
        teyaku_hits=int(max(1, int(games * 10 * agari)) * teyaku),
        furo_rate=furo,
        riichi_rate=riichi,
        agari_rate=agari,
        houjuu_rate=houjuu,
        avg_agari_points=points,
        teyaku_rate=teyaku,
    )


def test_classify_player_styles_all_six_types_min_games_and_z_vectors(tmp_path: Path) -> None:
    rows = [
        # Baseline balanced fillers to anchor percentiles
        _make_stat("b1", 40, 0.30, 0.18, 0.21, 0.12, 5800, 0.12),
        _make_stat("b2", 40, 0.31, 0.19, 0.21, 0.125, 5900, 0.13),
        _make_stat("b3", 40, 0.32, 0.185, 0.215, 0.13, 5700, 0.125),
        _make_stat("b4", 40, 0.29, 0.175, 0.205, 0.115, 5850, 0.115),
        _make_stat("b5", 40, 0.33, 0.195, 0.22, 0.135, 5600, 0.135),
        _make_stat("b6", 40, 0.28, 0.17, 0.20, 0.11, 5950, 0.11),
        _make_stat("b7", 40, 0.305, 0.182, 0.212, 0.122, 5820, 0.122),
        _make_stat("b8", 40, 0.315, 0.188, 0.218, 0.128, 5750, 0.128),
        # Archetypes:
        _make_stat("hyper", 40, 0.45, 0.28, 0.26, 0.22, 6100, 0.10),   # high houjuu + high riichi/agari/furo
        _make_stat("teyaku", 40, 0.22, 0.14, 0.18, 0.10, 7200, 0.45),  # top teyaku
        _make_stat("speed", 40, 0.55, 0.12, 0.25, 0.12, 4200, 0.08),   # high furo + low avg points
        _make_stat("defense", 40, 0.25, 0.16, 0.19, 0.06, 5500, 0.10), # low houjuu
        _make_stat("attack", 40, 0.27, 0.30, 0.25, 0.125, 6800, 0.12), # high riichi/agari/points, median houjuu
        # Low-game player (excluded at min_games=30, included at min_games=2)
        _make_stat("short", 3, 0.31, 0.18, 0.21, 0.12, 5800, 0.12),
    ]

    # Production threshold min_games=30
    styled_prod = classify_player_styles(rows, min_games=30)
    by_id = {r.player_id: r for r in styled_prod}
    assert "short" not in by_id
    assert by_id["hyper"].style == "hyper_attack"
    assert by_id["teyaku"].style == "teyaku"
    assert by_id["speed"].style == "speed"
    assert by_id["defense"].style == "defense"
    assert by_id["attack"].style == "attack"
    assert by_id["b1"].style == "balance"

    # Check 5D Z-score vector invariants (mean ~= 0, std ~= 1)
    n = len(styled_prod)
    for dim in range(5):
        vals = [r.style_vector[dim] for r in styled_prod]
        mean = sum(vals) / n
        std = math.sqrt(sum((v - mean) ** 2 for v in vals) / n)
        assert abs(mean) < 1e-4
        assert abs(std - 1.0) < 1e-4

    # Test threshold min_games=2
    styled_test = classify_player_styles(rows, min_games=2)
    assert any(r.player_id == "short" for r in styled_test)

    out_csv = tmp_path / "player_styles.csv"
    write_player_styles_csv(styled_prod, out_csv)
    with out_csv.open("r", encoding="utf-8") as fh:
        csv_rows = list(csv.DictReader(fh))
    assert len(csv_rows) == len(styled_prod)
    parsed_vec = json.loads(csv_rows[0]["style_vector"])
    assert isinstance(parsed_vec, list) and len(parsed_vec) == 5


def test_iter_archived_games_skips_rejected_legacy_archive_entries(tmp_path: Path) -> None:
    valid_tar_xml = make_mjlog_xml(names=("TarA", "TarB", "TarC", "TarD"))
    valid_zip_xml = make_mjlog_xml(names=("ZipA", "ZipB", "ZipC", "ZipD"))
    rejected_afk_xml = make_mjlog_xml(
        names=("BadA", "BadB", "BadC", "BadD"),
        rounds_xml=[
            make_round_xml(
                0,
                events_xml='<BYE who="0"/>' + "".join(f"<D{i}/>" for i in range(40)) + '<UN n0="BadA"/>',
            )
        ],
    )
    corrupt_bytes = b"<mjloggm><BROKEN"

    archives_dir = tmp_path / "archives"
    archives_dir.mkdir(parents=True, exist_ok=True)

    tar_path = archives_dir / "batch_0001.tar.gz"
    with tarfile.open(tar_path, mode="w:gz") as tf:
        for name, data in (
            ("valid_tar.mjlog", gzip_bytes(valid_tar_xml)),
            ("legacy_afk.mjlog", gzip_bytes(rejected_afk_xml)),
        ):
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))

    zip_path = archives_dir / "batch_0002.zip"
    with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("valid_zip.mjlog", gzip_bytes(valid_zip_xml))
        zf.writestr("corrupt_zip.mjlog", corrupt_bytes)

    manifest_path = tmp_path / "manifest.csv"
    with manifest_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=["log_id", "match_time", "archive_file", "member_name"],
        )
        writer.writeheader()
        writer.writerow(
            {
                "log_id": "2026122900gm-00a9-0000-00000001",
                "match_time": "2026-12-29T00:00:00",
                "archive_file": "archives/batch_0001.tar.gz",
                "member_name": "valid_tar.mjlog",
            }
        )
        writer.writerow(
            {
                "log_id": "2026122900gm-00a9-0000-00000002",
                "match_time": "2026-12-29T00:01:00",
                "archive_file": "archives/batch_0001.tar.gz",
                "member_name": "legacy_afk.mjlog",
            }
        )
        writer.writerow(
            {
                "log_id": "2026122900gm-00a9-0000-00000003",
                "match_time": "2026-12-29T00:02:00",
                "archive_file": "archives/batch_0002.zip",
                "member_name": "valid_zip.mjlog",
            }
        )
        writer.writerow(
            {
                "log_id": "2026122900gm-00a9-0000-00000004",
                "match_time": "2026-12-29T00:03:00",
                "archive_file": "archives/batch_0002.zip",
                "member_name": "corrupt_zip.mjlog",
            }
        )

    rows = aggregate_from_save_dir(tmp_path)
    by_pid = {r.player_id: r for r in rows}
    expected_names = ("TarA", "TarB", "TarC", "TarD", "ZipA", "ZipB", "ZipC", "ZipD")
    assert set(by_pid.keys()) == {anonymize_player_name(name) for name in expected_names}
    assert all(r.games == 1 for r in rows)
