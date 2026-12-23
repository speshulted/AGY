"""Authoritative GitHub Releases state synchronization for Equity Pulse.

Makes GitHub Releases (`ep-state-latest` + weekly Friday snapshots `ep-state-backup-YYYY-Www`)
the authoritative, durable store for Equity Pulse's PUBLIC market/research databases so daily
runs work cleanly with zero PC dependency and any machine can recover full history in one command.

Strict Privacy Boundary:
- ONLY explicitly allowlisted public research files are ever bundled or extracted:
  * Core bundle (`ep-state-core.tar.gz`): `signal_ledger.db`, `research_cache.db`,
    `catalyst_intel.db`, `runs.jsonl`, `setups.jsonl`, `assessment_checkpoints.json`,
    `sec_ticker_map.json`
  * OHLCV bundle (`ep-state-ohlcv.tar.gz`): `ohlcv_bars.db`
- Personal holdings, orders, reminders, Schwab tokens, `.env`, and covered-call alert state
  are explicitly forbidden and NEVER included in GitHub Releases.
"""

from __future__ import annotations

import datetime as dt
import os
import re
import shutil
import sqlite3
import subprocess
import tarfile
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests

from src.config import DATA_DIR, load_env

DEFAULT_STATE_TAG = "ep-state-latest"
CORE_ASSET_NAME = "ep-state-core.tar.gz"
OHLCV_ASSET_NAME = "ep-state-ohlcv.tar.gz"

CORE_ALLOWED_FILES: tuple[str, ...] = (
    "signal_ledger.db",
    "research_cache.db",
    "catalyst_intel.db",
    "runs.jsonl",
    "setups.jsonl",
    "assessment_checkpoints.json",
    "sec_ticker_map.json",
)
OHLCV_ALLOWED_FILES: tuple[str, ...] = ("ohlcv_bars.db",)
ALL_ALLOWED_FILES: frozenset[str] = frozenset(CORE_ALLOWED_FILES + OHLCV_ALLOWED_FILES)

FORBIDDEN_SUBSTRINGS: tuple[str, ...] = (
    ".env",
    "positions",
    "orders",
    "reminders",
    "schwab",
    "portfolio",
    "covered_call",
    "intraday_alerts",
    "token",
    "secret",
    "key",
    ".pem",
)

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_TAG_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_MAX_EXTRACT_FILE_BYTES = 512 * 1024 * 1024  # 512 MiB cap per extracted file (tar-bomb guard)


def _assert_allowed_filename(name: str, allowed: frozenset[str] = ALL_ALLOWED_FILES) -> str:
    """Strictly validate that `name` is a flat, allowlisted public research filename."""
    clean = str(name or "").strip()
    if not clean or "/" in clean or "\\" in clean or ".." in clean or clean != Path(clean).name:
        raise ValueError(f"Unsafe state filename rejected: {name!r}")
    low = clean.lower()
    for bad in FORBIDDEN_SUBSTRINGS:
        if bad in low:
            raise ValueError(f"Forbidden private/secret filename rejected: {clean!r}")
    if clean not in allowed:
        raise ValueError(f"Unallowlisted state filename rejected: {clean!r}")
    return clean


def _validate_repo(repo: str) -> str:
    clean = str(repo or "").strip()
    if not _REPO_RE.fullmatch(clean):
        raise ValueError(f"Invalid GitHub repository format (expected owner/name): {repo!r}")
    return clean


def _validate_tag(tag: str) -> str:
    clean = str(tag or "").strip()
    if not _TAG_RE.fullmatch(clean):
        raise ValueError(f"Invalid GitHub release tag: {tag!r}")
    return clean


def detect_github_repo(explicit_repo: str | None = None) -> str:
    """Resolve `owner/repo` from argument, `GITHUB_REPOSITORY` env var, or `git remote get-url origin`."""
    if explicit_repo and explicit_repo.strip():
        return _validate_repo(explicit_repo)
    env_repo = os.getenv("GITHUB_REPOSITORY", "").strip()
    if env_repo:
        return _validate_repo(env_repo)
    try:
        out = subprocess.check_output(
            ["git", "remote", "get-url", "origin"],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5,
        ).strip()
    except Exception as exc:
        raise RuntimeError(f"Could not detect GitHub repository from env or git origin ({type(exc).__name__})") from None
    # Parse https://github.com/owner/repo(.git) or git@github.com:owner/repo(.git)
    m = re.search(r"github\.com[:/]([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?$", out)
    if not m:
        raise RuntimeError("Git origin remote is not a recognizable GitHub repository URL")
    return _validate_repo(m.group(1))


