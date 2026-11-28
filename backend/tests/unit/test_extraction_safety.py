"""Extraction containment regressions."""

from __future__ import annotations

import os
import subprocess
import zipfile
from pathlib import Path

import pytest
from app.processing import extraction


def test_zip_sibling_prefix_escape_rejected(tmp_path):
    dest = tmp_path / "Rel"
    dest.mkdir()
    with pytest.raises(ValueError):
        extraction._validate_archive_path("../Rel.x/evil.mkv", dest)
    z = tmp_path / "a.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("../Rel.x/evil.mkv", "x")
    assert not extraction.extract_zip(z, dest).success
    assert not (tmp_path / "Rel.x").exists()


def _fake_run(populate):
    def run(cmd, **kw):
        staging = Path(cmd[-1].rstrip("/")) if cmd[0] == "unrar" else Path(cmd[-1][2:])
        populate(staging)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    return run


def test_rar_symlink_rejected_and_release_untouched(tmp_path, monkeypatch):
    dest = tmp_path / "Rel"
    dest.mkdir()
    (dest / "keep.nfo").write_text("keep")
    archive = dest / "a.rar"
    archive.write_text("x")

    def populate(staging):
        (staging / "ok.mkv").write_text("v")
        (staging / "link").write_text("x")  # symlinks need privileges on Windows: fake the check

    real = Path.is_symlink
    monkeypatch.setattr(Path, "is_symlink", lambda self: self.name == "link" or real(self))

    monkeypatch.setattr(extraction.subprocess, "run", _fake_run(populate))
    res = extraction.extract_rar(archive, dest)
    assert not res.success
    assert (dest / "keep.nfo").exists() and not (dest / "ok.mkv").exists()
    assert not [p for p in dest.iterdir() if p.name.startswith(".haularr-extract-")]


def test_rar_clean_extraction_merged(tmp_path, monkeypatch):
    dest = tmp_path / "Rel"
    dest.mkdir()
    archive = dest / "a.rar"
    archive.write_text("x")
    monkeypatch.setattr(
        extraction.subprocess,
        "run",
        _fake_run(lambda s: ((s / "d").mkdir(), (s / "d" / "ok.mkv").write_text("v"))),
    )
    res = extraction.extract_rar(archive, dest)
    assert res.success and res.extracted_files == [str(Path("d") / "ok.mkv")]
    assert (dest / "d" / "ok.mkv").exists()


def test_rar_file_count_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(extraction, "MAX_FILE_COUNT", 1)
    st = tmp_path / "s"
    st.mkdir()
    (st / "a").write_text("1")
    (st / "b").write_text("2")
    assert "Too many" in extraction._check_extracted_tree(st)


def _permissions(path: Path):
    if os.name != "nt":
        return path.stat().st_mode
    out = subprocess.check_output(["icacls", str(path)], text=True, errors="replace")
    return [line.replace(str(path), "").strip() for line in out.split("\n\n")[0].splitlines()]


def test_rar_staging_keeps_normal_permissions(tmp_path, monkeypatch):
    dest = tmp_path / "Rel"
    dest.mkdir()
    if os.name == "nt":  # an inherited "Everyone: read" stands in for the media server's access
        subprocess.run(["icacls", str(dest), "/grant", "*S-1-1-0:(OI)(CI)R"], check=True)
    (dest / "plain").mkdir()
    (dest / "plain.mkv").write_text("v")
    archive = dest / "a.rar"
    archive.write_text("x")
    staged = []

    def populate(staging):
        staged.append(_permissions(staging) if os.name != "nt" else None)
        (staging / "ok.mkv").write_text("v")

    fake = _fake_run(populate)
    real_run = subprocess.run

    def run(cmd, **kw):  # icacls goes through subprocess too
        return fake(cmd, **kw) if cmd[0] in ("unrar", "7z") else real_run(cmd, **kw)

    monkeypatch.setattr(extraction.subprocess, "run", run)
    assert extraction.extract_rar(archive, dest).success
    # A moved file keeps the ACL it got in staging, so it must match a file made in place.
    assert _permissions(dest / "ok.mkv") == _permissions(dest / "plain.mkv")
    if os.name != "nt":
        assert staged == [_permissions(dest / "plain")]


def test_stale_staging_ignored_removed_and_not_published(tmp_path):
    from app.processing.publication import publish_item

    item = tmp_path / "A" / "Rel"
    item.mkdir(parents=True)
    with zipfile.ZipFile(item / "x.zip", "w") as zf:
        zf.writestr("movie.mkv", "v")
    stale = item / ".haularr-extract-abc"
    stale.mkdir()
    (stale / "junk.rar").write_text("half")
    (stale / "partial.mkv").write_text("half")

    assert extraction.detect_archives(item) == [item / "x.zip"]
    extraction.remove_stale_staging(item)
    assert not stale.exists()

    # even if it were still there, publication skips it
    stale.mkdir()
    (stale / "partial.mkv").write_text("half")
    assert extraction.extract_zip(item / "x.zip", item).success
    out = tmp_path / "B"
    out.mkdir()
    res = publish_item(item, str(out), {"Rel/x.zip"})
    assert res.success
    assert (out / "Rel" / "movie.mkv").exists()
    assert not (out / "Rel" / ".haularr-extract-abc").exists()
