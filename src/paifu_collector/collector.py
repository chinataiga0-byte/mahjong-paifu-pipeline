"""Polite single-session Tenhou archive collector with resume, batching, and chronological splits."""

from __future__ import annotations

import csv
import email.utils
import gzip
import html
import io
import json
import os
import re
import tarfile
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import urllib3  # type: ignore[import-untyped]
except ImportError:
    urllib3 = None  # type: ignore[assignment]

from .parser import MjlogRejectError, parse_go_type, parse_mjlog

INDEX_URL_LATEST = "https://tenhou.net/sc/raw/list.cgi"
INDEX_URL_OLD = "https://tenhou.net/sc/raw/list.cgi?old"
DAT_BASE_URL = "https://tenhou.net/sc/raw/dat/"
LOG_BASE_URL = "https://tenhou.net/0/log/?"

FILE_INDEX_COOLDOWN_SEC = 20 * 60
DEFAULT_MIN_INTERVAL_SEC = 1.6
DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; MahjongPaifuCollector/1.0; +single-session-polite)"
TEMPORARY_HTTP_STATUSES = frozenset({408, 429, *range(500, 600)})

MANIFEST_FIELDNAMES = (
    "log_id",
    "match_time",
    "table_tier",
    "go_type",
    "lobby",
    "num_rounds",
    "archive_file",
    "member_name",
    "split",
    "is_tokujou",
)

_GZIP_MAGIC = b"\x1f\x8b"
_FILE_INDEX_ENTRY_RE = re.compile(r"\{\s*file\s*:\s*'([^']+)'\s*,\s*size\s*:\s*([0-9]+)\s*\}")
_FILE_INDEX_ARRAY_RE = re.compile(r"\s*list\s*\(\s*\[(.*?)\]\s*\)\s*;\s*", re.DOTALL)
_SCC_LOG_RE = re.compile(
    r"^\s*(?:(\d{2}:\d{2}).*?)?log=(\d{10}gm-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{8})",
    re.IGNORECASE,
)
_SCC_DIGITS_RE = re.compile(r"scc(\d+)")
_KEEPALIVE_POOL: Any = None


def _scc_sort_key(rel_file: str) -> tuple[int, str]:
    """Sort daily sccYYYYMMDD.html.gz (~400 games/file) ahead of hourly sccYYYYMMDDHH.html.gz files."""
    name = Path(rel_file).name
    match = _SCC_DIGITS_RE.search(name)
    if match:
        digits = match.group(1)
        return (1 if len(digits) == 8 else 0, digits)
    return (0, name)


class HttpFetchError(RuntimeError):
    """Raised when an HTTP request fails permanently or exhausts retries."""

    def __init__(self, message: str, status_code: int | None = None, permanent: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.permanent = permanent


class CircuitBreakerError(RuntimeError):
    """Raised automatically when consecutive HTTP/network errors reach the configured threshold."""


@dataclass(frozen=True)
class HttpResponse:
    """Minimal HTTP response abstraction used for real and mocked transports."""

    status: int
    body: bytes
    headers: dict[str, str] = field(default_factory=dict)


@dataclass
class CollectionSummary:
    """Summary returned by PaifuCollector runs for logging and smoke-test reporting."""

    newly_collected: int = 0
    total_collected: int = 0
    attempted_parses: int = 0
    valid_parses: int = 0
    skipped_known: int = 0
    skipped_unchanged_scc: int = 0
    permanent_http_failures: int = 0
    rejected_counts: dict[str, int] = field(default_factory=dict)
    archives_created: list[str] = field(default_factory=list)
    elapsed_sec: float = 0.0
    stopped_due_to_errors: bool = False
    stopped_by_user: bool = False
    stopped_by_time_limit: bool = False
    stop_reason: str = ""
    used_cached_index: bool = False

    @property
    def parse_success_rate(self) -> float:
        if self.attempted_parses == 0:
            return 0.0
        return self.valid_parses / self.attempted_parses


def _default_transport(url: str, headers: dict[str, str], timeout_sec: float) -> HttpResponse:
    global _KEEPALIVE_POOL
    urlopen_is_stdlib = getattr(urllib.request.urlopen, "__module__", "") == "urllib.request"
    if urlopen_is_stdlib and urllib3 is not None:
        if _KEEPALIVE_POOL is None:
            _KEEPALIVE_POOL = urllib3.PoolManager(num_pools=2, maxsize=1, retries=False)
        try:
            resp = _KEEPALIVE_POOL.request(
                "GET",
                url,
                headers=headers,
                timeout=timeout_sec,
                redirect=True,
            )
            resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
            return HttpResponse(status=int(resp.status), body=bytes(resp.data), headers=resp_headers)
        except urllib3.exceptions.HTTPError as exc:
            raise urllib.error.URLError(str(exc)) from exc

    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            status = int(getattr(resp, "status", 200))
            body = resp.read()
            resp_headers = {str(k).lower(): str(v) for k, v in resp.headers.items()}
            return HttpResponse(status=status, body=body, headers=resp_headers)
    except urllib.error.HTTPError as exc:
        body = exc.read() if exc.fp is not None else b""
        resp_headers = {str(k).lower(): str(v) for k, v in exc.headers.items()} if exc.headers else {}
        return HttpResponse(status=int(exc.code), body=body, headers=resp_headers)


def _parse_retry_after_seconds(value: str | None, now_epoch: float) -> float:
    if not value:
        return 0.0
    text = value.strip()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return 0.0
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0.0, dt.timestamp() - now_epoch)


