"""Tests for polite HTTP client, FileIndex cooldown, resume state, archives, and chronological splits."""

from __future__ import annotations

import csv
import gzip
import json
import tarfile
import urllib.error
import zipfile
from pathlib import Path

import pytest

from paifu_collector.collector import (
    CircuitBreakerError,
    FILE_INDEX_COOLDOWN_SEC,
    INDEX_URL_LATEST,
    INDEX_URL_OLD,
    LOG_BASE_URL,
    HttpResponse,
    PaifuCollector,
    PoliteHttpClient,
    assign_chronological_splits,
    extract_candidate_ids_from_scc,
    parse_file_index_js,
)

from conftest import gzip_bytes, make_mjlog_xml


def test_parse_file_index_js_filters_scc_only() -> None:
    js = """list([
    {file:'sca20261229.log.gz',size:12345},
    {file:'scb2026122900.log.gz',size:23456},
    {file:'scc20261229.html.gz',size:34567},
    {file:'2025/scc20251231.html.gz',size:45678},
    {file:'2025/scb20251231.log.gz',size:56789},
    ]);"""
    entries = parse_file_index_js(js)
    assert entries == {
        "scc20261229.html.gz": 34567,
        "2025/scc20251231.html.gz": 45678,
    }


def test_extract_candidate_ids_handles_html_escape_and_prefilters_rules() -> None:
    lines = [
        # Valid 4p hanchan aka houou (0x00a9 = 169)
        '01:15 | 25 | 四鳳南喰赤－ | &lt;a href=&quot;http://tenhou.net/0/?log=2026122901gm-00a9-0000-00000001&quot;&gt;牌譜&lt;/a&gt;',
        # East-only fast houou (0x00e1 = 225) -> excluded
        '01:20 | 12 | 四鳳東喰赤速 | <a href="http://tenhou.net/0/?log=2026122901gm-00e1-0000-00000002">牌譜</a>',
        # 3-player hanchan (0x00b9 = 185) -> excluded
        '01:25 | 18 | 三鳳南喰赤－ | <a href="http://tenhou.net/0/?log=2026122901gm-00b9-0000-00000003">牌譜</a>',
        # Tokujou 4p hanchan aka (0x0029 = 41) -> only included with allow_tokujou=True
        '01:30 | 22 | 四特南喰赤－ | <a href="http://tenhou.net/0/?log=2026122901gm-0029-0000-00000004">牌譜</a>',
        # Duplicate of valid ID -> deduplicated
        '01:15 | 25 | 四鳳南喰赤－ | <a href="http://tenhou.net/0/?log=2026122901gm-00a9-0000-00000001">牌譜</a>',
    ]
    gz = gzip.compress("\n".join(lines).encode("utf-8"), mtime=0)

    houou_only = extract_candidate_ids_from_scc(gz, is_gzip=True, allow_tokujou=False)
    assert houou_only == [("2026122901gm-00a9-0000-00000001", "2026-12-29T01:15:00")]

    with_tokujou = extract_candidate_ids_from_scc(gz, is_gzip=True, allow_tokujou=True)
    assert [x[0] for x in with_tokujou] == [
        "2026122901gm-00a9-0000-00000001",
        "2026122901gm-0029-0000-00000004",
    ]


