"""Tests for authoritative GitHub Releases state sync (`src/state_sync.py`)."""

from __future__ import annotations

import datetime as dt
import io
import sqlite3
import tarfile
from pathlib import Path
from typing import Any

import pytest

from src.state_sync import (
    CORE_ALLOWED_FILES,
    CORE_ASSET_NAME,
    OHLCV_ASSET_NAME,
    GitHubReleaseStateSync,
    _assert_allowed_filename,
    build_state_archive,
    safe_extract_state_archive,
)


def _create_wal_sqlite(db_path: Path, value: str) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("CREATE TABLE items (k TEXT PRIMARY KEY, v TEXT NOT NULL)")
    conn.execute("INSERT INTO items (k, v) VALUES ('alpha', ?)", (value,))
    conn.commit()
    conn.close()


def test_allowlist_blocks_private_and_traversal_filenames() -> None:
    assert _assert_allowed_filename("signal_ledger.db") == "signal_ledger.db"
    for bad in (
        "positions.csv",
        "orders.csv",
        "reminders.json",
        "schwab_tokens.json",
        "covered_call_alerts_state.json",
        ".env",
        "../signal_ledger.db",
        "subdir/signal_ledger.db",
        "random_file.txt",
    ):
        with pytest.raises(ValueError):
            _assert_allowed_filename(bad)


def test_build_and_extract_preserves_wal_sqlite_and_excludes_private_files(tmp_path: Path) -> None:
    src_dir = tmp_path / "src_data"
    dst_dir = tmp_path / "dst_data"
    src_dir.mkdir()

    # Create allowlisted WAL SQLite DB + jsonl + private files that MUST NEVER be bundled
    _create_wal_sqlite(src_dir / "signal_ledger.db", "verified-row")
    (src_dir / "runs.jsonl").write_text('{"run_date":"2026-12-22"}\n', encoding="utf-8")
    (src_dir / "positions.csv").write_text("Symbol,Qty\nPLTR,100\n", encoding="utf-8")
    (src_dir / "schwab_tokens.json").write_text('{"refresh_token":"SECRET"}\n', encoding="utf-8")
    (src_dir / "covered_call_alerts_state.json").write_text('{"RBRK":"sent"}\n', encoding="utf-8")

    archive = tmp_path / CORE_ASSET_NAME
    included = build_state_archive(src_dir, CORE_ALLOWED_FILES, archive)
    assert set(included) == {"signal_ledger.db", "runs.jsonl"}
    assert "positions.csv" not in included
    assert "schwab_tokens.json" not in included

    # Plant a stale WAL sidecar in destination and ensure extraction replaces DB cleanly
    dst_dir.mkdir()
    (dst_dir / "signal_ledger.db-wal").write_bytes(b"stale-wal-bytes")

    extracted = safe_extract_state_archive(archive, dst_dir, frozenset(CORE_ALLOWED_FILES))
    assert set(extracted) == {"signal_ledger.db", "runs.jsonl"}
    assert not (dst_dir / "signal_ledger.db-wal").exists()

    conn = sqlite3.connect(str(dst_dir / "signal_ledger.db"))
    try:
        row = conn.execute("SELECT v FROM items WHERE k = 'alpha'").fetchone()
    finally:
        conn.close()
    assert row == ("verified-row",)


def test_safe_extract_rejects_tar_slip_symlinks_and_unallowlisted_members(tmp_path: Path) -> None:
    # 1. Path traversal member
    bad_trav = tmp_path / "trav.tar.gz"
    with tarfile.open(bad_trav, "w:gz") as tf:
        info = tarfile.TarInfo(name="../signal_ledger.db")
        payload = b"evil"
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    with pytest.raises(ValueError, match="Unsafe state filename"):
        safe_extract_state_archive(bad_trav, tmp_path / "out1")

    # 2. Symlink member
    bad_sym = tmp_path / "sym.tar.gz"
    with tarfile.open(bad_sym, "w:gz") as tf:
        info = tarfile.TarInfo(name="signal_ledger.db")
        info.type = tarfile.SYMTYPE
        info.linkname = "/etc/passwd"
        tf.addfile(info)
    with pytest.raises(ValueError, match="Non-regular archive member"):
        safe_extract_state_archive(bad_sym, tmp_path / "out2")

    # 3. Unallowlisted file
    bad_name = tmp_path / "unlisted.tar.gz"
    with tarfile.open(bad_name, "w:gz") as tf:
        info = tarfile.TarInfo(name="positions.csv")
        payload = b"x"
        info.size = len(payload)
        tf.addfile(info, io.BytesIO(payload))
    with pytest.raises(ValueError, match="Forbidden private/secret"):
        safe_extract_state_archive(bad_name, tmp_path / "out3")


