"""Validate standalone 4-cell Colab notebook syntax and end-to-end execution."""

from __future__ import annotations

import csv
import gzip
import io
import json
import sys
import tarfile
import types
import urllib.request
from pathlib import Path

import pytest

from conftest import gzip_bytes, make_mjlog_xml

NOTEBOOK_PATH = Path(__file__).resolve().parent.parent / "notebooks" / "collect_paifu_colab.ipynb"


class _FakeHTTPResponse(io.BytesIO):
    def __init__(self, body: bytes, status: int = 200) -> None:
        super().__init__(body)
        self.status = status
        self.headers = {}

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def test_notebook_structure_defaults_and_syntax() -> None:
    nb = json.loads(NOTEBOOK_PATH.read_text(encoding="utf-8"))
    cells = nb["cells"]
    assert len(cells) == 4
    assert all(c["cell_type"] == "code" for c in cells)

    sources = ["".join(c["source"]) for c in cells]
    for idx, src in enumerate(sources, start=1):
        compile(src, f"cell_{idx}.py", "exec")

    joined = "\n".join(sources)
    assert "!git" not in joined
    assert "subprocess" not in joined
    assert "os.system" not in joined
    assert 'RUN_HOURS = 8.0' in sources[1]
    assert 'MODE = "batch"' in sources[1]
    assert "AUTO_DISCONNECT = True" in sources[1]
    assert "runtime.unassign" in sources[3]