def test_polite_http_client_enforces_interval_backoff_and_circuit_breaker() -> None:
    with pytest.raises(ValueError):
        PoliteHttpClient(min_interval_sec=1.0)

    sleeps: list[float] = []
    clock = [100.0]

    def fake_sleep(sec: float) -> None:
        sleeps.append(sec)
        clock[0] += sec

    def fake_mono() -> float:
        return clock[0]

    calls = {"n": 0}
    seen_ua: list[str] = []

    def transport(url: str, headers: dict[str, str], timeout: float) -> HttpResponse:
        seen_ua.append(headers["User-Agent"])
        calls["n"] += 1
        if calls["n"] == 1:
            return HttpResponse(429, b"too many", {"retry-after": "5"})
        if calls["n"] == 2:
            return HttpResponse(503, b"unavailable", {})
        return HttpResponse(200, b"ok", {})

    client = PoliteHttpClient(
        min_interval_sec=1.5,
        max_retries=3,
        base_backoff_sec=2.0,
        max_consecutive_errors=3,
        transport_fn=transport,
        sleep_fn=fake_sleep,
        monotonic_fn=fake_mono,
        now_fn=lambda: 1000.0,
    )
    resp = client.get("https://example.com/a")
    assert resp.status == 200
    assert calls["n"] == 3
    assert all(ua for ua in seen_ua)
    # 429 retry-after=5 (>= backoff 2.0), then 503 backoff=4.0, plus rate-limit pauses >= 1.5
    assert 5.0 in sleeps
    assert 4.0 in sleeps
    assert client.consecutive_errors == 0

    # Consecutive error circuit breaker stops automatically
    def always_500(url: str, headers: dict[str, str], timeout: float) -> HttpResponse:
        return HttpResponse(500, b"boom", {})

    cb_client = PoliteHttpClient(
        min_interval_sec=1.5,
        max_retries=0,
        max_consecutive_errors=2,
        transport_fn=always_500,
        sleep_fn=fake_sleep,
        monotonic_fn=fake_mono,
    )
    with pytest.raises(Exception):
        cb_client.get("https://example.com/1")
    with pytest.raises(CircuitBreakerError):
        cb_client.get("https://example.com/2")


def test_chronological_splits_have_no_leakage() -> None:
    rows = [
        {"log_id": f"202612{10 + (i % 10):02d}00gm-00a9-0000-{i:08x}", "match_time": f"2026-12-{10 + (i % 10):02d}T{i:02d}:00:00"}
        for i in range(10)
    ]
    out = assign_chronological_splits(rows, ratios=(0.8, 0.1, 0.1))
    train = [r["match_time"] for r in out if r["split"] == "train"]
    val = [r["match_time"] for r in out if r["split"] == "val"]
    test = [r["match_time"] for r in out if r["split"] == "test"]
    assert (len(train), len(val), len(test)) == (8, 1, 1)
    assert max(train) <= min(val) <= max(val) <= min(test)