def test_github_release_push_and_pull_roundtrip(tmp_path: Path) -> None:
    class _FakeResp:
        def __init__(self, status_code: int, payload: Any = None, content: bytes = b"") -> None:
            self.status_code = status_code
            self._payload = payload
            self.content = content

        def json(self) -> Any:
            return self._payload

        def raise_for_status(self) -> None:
            if self.status_code >= 400:
                import requests

                raise requests.HTTPError(f"HTTP {self.status_code}")

    class _FakeSession:
        def __init__(self) -> None:
            self.releases: dict[str, dict[str, Any]] = {}
            self.assets: dict[int, bytes] = {}
            self.next_rel_id = 100
            self.next_asset_id = 500

        def get(self, url: str, headers: dict[str, str] | None = None, timeout: float = 60.0) -> _FakeResp:
            if "/releases/tags/" in url:
                tag = url.rsplit("/releases/tags/", 1)[1]
                rel = self.releases.get(tag)
                return _FakeResp(200, rel) if rel else _FakeResp(404)
            if "/releases/assets/" in url:
                aid = int(url.rsplit("/releases/assets/", 1)[1])
                return _FakeResp(200, content=self.assets[aid]) if aid in self.assets else _FakeResp(404)
            return _FakeResp(404)

        def post(
            self,
            url: str,
            headers: dict[str, str] | None = None,
            json: Any = None,
            params: dict[str, str] | None = None,
            data: bytes | None = None,
            timeout: float = 60.0,
        ) -> _FakeResp:
            if url.endswith("/releases"):
                tag = json["tag_name"]
                rel = {"id": self.next_rel_id, "tag_name": tag, "assets": []}
                self.next_rel_id += 1
                self.releases[tag] = rel
                return _FakeResp(201, rel)
            if "/assets" in url and params and "name" in params:
                rel_id = int(url.split("/releases/")[1].split("/assets")[0])
                rel = next(r for r in self.releases.values() if r["id"] == rel_id)
                aid = self.next_asset_id
                self.next_asset_id += 1
                self.assets[aid] = bytes(data or b"")
                asset_meta = {"id": aid, "name": params["name"]}
                rel["assets"].append(asset_meta)
                return _FakeResp(201, asset_meta)
            return _FakeResp(400)

        def delete(self, url: str, headers: dict[str, str] | None = None, timeout: float = 60.0) -> _FakeResp:
            aid = int(url.rsplit("/releases/assets/", 1)[1])
            self.assets.pop(aid, None)
            for rel in self.releases.values():
                rel["assets"] = [a for a in rel["assets"] if a["id"] != aid]
            return _FakeResp(204)

    fake_sess = _FakeSession()
    sync = GitHubReleaseStateSync("speshulted/AGY", token="ghp_test_token_123", session=fake_sess)  # type: ignore[arg-type]

    # Seed source data dir
    src_dir = tmp_path / "machine_a"
    src_dir.mkdir()
    _create_wal_sqlite(src_dir / "signal_ledger.db", "cloud-master")
    _create_wal_sqlite(src_dir / "ohlcv_bars.db", "bars-ok")

    push_res = sync.push_state(src_dir, weekly_backup=True, as_of=dt.date(2026, 12, 25))
    assert push_res["ok"] is True
    assert push_res["uploaded_core"] == ["signal_ledger.db"]
    assert push_res["uploaded_ohlcv"] == ["ohlcv_bars.db"]
    assert push_res["backup_tag"] == "ep-state-backup-2026-W52"
    assert CORE_ASSET_NAME in [a["name"] for a in fake_sess.releases["ep-state-latest"]["assets"]]
    assert OHLCV_ASSET_NAME in [a["name"] for a in fake_sess.releases["ep-state-latest"]["assets"]]

    # Pull onto fresh machine B
    dst_dir = tmp_path / "machine_b"
    pull_res = sync.pull_state(dst_dir)
    assert pull_res["found"] is True
    assert pull_res["extracted_core"] == ["signal_ledger.db"]
    assert pull_res["extracted_ohlcv"] == ["ohlcv_bars.db"]

    conn = sqlite3.connect(str(dst_dir / "signal_ledger.db"))
    assert conn.execute("SELECT v FROM items WHERE k = 'alpha'").fetchone() == ("cloud-master",)
    conn.close()

    # Also verify two-job pack + upload-dir flow
    from src.state_sync import pack_state_to_dir

    bundle_dir = tmp_path / "staged_bundle"
    packed = pack_state_to_dir(src_dir, bundle_dir)
    assert packed["packed_core"] == ["signal_ledger.db"]
    assert packed["packed_ohlcv"] == ["ohlcv_bars.db"]
    up = sync.upload_packed_dir(bundle_dir, weekly_backup=False)
    assert set(up["uploaded"]) == {CORE_ASSET_NAME, OHLCV_ASSET_NAME}
