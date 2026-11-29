"""Publish moves a downloaded item from the in-progress folder to the completed folder.

- single file:          inprogress/X.mkv          -> completed/X.mkv
- folder:               inprogress/Rel/...        -> completed/Rel/...
- folder with archives: only the extracted files  -> completed/Rel/...
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from app.processing import publication
from app.processing.publication import publish_item
from app.tasks import drain

LONG = (
    "Filing.Cabinets.of.the.World.S02E04.The.Drawer.That.Would.Not.Close.1080p.WEB-DL.DDP5.1.H264"
)


def _x(p: Path) -> Path:
    """Extended-length path, so test fixtures may exceed Windows' MAX_PATH."""
    return Path("\\\\?\\" + str(p)) if os.name == "nt" else p


# publish_item arguments that make every rename report another drive, so it copies
OTHER_DRIVE = {"rename": lambda src, dst: False}
EITHER_DRIVE = pytest.mark.parametrize("drive", [{}, OTHER_DRIVE], ids=["same", "other"])


@pytest.fixture
def dirs(tmp_path):
    a, b = tmp_path / "inprogress", tmp_path / "completed"
    a.mkdir()
    return a, b


def _parts(root: Path) -> list[Path]:
    return list(root.rglob("*.part"))


@EITHER_DRIVE
def test_single_file_is_moved(dirs, drive):
    a, b = dirs
    (a / "X.mkv").write_bytes(b"video")
    os.utime(a / "X.mkv", (1_000_000_000, 1_000_000_000))
    r = publish_item.inline(a / "X.mkv", str(b), downloaded={"X.mkv"}, **drive)
    assert r.success, r.error
    assert r.published_path == str(b / "X.mkv")
    assert r.published_files == ["X.mkv"]
    assert (b / "X.mkv").read_bytes() == b"video"
    assert (b / "X.mkv").stat().st_mtime == 1_000_000_000
    assert not (a / "X.mkv").exists()
    assert not _parts(b)


@EITHER_DRIVE
def test_folder_is_moved_whole(dirs, drive):
    a, b = dirs
    (a / "Rel" / "Subs").mkdir(parents=True)
    (a / "Rel" / "Empty").mkdir()
    (a / "Rel" / "ep.mkv").write_bytes(b"v")
    (a / "Rel" / "Subs" / "en.srt").write_bytes(b"s")
    downloaded = {"Rel/ep.mkv", "Rel/Subs/en.srt"}
    r = publish_item.inline(a / "Rel", str(b), downloaded=downloaded, **drive)
    assert r.success, r.error
    assert r.published_path == str(b / "Rel")
    assert (b / "Rel" / "ep.mkv").read_bytes() == b"v"
    assert (b / "Rel" / "Subs" / "en.srt").read_bytes() == b"s"
    assert (b / "Rel" / "Empty").is_dir()
    assert not (a / "Rel").exists()
    assert not _parts(b)


@EITHER_DRIVE
def test_archive_folder_moves_only_extracted_files(dirs, drive):
    a, b = dirs
    rel = a / "Rel"
    rel.mkdir()
    for name in ("rel.rar", "rel.r00", "rel.sfv", "rel.nfo"):  # downloaded
        (rel / name).write_bytes(b"x")
    (rel / "ep.mkv").write_bytes(b"video")  # extracted in place
    downloaded = {"Rel/rel.rar", "Rel/rel.r00", "Rel/rel.sfv", "Rel/rel.nfo"}
    r = publish_item.inline(rel, str(b), downloaded=downloaded, **drive)
    assert r.success, r.error
    assert r.published_path == str(b / "Rel")
    assert [p.name for p in (b / "Rel").iterdir()] == ["ep.mkv"]
    assert (b / "Rel" / "ep.mkv").read_bytes() == b"video"
    assert (rel / "rel.rar").exists()  # archives stay for cleanup
    assert not (rel / "ep.mkv").exists()


def test_archive_folder_without_extracted_files_fails(dirs):
    a, b = dirs
    (a / "Rel").mkdir()
    (a / "Rel" / "rel.rar").write_bytes(b"x")
    r = publish_item.inline(a / "Rel", str(b), downloaded={"Rel/rel.rar"})
    assert not r.success
    assert "No extracted files" in r.error


def test_rerun_after_publish_succeeds(dirs):
    a, b = dirs
    (a / "X.mkv").write_bytes(b"video")
    assert publish_item.inline(a / "X.mkv", str(b), downloaded={"X.mkv"}).success
    r = publish_item.inline(a / "X.mkv", str(b), downloaded={"X.mkv"})  # retry after a later crash
    assert r.success, r.error
    assert r.published_path == str(b / "X.mkv")