def test_collector_resume_cooldown_size_check_and_archives(tmp_path: Path) -> None:
    ids = [f"2026122900gm-00a9-0000-{i:08x}" for i in range(1, 7)]
    scc_lines = [
        f"00:{10 + idx:02d} | 20 | 四鳳南喰赤－ | <a href=\"http://tenhou.net/0/?log={lid}\">牌譜</a>"
        for idx, lid in enumerate(ids)
    ]
    scc_gz = gzip.compress("\n".join(scc_lines).encode("utf-8"), mtime=0)
    index_js = f"list([{{file:'scc20261229.html.gz',size:{len(scc_gz)}}}]);"
    log_payloads = {
        lid: gzip_bytes(make_mjlog_xml(names=(f"P{i}A", f"P{i}B", f"P{i}C", f"P{i}D")))
        for i, lid in enumerate(ids, start=1)
    }

    now_val = [10_000.0]
    requested_urls: list[str] = []

    def transport(url: str, headers: dict[str, str], timeout: float) -> HttpResponse:
        requested_urls.append(url)
        if url == INDEX_URL_LATEST:
            return HttpResponse(200, index_js.encode("utf-8"))
        if url == INDEX_URL_OLD:
            return HttpResponse(200, b"list([]);")
        if url.endswith("scc20261229.html.gz"):
            return HttpResponse(200, scc_gz)
        if url.startswith(LOG_BASE_URL):
            lid = url[len(LOG_BASE_URL):]
            if lid in log_payloads:
                return HttpResponse(200, log_payloads[lid])
        return HttpResponse(404, b"not found")

    client1 = PoliteHttpClient(
        min_interval_sec=1.5,
        transport_fn=transport,
        sleep_fn=lambda _: None,
        monotonic_fn=lambda: now_val[0],
        now_fn=lambda: now_val[0],
    )
    collector1 = PaifuCollector(
        tmp_path,
        http_client=client1,
        archive_chunk_size=2,
        archive_format="tar.gz",
        now_fn=lambda: now_val[0],
        monotonic_fn=lambda: now_val[0],
    )
    # Run 1: fetch first 3 games -> creates batch 1 (2 games) and batch 2 (1 game flush)
    s1 = collector1.collect(target_new_games=3, include_old_index=True)
    assert s1.newly_collected == 3
    assert s1.total_collected == 3
    assert len(s1.archives_created) == 2

    # Run 2 within 20 min cooldown -> MUST reuse cached index, skip first 3 IDs, collect remaining 3
    requested_urls.clear()
    now_val[0] += 60.0
    client2 = PoliteHttpClient(
        min_interval_sec=1.5,
        transport_fn=transport,
        sleep_fn=lambda _: None,
        monotonic_fn=lambda: now_val[0],
        now_fn=lambda: now_val[0],
    )
    collector2 = PaifuCollector(
        tmp_path,
        http_client=client2,
        archive_chunk_size=2,
        archive_format="tar.gz",
        now_fn=lambda: now_val[0],
        monotonic_fn=lambda: now_val[0],
    )
    s2 = collector2.collect(target_new_games=10, include_old_index=True)
    assert s2.used_cached_index is True
    assert INDEX_URL_LATEST not in requested_urls
    assert s2.skipped_known == 3
    assert s2.newly_collected == 3
    assert s2.total_collected == 6
    for lid in ids[:3]:
        assert f"{LOG_BASE_URL}{lid}" not in requested_urls

    # Run 3 after 20 min cooldown with unchanged FileIndex size -> skips scc download completely
    requested_urls.clear()
    now_val[0] += FILE_INDEX_COOLDOWN_SEC + 10.0
    client3 = PoliteHttpClient(
        min_interval_sec=1.5,
        transport_fn=transport,
        sleep_fn=lambda _: None,
        monotonic_fn=lambda: now_val[0],
        now_fn=lambda: now_val[0],
    )
    collector3 = PaifuCollector(
        tmp_path,
        http_client=client3,
        archive_chunk_size=2,
        archive_format="tar.gz",
        now_fn=lambda: now_val[0],
        monotonic_fn=lambda: now_val[0],
    )
    s3 = collector3.collect(target_new_games=10, include_old_index=True)
    assert s3.used_cached_index is False
    assert s3.skipped_unchanged_scc == 1
    assert s3.newly_collected == 0
    assert not any(u.endswith("scc20261229.html.gz") for u in requested_urls)

    # Validate manifest.csv and tar.gz contents
    with (tmp_path / "manifest.csv").open("r", encoding="utf-8") as fh:
        manifest_rows = list(csv.DictReader(fh))
    assert len(manifest_rows) == 6
    assert {r["split"] for r in manifest_rows} == {"train", "val", "test"}

    archived_members = set()
    for arc in (tmp_path / "archives").glob("*.tar.gz"):
        with tarfile.open(arc, "r:gz") as tf:
            archived_members.update(tf.getnames())
    assert archived_members == {f"{lid}.mjlog" for lid in ids}
    assert json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))["next_archive_index"] == 5


def test_collector_zip_format_and_tokujou_flag(tmp_path: Path) -> None:
    lid = "2026122902gm-0029-0000-deadbeef"
    raw_tokujou = gzip_bytes(make_mjlog_xml(go_type=41, names=("T1", "T2", "T3", "T4")))
    collector = PaifuCollector(tmp_path, allow_tokujou=True, archive_chunk_size=10, archive_format="zip")
    summary = collector.ingest_local_mjlogs([(lid, "2026-12-29T02:00:00", raw_tokujou)])
    assert summary.newly_collected == 1
    assert summary.archives_created == ["archives/paifu_batch_0001.zip"]

    with zipfile.ZipFile(tmp_path / "archives" / "paifu_batch_0001.zip", "r") as zf:
        assert zf.namelist() == [f"{lid}.mjlog"]

    with (tmp_path / "manifest.csv").open("r", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows[0]["table_tier"] == "tokujou"
    assert rows[0]["is_tokujou"] == "1"