class PoliteHttpClient:
    """Strictly sequential HTTP client complying with Tenhou rate-limit and backoff policies."""

    def __init__(
        self,
        *,
        min_interval_sec: float = DEFAULT_MIN_INTERVAL_SEC,
        user_agent: str = DEFAULT_USER_AGENT,
        timeout_sec: float = 15.0,
        max_retries: int = 3,
        base_backoff_sec: float = 2.0,
        max_consecutive_errors: int = 5,
        transport_fn: Callable[[str, dict[str, str], float], HttpResponse] | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
        now_fn: Callable[[], float] = time.time,
    ) -> None:
        if min_interval_sec < 1.5:
            raise ValueError(f"min_interval_sec must be >= 1.5 seconds (got {min_interval_sec})")
        self.min_interval_sec = float(min_interval_sec)
        self.user_agent = user_agent
        self.timeout_sec = float(timeout_sec)
        self.max_retries = max(0, int(max_retries))
        self.base_backoff_sec = float(base_backoff_sec)
        self.max_consecutive_errors = max(1, int(max_consecutive_errors))
        self._transport = transport_fn or _default_transport
        self._sleep = sleep_fn
        self._monotonic = monotonic_fn
        self._now = now_fn
        self._last_request_at: float | None = None
        self.consecutive_errors = 0

    def _wait_rate_limit(self) -> None:
        if self._last_request_at is not None:
            elapsed = self._monotonic() - self._last_request_at
            remaining = self.min_interval_sec - elapsed
            if remaining > 0:
                self._sleep(remaining)
        self._last_request_at = self._monotonic()

    def _record_failure(self, message: str, status_code: int | None = None, permanent: bool = False) -> None:
        self.consecutive_errors += 1
        if self.consecutive_errors >= self.max_consecutive_errors:
            raise CircuitBreakerError(
                f"stopped after {self.consecutive_errors} consecutive errors (last: {message})"
            )
        raise HttpFetchError(message, status_code=status_code, permanent=permanent)

    def get(self, url: str) -> HttpResponse:
        headers = {
            "User-Agent": self.user_agent,
            "Accept": "*/*",
        }
        last_error = ""
        last_status: int | None = None

        for attempt in range(self.max_retries + 1):
            self._wait_rate_limit()
            try:
                resp = self._transport(url, headers, self.timeout_sec)
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = f"network error for {url}: {exc}"
                last_status = None
                if attempt < self.max_retries:
                    delay = self.base_backoff_sec * (2**attempt)
                    self._sleep(delay)
                    continue
                self._record_failure(last_error, status_code=None, permanent=False)

            last_status = resp.status
            if 200 <= resp.status < 300:
                self.consecutive_errors = 0
                return resp

            if resp.status in TEMPORARY_HTTP_STATUSES:
                retry_after = _parse_retry_after_seconds(resp.headers.get("retry-after"), self._now())
                last_error = f"HTTP {resp.status} for {url}"
                if attempt < self.max_retries:
                    backoff = self.base_backoff_sec * (2**attempt)
                    self._sleep(max(backoff, retry_after))
                    continue
                self._record_failure(last_error, status_code=resp.status, permanent=False)

            last_error = f"HTTP {resp.status} for {url}"
            self._record_failure(last_error, status_code=resp.status, permanent=True)

        raise HttpFetchError(last_error, status_code=last_status, permanent=False)