def test_existing_target_is_not_overwritten(dirs):
    a, b = dirs
    (a / "X.mkv").write_bytes(b"new")
    b.mkdir()
    (b / "X.mkv").write_bytes(b"old")
    r = publish_item.inline(a / "X.mkv", str(b), downloaded={"X.mkv"})
    assert not r.success
    assert "already exists" in r.error
    assert (b / "X.mkv").read_bytes() == b"old"


@pytest.mark.skipif(os.name != "nt", reason="MAX_PATH is a Windows limit")
def test_paths_past_max_path(dirs):
    a, b = dirs
    rel = a / LONG
    _x(rel).mkdir()
    _x(rel / f"{LONG}.rar").write_bytes(b"x")
    _x(rel / f"{LONG}.mkv").write_bytes(b"video")
    assert len(str(b / LONG / f"{LONG}.mkv")) > 260

    r = publish_item.inline(rel, str(b), downloaded={f"{LONG}/{LONG}.rar"})
    assert r.success, r.error
    assert r.published_path == str(b / LONG)  # plain path for the importer
    assert _x(b / LONG / f"{LONG}.mkv").read_bytes() == b"video"


@pytest.mark.parametrize("name", ["X.mkv", "Rel/ep.mkv"])
def test_cancel_removes_part_and_keeps_source(dirs, name):
    a, b = dirs
    data = bytes(publication.CHUNK + 1)  # two chunks
    video = a / name
    video.parent.mkdir(exist_ok=True)
    video.write_bytes(data)
    item = a / Path(name).parts[0]
    run = publish_item.fn(item, str(b), {name}, **OTHER_DRIVE)
    next(run)
    assert _parts(b)
    run.close()
    assert not (b / item.name).exists()
    assert not _parts(b)
    assert video.read_bytes() == data


def test_cross_drive_copy_takes_times_but_not_permissions(dirs):
    a, b = dirs
    rel = a / "Rel"
    rel.mkdir()
    video = rel / "ep.mkv"
    video.write_bytes(b"video")
    os.utime(rel, (1_000_000_000, 1_000_000_000))
    video.chmod(0o444)
    # on Windows the read-only source stays and the move reports it
    publish_item.inline(rel, str(b), downloaded={"Rel/ep.mkv"}, **OTHER_DRIVE)
    assert (b / "Rel" / "ep.mkv").stat().st_mode & 0o200
    assert (b / "Rel").stat().st_mtime == 1_000_000_000
    if video.exists():
        video.chmod(0o644)


def test_leftover_part_is_replaced(dirs):
    a, b = dirs
    b.mkdir()
    (a / "X.mkv").write_bytes(b"video")
    (b / "X.mkv.haularr.part").write_bytes(b"junk that is longer than the video")
    (a / "Rel").mkdir()
    (a / "Rel" / "ep.mkv").write_bytes(b"v")
    (b / "Rel.haularr.part" / "sub").mkdir(parents=True)
    (b / "Rel.haularr.part" / "sub" / "junk").write_bytes(b"junk")

    for item, name in (("X.mkv", "X.mkv"), ("Rel", "Rel/ep.mkv")):
        assert publish_item.inline(a / item, str(b), downloaded={name}, **OTHER_DRIVE).success
    assert (b / "X.mkv").read_bytes() == b"video"
    assert [p.name for p in (b / "Rel").iterdir()] == ["ep.mkv"]
    assert not _parts(b)


def test_target_created_during_copy_is_not_overwritten(dirs):
    a, b = dirs
    (a / "X.mkv").write_bytes(b"new")
    run = publish_item.fn(a / "X.mkv", str(b), {"X.mkv"}, **OTHER_DRIVE)
    next(run)
    (b / "X.mkv").write_bytes(b"old")
    r = drain(run)
    assert not r.success
    assert "already exists" in r.error
    assert (b / "X.mkv").read_bytes() == b"old"
    assert (a / "X.mkv").read_bytes() == b"new"
    assert not _parts(b)


def test_symlinks_are_recreated_not_followed(dirs, tmp_path):
    a, b = dirs
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_bytes(b"k")
    (a / "Rel").mkdir()
    try:
        os.symlink(outside, a / "Rel" / "link", target_is_directory=True)
    except OSError:
        pytest.skip("no permission to create symlinks")
    r = publish_item.inline(a / "Rel", str(b), downloaded=set(), **OTHER_DRIVE)
    assert r.success, r.error
    assert (b / "Rel" / "link").is_symlink()
    assert (outside / "keep").read_bytes() == b"k"


@EITHER_DRIVE
def test_progress_reaches_total(dirs, drive):
    a, b = dirs
    rel = a / "Rel"
    rel.mkdir()
    (rel / "rel.rar").write_bytes(b"archive, not moved")
    (rel / "a.mkv").write_bytes(b"0123456789")
    (rel / "b.nfo").write_bytes(b"")
    seen = list(publish_item.fn(rel, str(b), {"Rel/rel.rar"}, **drive))
    assert seen[-1] == (10, 10)
    assert seen == sorted(seen)