def detect_github_token(explicit_token: str | None = None) -> str:
    """Resolve GitHub token from argument, `GITHUB_TOKEN`, or `GH_TOKEN` (never prints value)."""
    load_env()
    for candidate in (explicit_token, os.getenv("GITHUB_TOKEN"), os.getenv("GH_TOKEN")):
        if candidate and candidate.strip():
            return candidate.strip()
    return ""


def _snapshot_file(src_path: Path, dst_path: Path) -> None:
    """Copy a file cleanly; use SQLite online backup API for `.db` files so WAL data is flushed."""
    if src_path.suffix.lower() == ".db":
        src_conn = sqlite3.connect(str(src_path))
        dst_conn = sqlite3.connect(str(dst_path))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
    else:
        shutil.copy2(src_path, dst_path)


def build_state_archive(
    data_dir: Path,
    filenames: tuple[str, ...],
    output_tar_gz: Path,
) -> list[str]:
    """Create a `.tar.gz` bundle containing ONLY existing allowlisted public research files."""
    src_dir = Path(data_dir)
    included: list[str] = []
    allowed_set = frozenset(filenames)
    for fname in filenames:
        _assert_allowed_filename(fname, allowed_set)

    with tempfile.TemporaryDirectory(prefix="ep_state_pack_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        staged: list[tuple[str, Path]] = []
        for fname in filenames:
            src_file = src_dir / fname
            if not src_file.is_file() or src_file.is_symlink():
                continue
            dst_file = tmp_root / fname
            _snapshot_file(src_file, dst_file)
            staged.append((fname, dst_file))
            included.append(fname)

        if not staged:
            return []

        output_tar_gz.parent.mkdir(parents=True, exist_ok=True)
        tmp_archive = output_tar_gz.with_suffix(output_tar_gz.suffix + ".tmp")
        with tarfile.open(tmp_archive, mode="w:gz", compresslevel=6) as tf:
            for fname, staged_path in staged:
                tf.add(staged_path, arcname=fname, recursive=False)
        os.replace(tmp_archive, output_tar_gz)
    return included


def safe_extract_state_archive(
    archive_path: Path,
    data_dir: Path,
    allowed_files: frozenset[str] = ALL_ALLOWED_FILES,
) -> list[str]:
    """Safely extract ONLY allowlisted regular flat files from a `.tar.gz` archive (Tar-Slip hardened)."""
    target_dir = Path(data_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[str] = []

    with tarfile.open(archive_path, mode="r:gz") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                raise ValueError(f"Non-regular archive member rejected: {member.name!r}")
            clean_name = _assert_allowed_filename(member.name, allowed_files)
            if member.size < 0 or member.size > _MAX_EXTRACT_FILE_BYTES:
                raise ValueError(f"Archive member size out of bounds: {clean_name!r} ({member.size} bytes)")
            src_fp = tf.extractfile(member)
            if src_fp is None:
                continue

            fd, tmp_name = tempfile.mkstemp(dir=str(target_dir), prefix=f".{clean_name}.", suffix=".tmp")
            tmp_path = Path(tmp_name)
            written = 0
            try:
                with os.fdopen(fd, "wb") as dst_fp:
                    while True:
                        chunk = src_fp.read(1024 * 1024)
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > _MAX_EXTRACT_FILE_BYTES:
                            raise ValueError(f"Archive member exceeded size limit during read: {clean_name!r}")
                        dst_fp.write(chunk)
                dest_path = target_dir / clean_name
                os.replace(tmp_path, dest_path)
                # Remove stale WAL/SHM sidecars if replacing a SQLite DB
                if clean_name.endswith(".db"):
                    for sidecar_ext in ("-wal", "-shm", "-journal"):
                        sidecar = target_dir / f"{clean_name}{sidecar_ext}"
                        if sidecar.exists():
                            try:
                                sidecar.unlink()
                            except OSError:
                                pass
                extracted.append(clean_name)
            except Exception:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise
    return extracted


class GitHubReleaseStateSync:
    """Pure-Python GitHub Releases REST client for authoritative Equity Pulse state."""

    API_BASE = "https://api.github.com"
    UPLOAD_BASE = "https://uploads.github.com"

    def __init__(
        self,
        repo: str,
        token: str = "",
        *,
        timeout: float = 60.0,
        session: requests.Session | None = None,
    ) -> None:
        self.repo = _validate_repo(repo)
        self.token = token.strip()
        self.timeout = float(timeout)
        self.session = session or requests.Session()

    def _headers(self, *, accept: str = "application/vnd.github+json", content_type: str | None = None) -> dict[str, str]:
        hdrs = {
            "Accept": accept,
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "EquityPulse-StateSync/1.0",
        }
        if self.token:
            hdrs["Authorization"] = f"Bearer {self.token}"
        if content_type:
            hdrs["Content-Type"] = content_type
        return hdrs

    def get_release_by_tag(self, tag: str) -> dict[str, Any] | None:
        clean_tag = _validate_tag(tag)
        url = f"{self.API_BASE}/repos/{self.repo}/releases/tags/{clean_tag}"
        try:
            resp = self.session.get(url, headers=self._headers(), timeout=self.timeout)
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as exc:
            raise RuntimeError(f"GitHub release lookup failed for {clean_tag} ({type(exc).__name__})") from None

    def ensure_release(self, tag: str, *, name: str | None = None, body: str | None = None) -> dict[str, Any]:
        clean_tag = _validate_tag(tag)
        existing = self.get_release_by_tag(clean_tag)
        if existing is not None:
            return existing
        if not self.token:
            raise RuntimeError("GITHUB_TOKEN is required to create or update GitHub Releases")
        url = f"{self.API_BASE}/repos/{self.repo}/releases"
        payload = {
            "tag_name": clean_tag,
            "name": name or f"Equity Pulse State ({clean_tag})",
            "body": body or "Authoritative Equity Pulse public research databases (zero personal data or secrets).",
            "draft": False,
            "prerelease": True,
        }
        try:
            resp = self.session.post(url, headers=self._headers(), json=payload, timeout=self.timeout)
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as exc:
            raise RuntimeError(f"GitHub release creation failed for {clean_tag} ({type(exc).__name__})") from None

    def upload_asset_replace(self, release: dict[str, Any], asset_name: str, file_path: Path) -> dict[str, Any]:
        if not self.token:
            raise RuntimeError("GITHUB_TOKEN is required to upload GitHub Release assets")
        release_id = int(release["id"])
        for asset in release.get("assets") or []:
            if asset.get("name") == asset_name and asset.get("id") is not None:
                del_url = f"{self.API_BASE}/repos/{self.repo}/releases/assets/{int(asset['id'])}"
                try:
                    del_resp = self.session.delete(del_url, headers=self._headers(), timeout=self.timeout)
                    if del_resp.status_code not in (200, 204, 404):
                        del_resp.raise_for_status()
                except requests.RequestException as exc:
                    raise RuntimeError(f"Failed to remove prior asset {asset_name} ({type(exc).__name__})") from None

        upload_url = f"{self.UPLOAD_BASE}/repos/{self.repo}/releases/{release_id}/assets"
        data_bytes = Path(file_path).read_bytes()
        try:
            resp = self.session.post(
                upload_url,
                params={"name": asset_name},
                headers=self._headers(content_type="application/gzip"),
                data=data_bytes,
                timeout=max(self.timeout, 120.0),
            )
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as exc:
            raise RuntimeError(f"Failed to upload asset {asset_name} ({type(exc).__name__})") from None

    def download_asset(self, asset: dict[str, Any], dest_path: Path) -> Path:
        asset_id = asset.get("id")
        if asset_id is None:
            raise RuntimeError("Release asset is missing an id")
        url = f"{self.API_BASE}/repos/{self.repo}/releases/assets/{int(asset_id)}"
        parsed = urlparse(url)
        if parsed.scheme != "https" or (parsed.hostname or "").lower() != "api.github.com":
            raise RuntimeError("Disallowed asset download host")
        try:
            resp = self.session.get(
                url,
                headers=self._headers(accept="application/octet-stream"),
                timeout=max(self.timeout, 120.0),
            )
            resp.raise_for_status()
            dest_path.write_bytes(resp.content)
            return dest_path
        except requests.RequestException as exc:
            raise RuntimeError(f"Failed to download asset {asset.get('name')} ({type(exc).__name__})") from None

    def pull_state(
        self,
        data_dir: Path = DATA_DIR,
        *,
        tag: str = DEFAULT_STATE_TAG,
        skip_ohlcv: bool = False,
    ) -> dict[str, Any]:
        """Download and safely extract authoritative state archives from GitHub Releases into `data_dir`."""
        release = self.get_release_by_tag(tag)
        if release is None:
            return {"ok": True, "found": False, "tag": tag, "extracted_core": [], "extracted_ohlcv": []}

        assets_by_name = {str(a.get("name")): a for a in (release.get("assets") or []) if a.get("name")}
        extracted_core: list[str] = []
        extracted_ohlcv: list[str] = []

        with tempfile.TemporaryDirectory(prefix="ep_state_pull_") as tmp_dir:
            tmp_root = Path(tmp_dir)
            if CORE_ASSET_NAME in assets_by_name:
                core_tar = self.download_asset(assets_by_name[CORE_ASSET_NAME], tmp_root / CORE_ASSET_NAME)
                extracted_core = safe_extract_state_archive(core_tar, data_dir, frozenset(CORE_ALLOWED_FILES))
            if not skip_ohlcv and OHLCV_ASSET_NAME in assets_by_name:
                ohlcv_tar = self.download_asset(assets_by_name[OHLCV_ASSET_NAME], tmp_root / OHLCV_ASSET_NAME)
                extracted_ohlcv = safe_extract_state_archive(ohlcv_tar, data_dir, frozenset(OHLCV_ALLOWED_FILES))

        return {
            "ok": True,
            "found": True,
            "repo": self.repo,
            "tag": tag,
            "extracted_core": extracted_core,
            "extracted_ohlcv": extracted_ohlcv,
        }

    def push_state(
        self,
        data_dir: Path = DATA_DIR,
        *,
        tag: str = DEFAULT_STATE_TAG,
        skip_ohlcv: bool = False,
        weekly_backup: bool = False,
        as_of: dt.date | None = None,
    ) -> dict[str, Any]:
        """Bundle allowlisted public research files and upload them to GitHub Releases."""
        ref_date = as_of or dt.date.today()
        uploaded_core: list[str] = []
        uploaded_ohlcv: list[str] = []
        backup_tag: str | None = None

        with tempfile.TemporaryDirectory(prefix="ep_state_push_") as tmp_dir:
            tmp_root = Path(tmp_dir)
            core_tar = tmp_root / CORE_ASSET_NAME
            uploaded_core = build_state_archive(data_dir, CORE_ALLOWED_FILES, core_tar)

            ohlcv_tar = tmp_root / OHLCV_ASSET_NAME
            if not skip_ohlcv:
                uploaded_ohlcv = build_state_archive(data_dir, OHLCV_ALLOWED_FILES, ohlcv_tar)

            if not uploaded_core and not uploaded_ohlcv:
                return {
                    "ok": True,
                    "repo": self.repo,
                    "tag": tag,
                    "uploaded_core": [],
                    "uploaded_ohlcv": [],
                    "backup_tag": None,
                    "note": "No allowlisted state files present to upload.",
                }

            release = self.ensure_release(tag)
            if uploaded_core:
                self.upload_asset_replace(release, CORE_ASSET_NAME, core_tar)
            if uploaded_ohlcv:
                self.upload_asset_replace(release, OHLCV_ASSET_NAME, ohlcv_tar)

            if weekly_backup and uploaded_core:
                iso_year, iso_week, _ = ref_date.isocalendar()
                backup_tag = f"ep-state-backup-{iso_year}-W{iso_week:02d}"
                b_rel = self.ensure_release(
                    backup_tag,
                    name=f"Equity Pulse Weekly Backup ({iso_year}-W{iso_week:02d})",
                    body="Weekly point-in-time backup of Equity Pulse public research databases.",
                )
                self.upload_asset_replace(b_rel, CORE_ASSET_NAME, core_tar)

        return {
            "ok": True,
            "repo": self.repo,
            "tag": tag,
            "uploaded_core": uploaded_core,
            "uploaded_ohlcv": uploaded_ohlcv,
            "backup_tag": backup_tag,
        }

    def upload_packed_dir(
        self,
        bundle_dir: Path,
        *,
        tag: str = DEFAULT_STATE_TAG,
        weekly_backup: bool = False,
        as_of: dt.date | None = None,
    ) -> dict[str, Any]:
        """Upload pre-packed allowlisted `.tar.gz` bundles from `bundle_dir` to GitHub Releases."""
        in_dir = Path(bundle_dir)
        ref_date = as_of or dt.date.today()
        core_tar = in_dir / CORE_ASSET_NAME
        ohlcv_tar = in_dir / OHLCV_ASSET_NAME
        has_core = core_tar.is_file() and not core_tar.is_symlink()
        has_ohlcv = ohlcv_tar.is_file() and not ohlcv_tar.is_symlink()
        if not has_core and not has_ohlcv:
            return {"ok": True, "repo": self.repo, "tag": tag, "uploaded": [], "backup_tag": None}

        release = self.ensure_release(tag)
        uploaded: list[str] = []
        if has_core:
            self.upload_asset_replace(release, CORE_ASSET_NAME, core_tar)
            uploaded.append(CORE_ASSET_NAME)
        if has_ohlcv:
            self.upload_asset_replace(release, OHLCV_ASSET_NAME, ohlcv_tar)
            uploaded.append(OHLCV_ASSET_NAME)

        backup_tag: str | None = None
        if weekly_backup and has_core:
            iso_year, iso_week, _ = ref_date.isocalendar()
            backup_tag = f"ep-state-backup-{iso_year}-W{iso_week:02d}"
            b_rel = self.ensure_release(
                backup_tag,
                name=f"Equity Pulse Weekly Backup ({iso_year}-W{iso_week:02d})",
                body="Weekly point-in-time backup of Equity Pulse public research databases.",
            )
            self.upload_asset_replace(b_rel, CORE_ASSET_NAME, core_tar)

        return {"ok": True, "repo": self.repo, "tag": tag, "uploaded": uploaded, "backup_tag": backup_tag}


def pack_state_to_dir(
    data_dir: Path,
    out_dir: Path,
    *,
    skip_ohlcv: bool = False,
) -> dict[str, Any]:
    """Pack allowlisted public research files from `data_dir` into `.tar.gz` bundles inside `out_dir`."""
    dest = Path(out_dir)
    dest.mkdir(parents=True, exist_ok=True)
    core_files = build_state_archive(data_dir, CORE_ALLOWED_FILES, dest / CORE_ASSET_NAME)
    ohlcv_files = [] if skip_ohlcv else build_state_archive(data_dir, OHLCV_ALLOWED_FILES, dest / OHLCV_ASSET_NAME)
    return {
        "ok": True,
        "out_dir": str(dest),
        "packed_core": core_files,
        "packed_ohlcv": ohlcv_files,
    }


def main(argv: list[str] | None = None) -> int:
    """Lightweight standalone CLI entrypoint (`python -m src.state_sync ...`) without pandas/yfinance."""
    import argparse
    import json

    parser = argparse.ArgumentParser(prog="state-sync", description="Sync authoritative Equity Pulse public DBs via GitHub Releases")
    parser.add_argument("action", choices=["pull", "push", "pack", "upload-dir"])
    parser.add_argument("--repo", default=None)
    parser.add_argument("--tag", default=DEFAULT_STATE_TAG)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--bundle-dir", default=None)
    parser.add_argument("--skip-ohlcv", action="store_true")
    parser.add_argument("--weekly-backup", action="store_true")
    parser.add_argument("--date", default=None)
    args = parser.parse_args(argv)

    data_dir = Path(args.data_dir) if args.data_dir else DATA_DIR
    if args.action == "pack":
        if not args.bundle_dir:
            raise SystemExit("--bundle-dir is required for pack")
        print(json.dumps(pack_state_to_dir(data_dir, Path(args.bundle_dir), skip_ohlcv=args.skip_ohlcv), indent=2))
        return 0

    sync = GitHubReleaseStateSync(detect_github_repo(args.repo), token=detect_github_token())
    as_of = dt.date.fromisoformat(args.date) if args.date else None
    if args.action == "pull":
        out = sync.pull_state(data_dir, tag=args.tag, skip_ohlcv=args.skip_ohlcv)
    elif args.action == "upload-dir":
        if not args.bundle_dir:
            raise SystemExit("--bundle-dir is required for upload-dir")
        out = sync.upload_packed_dir(Path(args.bundle_dir), tag=args.tag, weekly_backup=args.weekly_backup, as_of=as_of)
    else:
        out = sync.push_state(data_dir, tag=args.tag, skip_ohlcv=args.skip_ohlcv, weekly_backup=args.weekly_backup, as_of=as_of)
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