def parse_file_index_js(text: str) -> dict[str, int]:
    """Parse Tenhou list.cgi JS response and return only scc* (Phoenix Room) entries."""
    stripped = text.strip()
    if not stripped or re.fullmatch(r"list\s*\(\s*(?:\[\s*\])?\s*\)\s*;?", stripped):
        return {}
    match = _FILE_INDEX_ARRAY_RE.fullmatch(text)
    if match is None:
        raise ValueError("failed to parse Tenhou FileIndex list(...) response")

    entries: dict[str, int] = {}
    for file_path, size_str in _FILE_INDEX_ENTRY_RE.findall(match.group(1)):
        size = int(size_str)
        if size <= 0:
            continue
        if Path(file_path).name.startswith("scc"):
            entries[file_path] = size
    return entries


def _build_match_time(log_id: str, hhmm: str | None) -> str:
    date_part = log_id[:8]
    hour_fallback = log_id[8:10]
    time_part = f"{hhmm}:00" if hhmm else f"{hour_fallback}:00:00"
    return f"{date_part[:4]}-{date_part[4:6]}-{date_part[6:8]}T{time_part}"


def extract_candidate_ids_from_scc(
    raw_bytes: bytes,
    *,
    is_gzip: bool | None = None,
    allow_tokujou: bool = False,
) -> list[tuple[str, str]]:
    """Extract target (log_id, match_time) tuples from an scc*.gz / plain HTML file."""
    should_decompress = is_gzip if is_gzip is not None else raw_bytes[:2] == _GZIP_MAGIC
    if should_decompress:
        try:
            data = gzip.decompress(raw_bytes)
        except (OSError, EOFError, zlib.error) as exc:
            raise ValueError(f"failed to decompress scc file: {exc}") from exc
    else:
        data = raw_bytes

    text = data.decode("utf-8", errors="replace")
    candidates: list[tuple[str, str]] = []
    seen: set[str] = set()

    for raw_line in text.splitlines():
        line = html.unescape(raw_line)
        match = _SCC_LOG_RE.search(line)
        if not match:
            continue
        hhmm, log_id = match.groups()
        log_id = log_id.lower()
        if log_id in seen:
            continue
        try:
            go_type = int(log_id[13:17], 16)
            lobby = int(log_id[18:22], 16)
        except ValueError:
            continue
        rule = parse_go_type(go_type, lobby=lobby)
        ok, _ = rule.matches_target(allow_tokujou=allow_tokujou)
        if not ok:
            continue
        seen.add(log_id)
        candidates.append((log_id, _build_match_time(log_id, hhmm)))

    return candidates


def assign_chronological_splits(
    rows: list[dict[str, Any]],
    ratios: tuple[float, float, float] = (0.8, 0.1, 0.1),
) -> list[dict[str, Any]]:
    """Sort rows chronologically and assign leak-free train/val/test splits."""
    if not rows:
        return []
    total_ratio = sum(ratios)
    if total_ratio <= 0 or any(r < 0 for r in ratios):
        raise ValueError(f"invalid split ratios: {ratios}")
    r_train, r_val, _r_test = (r / total_ratio for r in ratios)

    ordered = [dict(row) for row in sorted(rows, key=lambda r: (str(r.get("match_time", "")), str(r.get("log_id", ""))))]
    n = len(ordered)
    if n >= 3:
        train_end = max(1, int(n * r_train))
        val_end = max(train_end + 1, int(n * (r_train + r_val)))
        if val_end >= n:
            val_end = n - 1
            train_end = min(train_end, val_end - 1)
    elif n == 2:
        train_end, val_end = 1, 2
    else:
        train_end, val_end = 1, 1

    for idx, row in enumerate(ordered):
        if idx < train_end:
            row["split"] = "train"
        elif idx < val_end:
            row["split"] = "val"
        else:
            row["split"] = "test"
    return ordered


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))


def _atomic_write_manifest(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    with tmp_path.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=MANIFEST_FIELDNAMES)
        writer.writeheader()
        for row in rows:
            writer.writerow({k: row.get(k, "") for k in MANIFEST_FIELDNAMES})
    os.replace(tmp_path, path)


