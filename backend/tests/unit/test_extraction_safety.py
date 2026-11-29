"""Extraction containment regressions."""

from __future__ import annotations

import os
import subprocess
import zipfile
from pathlib import Path

import pytest
from app.processing import extraction
from app.tasks import CommandResult, drain


def test_zip_sibling_prefix_escape_rejected(tmp_path):
    dest = tmp_path / "Rel"
    dest.mkdir()
    with pytest.raises(ValueError):
        extraction._validate_archive_path("../Rel.x/evil.mkv", dest)
    z = tmp_path / "a.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("../Rel.x/evil.mkv", "x")
    assert not drain(extraction.extract_zip(z, dest)).success
    assert not (tmp_path / "Rel.x").exists()


def _fake_run(populate):
    def run(cmd, parser=None, **kw):
        populate(Path(cmd[-1].rstrip("/")))
        yield 100
        return CommandResult(0, [])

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

    res = drain(extraction.extract_rar(archive, dest, run=_fake_run(populate)))
    assert not res.success
    assert (dest / "keep.nfo").exists() and not (dest / "ok.mkv").exists()
    assert not [p for p in dest.iterdir() if p.name.startswith(".haularr-extract-")]


def test_rar_clean_extraction_merged(tmp_path):
    dest = tmp_path / "Rel"
    dest.mkdir()
    archive = dest / "a.rar"
    archive.write_text("x")
    run = _fake_run(lambda s: ((s / "d").mkdir(), (s / "d" / "ok.mkv").write_text("v")))
    res = drain(extraction.extract_rar(archive, dest, run=run))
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


def test_rar_staging_keeps_normal_permissions(tmp_path):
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

    assert drain(extraction.extract_rar(archive, dest, run=_fake_run(populate))).success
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
    extraction.remove_stale_staging.inline(item)
    assert not stale.exists()

    # even if it were still there, publication skips it
    stale.mkdir()
    (stale / "partial.mkv").write_text("half")
    assert drain(extraction.extract_zip(item / "x.zip", item)).success
    out = tmp_path / "B"
    out.mkdir()
    res = publish_item.inline(item, str(out), {"Rel/x.zip"})
    assert res.success
    assert (out / "Rel" / "movie.mkv").exists()
    assert not (out / "Rel" / ".haularr-extract-abc").exists()


def test_parse_percent():
    assert extraction.parse_percent(" 66%") == 66
    assert extraction.parse_percent("Extracting from /in/Done 100%.rar") is None


def test_archive_set_size(tmp_path):
    files = {
        "x.part01.rar": 1,
        "x.part02.rar": 2,
        "y.rar": 10,
        "y.r00": 20,
        "xy.rar": 100,
        "y.nfo": 200,
        "z.zip": 300,
        "sub/y.r01": 400,  # same name in another release folder
    }
    sizes = {tmp_path / name: size for name, size in files.items()}
    assert extraction.archive_set_size(tmp_path / "x.part01.rar", sizes) == 3
    assert extraction.archive_set_size(tmp_path / "y.rar", sizes) == 30
    assert extraction.archive_set_size(tmp_path / "y.r00", sizes) == 30
    assert extraction.archive_set_size(tmp_path / "z.zip", sizes) == 300
    assert extraction.archive_set_size(tmp_path / "nested.rar", sizes) == 0


def test_zip_yields_percent_between_chunks(tmp_path):
    z = tmp_path / "a.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("a.bin", bytes(3 * 65536))
        zf.writestr("b.bin", bytes(65536))
    assert list(extraction.extract_zip(z, tmp_path / "out")) == [25, 50, 75, 100]


def test_rar_failure_reports_first_error(tmp_path):
    def run(cmd, parser, *, stderr, **kw):
        # UNRAR 7.12 with a missing volume
        stderr.write(b"\nCannot find volume a.part3.rar\na.mkv    - checksum error\n")
        yield 100
        return CommandResult(3, [])

    res = drain(extraction.extract_rar(tmp_path / "a.rar", tmp_path, run=run))
    assert (res.success, res.error) == (False, "unrar exited 3: Cannot find volume a.part3.rar")


def test_rar_without_unrar(tmp_path):
    def run(cmd, parser, **kw):
        raise FileNotFoundError(cmd[0])
        yield

    res = drain(extraction.extract_rar(tmp_path / "a.rar", tmp_path, run=run))
    assert (res.success, res.error) == (False, "unrar is not installed")