def test_notebook_executes_standalone_all_4_cells(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    nb = json.loads(NOTEBOOK_PATH.read_text(encoding="utf-8"))
    sources = ["".join(c["source"]) for c in nb["cells"]]

    # Prepare 102 mock log IDs (first 2 corrupt so parse_success_rate verifies filtering -> 100 valid games)
    total_ids = 102
    log_ids = [f"2026122900gm-00a9-0000-{i:08x}" for i in range(1, total_ids + 1)]
    scc_lines = [
        f"00:{i % 60:02d} | 20 | 四鳳南喰赤－ | <a href=\"http://tenhou.net/0/?log={lid}\">牌譜</a>"
        for i, lid in enumerate(log_ids, start=1)
    ]
    scc_gz = gzip.compress("\n".join(scc_lines).encode("utf-8"), mtime=0)
    index_js = f"list([{{file:'scc20261229.html.gz',size:{len(scc_gz)}}}]);".encode("utf-8")

    # 8 recurring players so players reach >= 2 games and get styled cleanly
    pool = [f"MockPlayer{k}" for k in range(8)]
    payloads: dict[str, bytes] = {}
    for i, lid in enumerate(log_ids):
        if i < 2:
            payloads[lid] = b"<mjloggm><BROKEN"
        else:
            p_names = (
                pool[i % 8],
                pool[(i + 1) % 8],
                pool[(i + 2) % 8],
                pool[(i + 3) % 8],
            )
            payloads[lid] = gzip_bytes(make_mjlog_xml(names=p_names))

    def fake_urlopen(req: urllib.request.Request | str, timeout: float = 15.0) -> _FakeHTTPResponse:
        url = req.full_url if isinstance(req, urllib.request.Request) else req
        if url == "https://tenhou.net/sc/raw/list.cgi":
            return _FakeHTTPResponse(index_js)
        if url == "https://tenhou.net/sc/raw/list.cgi?old":
            return _FakeHTTPResponse(b"list([]);")
        if url.endswith("scc20261229.html.gz"):
            return _FakeHTTPResponse(scc_gz)
        if url.startswith("https://tenhou.net/0/log/?"):
            lid = url.split("?", 1)[1]
            return _FakeHTTPResponse(payloads[lid])
        raise AssertionError(f"Unexpected URL requested: {url}")

    # Mock google.colab drive & runtime modules
    events: list[str] = []
    google_pkg = types.ModuleType("google")
    colab_pkg = types.ModuleType("google.colab")
    drive_mod = types.ModuleType("google.colab.drive")
    runtime_mod = types.ModuleType("google.colab.runtime")
    drive_mod.mount = lambda path: events.append(f"mount:{path}")  # type: ignore[attr-defined]
    drive_mod.flush_and_unmount = lambda: events.append("flush_and_unmount")  # type: ignore[attr-defined]
    runtime_mod.unassign = lambda: events.append("unassign")  # type: ignore[attr-defined]
    colab_pkg.drive = drive_mod  # type: ignore[attr-defined]
    colab_pkg.runtime = runtime_mod  # type: ignore[attr-defined]
    google_pkg.colab = colab_pkg  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "google", google_pkg)
    monkeypatch.setitem(sys.modules, "google.colab", colab_pkg)
    monkeypatch.setitem(sys.modules, "google.colab.drive", drive_mod)
    monkeypatch.setitem(sys.modules, "google.colab.runtime", runtime_mod)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr("time.sleep", lambda _: None)
    monkeypatch.setenv("PAIFU_SAVE_DIR", str(tmp_path))

    # Remove src/ from sys.path to guarantee zero external repo dependency
    src_path_str = str(NOTEBOOK_PATH.parent.parent / "src")
    filtered_path = [p for p in sys.path if Path(p).resolve() != Path(src_path_str).resolve()]
    monkeypatch.setattr(sys, "path", filtered_path)

    ns: dict[str, object] = {}
    for idx, src in enumerate(sources, start=1):
        exec(compile(src, f"cell_{idx}.py", "exec"), ns)

    stdout = capsys.readouterr().out
    assert "正常パース率:" in stdout
    assert "平均和了率:" in stdout
    assert "平均放銃率:" in stdout
    assert "平均副露率(暗槓除外):" in stdout
    assert "推定所要時間:" in stdout
    assert "8時間稼働×残り約" in stdout
    assert events == ["mount:/content/drive", "flush_and_unmount", "unassign"]

    # Verify outputs written to SAVE_DIR
    with (tmp_path / "manifest.csv").open("r", encoding="utf-8") as fh:
        manifest_rows = list(csv.DictReader(fh))
    assert len(manifest_rows) == 100

    archives = list((tmp_path / "archives").glob("*.tar.gz"))
    assert len(archives) == 1
    with tarfile.open(archives[0], "r:gz") as tf:
        assert len(tf.getnames()) == 100

    with (tmp_path / "player_stats.csv").open("r", encoding="utf-8") as fh:
        stats_rows = list(csv.DictReader(fh))
    assert len(stats_rows) == 8

    with (tmp_path / "player_styles.csv").open("r", encoding="utf-8") as fh:
        style_rows = list(csv.DictReader(fh))
    assert len(style_rows) == 8
    assert len(json.loads(style_rows[0]["style_vector"])) == 5
    for raw_name in pool:
        assert raw_name not in (tmp_path / "player_stats.csv").read_text(encoding="utf-8")
        assert raw_name not in (tmp_path / "player_styles.csv").read_text(encoding="utf-8")


def test_notebook_cell1_retries_drive_mount_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    nb = json.loads(NOTEBOOK_PATH.read_text(encoding="utf-8"))
    cell_1_src = "".join(nb["cells"][0]["source"])

    class _FakeMessageError(RuntimeError):
        pass

    attempts = {"count": 0}

    def flaky_mount(path: str) -> None:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise _FakeMessageError("credential propagation was unsuccessful")

    google_pkg = types.ModuleType("google")
    colab_pkg = types.ModuleType("google.colab")
    drive_mod = types.ModuleType("google.colab.drive")
    drive_mod.mount = flaky_mount  # type: ignore[attr-defined]
    colab_pkg.drive = drive_mod  # type: ignore[attr-defined]
    google_pkg.colab = colab_pkg  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "google", google_pkg)
    monkeypatch.setitem(sys.modules, "google.colab", colab_pkg)
    monkeypatch.setitem(sys.modules, "google.colab.drive", drive_mod)
    monkeypatch.setattr("time.sleep", lambda _: None)
    monkeypatch.setattr("os.path.isdir", lambda path: False if path == "/content/drive/MyDrive" else True)

    ns: dict[str, object] = {}
    exec(compile(cell_1_src, "cell_1.py", "exec"), ns)

    assert attempts["count"] == 2
    assert "リトライ 1/1" in capsys.readouterr().out