def _ensure_gzip_bytes(raw: bytes) -> bytes:
    if raw[:2] == _GZIP_MAGIC:
        return raw
    return gzip.compress(raw, mtime=0)


class PaifuCollector:
    """Resumable collector managing manifest.csv, state.json, staging, and batch archives."""

    def __init__(
        self,
        save_dir: str | Path,
        *,
        http_client: PoliteHttpClient | None = None,
        allow_tokujou: bool = False,
        archive_chunk_size: int = 1000,
        archive_format: str = "tar.gz",
        split_ratios: tuple[float, float, float] = (0.8, 0.1, 0.1),
        now_fn: Callable[[], float] = time.time,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        if archive_format not in ("tar.gz", "zip"):
            raise ValueError(f"archive_format must be 'tar.gz' or 'zip', got {archive_format!r}")
        if archive_chunk_size < 1:
            raise ValueError("archive_chunk_size must be >= 1")

        self.save_dir = Path(save_dir)
        self.archives_dir = self.save_dir / "archives"
        self.staging_dir = self.save_dir / "staging"
        self.manifest_path = self.save_dir / "manifest.csv"
        self.state_path = self.save_dir / "state.json"
        self.allow_tokujou = allow_tokujou
        self.archive_chunk_size = int(archive_chunk_size)
        self.archive_format = archive_format
        self.split_ratios = split_ratios
        self._now = now_fn
        self._monotonic = monotonic_fn
        self.http_client = http_client or PoliteHttpClient(now_fn=now_fn, monotonic_fn=monotonic_fn)

        self.save_dir.mkdir(parents=True, exist_ok=True)
        self.archives_dir.mkdir(parents=True, exist_ok=True)
        self.staging_dir.mkdir(parents=True, exist_ok=True)

        self.manifest_rows: list[dict[str, Any]] = self._load_manifest()
        self.state: dict[str, Any] = self._load_state()
        self._manifest_by_id: dict[str, dict[str, Any]] = {
            str(r["log_id"]): r for r in self.manifest_rows if r.get("log_id")
        }
        self._staged_blobs: list[tuple[dict[str, Any], bytes]] = []
        self._legacy_staging_paths: list[Path] = []
        self._recover_staging()

    def _default_state(self) -> dict[str, Any]:
        return {
            "version": 1,
            "last_file_index_fetch_at": None,
            "cached_file_index": {},
            "fetched_scc_files": {},
            "rejected_ids": {},
            "permanent_failed_ids": {},
            "rejected_counts": {},
            "next_archive_index": 1,
            "staged_meta": {},
        }

    def _load_manifest(self) -> list[dict[str, Any]]:
        if not self.manifest_path.is_file():
            return []
        with self.manifest_path.open("r", encoding="utf-8", newline="") as fh:
            reader = csv.DictReader(fh)
            return [dict(row) for row in reader if row.get("log_id")]

    def _load_state(self) -> dict[str, Any]:
        default = self._default_state()
        if not self.state_path.is_file():
            return default
        loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
        for key, val in default.items():
            loaded.setdefault(key, val)
        return loaded

    def _recover_staging(self) -> None:
        """Recover any leftover disk-staged .mjlog files from an older interrupted run."""
        staged_meta: dict[str, dict[str, Any]] = dict(self.state.get("staged_meta", {}))
        existing_paths = sorted(self.staging_dir.glob("*.mjlog"))
        recovered_blobs: list[tuple[dict[str, Any], bytes]] = []
        legacy_paths: list[Path] = []
        for path in existing_paths:
            log_id = path.stem
            if log_id in self._manifest_by_id:
                path.unlink(missing_ok=True)
                staged_meta.pop(log_id, None)
                continue
            try:
                raw = path.read_bytes()
            except OSError:
                continue
            meta = staged_meta.get(log_id)
            if meta is None:
                try:
                    game = parse_mjlog(raw, log_id=log_id, allow_tokujou=self.allow_tokujou)
                except MjlogRejectError:
                    path.unlink(missing_ok=True)
                    continue
                meta = {
                    "log_id": log_id,
                    "match_time": _build_match_time(log_id, None) if len(log_id) >= 10 else "",
                    "table_tier": game.rule.table_tier,
                    "go_type": str(game.rule.raw_type),
                    "lobby": str(game.rule.lobby),
                    "num_rounds": str(len(game.rounds)),
                    "is_tokujou": "1" if game.rule.table_tier == "tokujou" else "0",
                }
                staged_meta[log_id] = meta
            recovered_blobs.append((meta, _ensure_gzip_bytes(raw)))
            legacy_paths.append(path)
        self._staged_blobs = recovered_blobs
        self._legacy_staging_paths = legacy_paths
        self.state["staged_meta"] = staged_meta

    def _known_ids(self) -> set[str]:
        staged_ids = {str(meta["log_id"]) for meta, _ in self._staged_blobs}
        return (
            set(self._manifest_by_id.keys())
            | staged_ids
            | set(self.state.get("rejected_ids", {}).keys())
            | set(self.state.get("permanent_failed_ids", {}).keys())
        )

    def _persist(self) -> None:
        self.manifest_rows = assign_chronological_splits(self.manifest_rows, ratios=self.split_ratios)
        self._manifest_by_id = {str(r["log_id"]): r for r in self.manifest_rows}
        _atomic_write_manifest(self.manifest_path, self.manifest_rows)
        _atomic_write_json(self.state_path, self.state)

    def flush_archive(self) -> str | None:
        """Pack currently staged .mjlog blobs directly into a batch tar.gz or zip archive and persist state."""
        if not self._staged_blobs:
            self._persist()
            return None

        archive_idx = int(self.state.get("next_archive_index", 1))
        ext = "tar.gz" if self.archive_format == "tar.gz" else "zip"
        archive_name = f"paifu_batch_{archive_idx:04d}.{ext}"
        archive_path = self.archives_dir / archive_name
        tmp_archive = self.archives_dir / f"{archive_name}.tmp"

        if self.archive_format == "tar.gz":
            with tarfile.open(tmp_archive, mode="w:gz") as tf:
                for meta, gz_bytes in self._staged_blobs:
                    member_name = f"{meta['log_id']}.mjlog"
                    info = tarfile.TarInfo(name=member_name)
                    info.size = len(gz_bytes)
                    tf.addfile(info, io.BytesIO(gz_bytes))
        else:
            with zipfile.ZipFile(tmp_archive, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
                for meta, gz_bytes in self._staged_blobs:
                    zf.writestr(f"{meta['log_id']}.mjlog", gz_bytes)

        os.replace(tmp_archive, archive_path)

        for legacy_path in self._legacy_staging_paths:
            legacy_path.unlink(missing_ok=True)
        self._legacy_staging_paths.clear()

        for meta, _ in self._staged_blobs:
            member_name = f"{meta['log_id']}.mjlog"
            row = {
                "log_id": meta["log_id"],
                "match_time": meta["match_time"],
                "table_tier": meta["table_tier"],
                "go_type": meta["go_type"],
                "lobby": meta["lobby"],
                "num_rounds": meta["num_rounds"],
                "archive_file": f"archives/{archive_name}",
                "member_name": member_name,
                "split": "",
                "is_tokujou": meta["is_tokujou"],
            }
            self.manifest_rows.append(row)
            self._manifest_by_id[row["log_id"]] = row

        self._staged_blobs.clear()
        self.state["staged_meta"] = {}
        self.state["next_archive_index"] = archive_idx + 1
        self._persist()
        return f"archives/{archive_name}"

    def _fetch_file_index(self, include_old: bool) -> tuple[dict[str, int], bool]:
        now_ts = self._now()
        last_ts = self.state.get("last_file_index_fetch_at")
        cached = self.state.get("cached_file_index", {})

        if last_ts is not None and (now_ts - float(last_ts)) < FILE_INDEX_COOLDOWN_SEC and cached:
            return dict(cached), True

        combined: dict[str, int] = {}
        urls = [INDEX_URL_LATEST]
        if include_old:
            urls.append(INDEX_URL_OLD)

        for url in urls:
            resp = self.http_client.get(url)
            text = resp.body.decode("utf-8", errors="replace")
            combined.update(parse_file_index_js(text))

        self.state["last_file_index_fetch_at"] = now_ts
        self.state["cached_file_index"] = combined
        _atomic_write_json(self.state_path, self.state)
        return combined, False

    def _record_reject(self, log_id: str, reason: str, summary: CollectionSummary) -> None:
        self.state["rejected_ids"][log_id] = reason
        counts = self.state.setdefault("rejected_counts", {})
        counts[reason] = int(counts.get(reason, 0)) + 1
        summary.rejected_counts[reason] = summary.rejected_counts.get(reason, 0) + 1

    def _stage_valid_game(
        self,
        log_id: str,
        match_time: str,
        raw_bytes: bytes,
        summary: CollectionSummary,
        *,
        progress_fn: Callable[[str], None] | None = None,
    ) -> bool:
        summary.attempted_parses += 1
        try:
            game = parse_mjlog(
                raw_bytes,
                log_id=log_id,
                match_time=match_time,
                allow_tokujou=self.allow_tokujou,
            )
        except MjlogRejectError as exc:
            self._record_reject(log_id, exc.reason, summary)
            return False

        summary.valid_parses += 1
        gz_bytes = _ensure_gzip_bytes(raw_bytes)
        meta = {
            "log_id": log_id,
            "match_time": match_time,
            "table_tier": game.rule.table_tier,
            "go_type": str(game.rule.raw_type),
            "lobby": str(game.rule.lobby),
            "num_rounds": str(len(game.rounds)),
            "is_tokujou": "1" if game.rule.table_tier == "tokujou" else "0",
        }
        self._staged_blobs.append((meta, gz_bytes))
        summary.newly_collected += 1

        if len(self._staged_blobs) >= self.archive_chunk_size:
            created = self.flush_archive()
            if created:
                summary.archives_created.append(created)
                if progress_fn is not None:
                    progress_fn(f"[アーカイブ保存] {created}")
        return True

    def collect(
        self,
        *,
        target_new_games: int = 100,
        max_total_games: int = 50000,
        include_old_index: bool = True,
        progress_every: int = 10,
        progress_fn: Callable[[str], None] | None = None,
        catch_interrupt: bool = False,
        max_runtime_sec: float | None = None,
    ) -> CollectionSummary:
        """Collect up to target_new_games from Tenhou official scc* archives with resume."""
        if max_runtime_sec is not None and max_runtime_sec <= 0:
            raise ValueError("max_runtime_sec must be > 0 or None")

        start_mono = self._monotonic()
        summary = CollectionSummary()

        def _time_limit_reached() -> bool:
            return max_runtime_sec is not None and (self._monotonic() - start_mono) >= max_runtime_sec

        already_total = len(self._manifest_by_id) + len(self._staged_blobs)
        remaining_quota = max(0, min(target_new_games, max_total_games - already_total))
        if progress_fn is not None:
            time_note = (
                f" / 稼働時間上限: {max_runtime_sec / 3600.0:.2f}時間"
                if max_runtime_sec is not None
                else ""
            )
            progress_fn(
                f"[開始] 既存収集済み: {already_total}半荘 / 今回追加上限: {remaining_quota}半荘{time_note}"
            )

        if remaining_quota == 0:
            if self._staged_blobs:
                created = self.flush_archive()
                if created:
                    summary.archives_created.append(created)
                    if progress_fn is not None:
                        progress_fn(f"[アーカイブ保存] {created}")
            summary.total_collected = len(self._manifest_by_id)
            summary.elapsed_sec = max(0.0, self._monotonic() - start_mono)
            return summary

        known = self._known_ids()
        fetched_scc = self.state.setdefault("fetched_scc_files", {})
        last_reported = 0

        try:
            file_index, used_cache = self._fetch_file_index(include_old=include_old_index)
            summary.used_cached_index = used_cache
            if progress_fn is not None:
                progress_fn(f"[インデックス] sccファイル {len(file_index)}件 (20分キャッシュ利用: {used_cache})")

            # Process daily sccYYYYMMDD files (~400 games/file) ahead of tiny hourly files.
            ordered_files = sorted(file_index.items(), key=lambda kv: _scc_sort_key(kv[0]), reverse=True)
            for rel_file, remote_size in ordered_files:
                if summary.newly_collected >= remaining_quota:
                    break
                if _time_limit_reached():
                    summary.stopped_by_time_limit = True
                    summary.stop_reason = f"max_runtime_sec ({max_runtime_sec:.1f}s) reached"
                    break

                prev_info = fetched_scc.get(rel_file)
                if prev_info and int(prev_info.get("size", 0)) >= remote_size:
                    summary.skipped_unchanged_scc += 1
                    continue

                scc_url = f"{DAT_BASE_URL}{rel_file.lstrip('/')}"
                try:
                    scc_resp = self.http_client.get(scc_url)
                except HttpFetchError:
                    continue

                try:
                    candidates = extract_candidate_ids_from_scc(
                        scc_resp.body,
                        is_gzip=rel_file.endswith(".gz"),
                        allow_tokujou=self.allow_tokujou,
                    )
                except ValueError:
                    continue

                if progress_fn is not None:
                    progress_fn(f"[一覧取得] {rel_file} → 対象候補 {len(candidates)}半荘")

                all_candidates_processed = True
                for log_id, match_time in candidates:
                    if summary.newly_collected >= remaining_quota:
                        all_candidates_processed = False
                        break
                    if _time_limit_reached():
                        all_candidates_processed = False
                        summary.stopped_by_time_limit = True
                        summary.stop_reason = f"max_runtime_sec ({max_runtime_sec:.1f}s) reached"
                        break
                    if log_id in known:
                        summary.skipped_known += 1
                        continue

                    log_url = f"{LOG_BASE_URL}{log_id}"
                    try:
                        log_resp = self.http_client.get(log_url)
                    except HttpFetchError as exc:
                        if exc.permanent:
                            self.state["permanent_failed_ids"][log_id] = str(exc)
                            known.add(log_id)
                            summary.permanent_http_failures += 1
                        continue

                    self._stage_valid_game(
                        log_id,
                        match_time,
                        log_resp.body,
                        summary,
                        progress_fn=progress_fn,
                    )
                    known.add(log_id)

                    if progress_fn is not None and progress_every > 0:
                        should_report = (
                            summary.newly_collected > last_reported
                            and (
                                summary.newly_collected % progress_every == 0
                                or summary.newly_collected >= remaining_quota
                            )
                        )
                        if should_report:
                            elapsed = max(0.001, self._monotonic() - start_mono)
                            rate = summary.newly_collected / elapsed
                            rem_games = max(0, remaining_quota - summary.newly_collected)
                            rem_min_games = (rem_games / rate) / 60.0 if rate > 0 else 0.0
                            if max_runtime_sec is not None:
                                rem_min_time = max(0.0, max_runtime_sec - elapsed) / 60.0
                                rem_min = min(rem_min_games, rem_min_time) if rate > 0 else rem_min_time
                            else:
                                rem_min = rem_min_games
                            progress_fn(
                                f"[進捗] 新規 {summary.newly_collected}/{remaining_quota} 半荘 "
                                f"(累計 {already_total + summary.newly_collected}半荘 | "
                                f"パース成功 {summary.valid_parses}/{summary.attempted_parses} | "
                                f"経過 {elapsed:.0f}秒 | 残り約 {rem_min:.1f}分)"
                            )
                            last_reported = summary.newly_collected

                if all_candidates_processed:
                    fetched_scc[rel_file] = {
                        "size": remote_size,
                        "fetched_at": self._now(),
                    }
                if summary.stopped_by_time_limit:
                    break

        except CircuitBreakerError as exc:
            summary.stopped_due_to_errors = True
            summary.stop_reason = str(exc)
        except KeyboardInterrupt:
            if not catch_interrupt:
                raise
            summary.stopped_by_user = True
            summary.stop_reason = "KeyboardInterrupt"
        finally:
            if self._staged_blobs:
                created = self.flush_archive()
                if created:
                    summary.archives_created.append(created)
                    if progress_fn is not None:
                        progress_fn(f"[アーカイブ保存] {created}")
            else:
                self._persist()

        summary.total_collected = len(self._manifest_by_id)
        summary.elapsed_sec = max(0.0, self._monotonic() - start_mono)
        return summary

    def ingest_local_mjlogs(
        self,
        entries: list[tuple[str, str, bytes]],
    ) -> CollectionSummary:
        """Ingest legitimately held local (log_id, match_time, raw_bytes) records (e.g. Tokujou supplement)."""
        start_mono = self._monotonic()
        summary = CollectionSummary()
        known = self._known_ids()
        try:
            for log_id, match_time, raw_bytes in entries:
                if log_id in known:
                    summary.skipped_known += 1
                    continue
                self._stage_valid_game(log_id, match_time, raw_bytes, summary)
                known.add(log_id)
        finally:
            if self._staged_blobs:
                created = self.flush_archive()
                if created:
                    summary.archives_created.append(created)
            else:
                self._persist()
        summary.total_collected = len(self._manifest_by_id)
        summary.elapsed_sec = max(0.0, self._monotonic() - start_mono)
        return summary
