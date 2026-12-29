"""DelugeAdapter against a mocked Deluge web JSON-RPC endpoint."""

from __future__ import annotations

import json

import httpx
import pytest
import respx
from app.adapters.sources import create_source_adapter
from app.adapters.sources import deluge as deluge_module
from app.adapters.sources.deluge import deluge_status
from app.domain.models import SourceStatus

HASH = "A" * 40
FILES = [
    {"path": "Renamed Folder/e01.mkv", "size": 10},
    {"path": "Renamed Folder/e02.mkv", "size": 20},
]


def torrent(**kw):
    return {
        "name": "Example.Show.S01",
        "label": "tv",
        "download_location": "/home/box//downloads",
        "files": FILES,
        "file_progress": [1.0, 0.5],
        "file_priorities": [4, 4],
        **kw,
    }


@pytest.fixture
def deluge():
    """Answers by JSON-RPC method; tests change ``results`` and read ``calls``."""
    results = {
        "auth.login": True,
        "web.connected": True,
        "core.get_torrents_status": {HASH: torrent()},
        "core.get_torrent_status": torrent(),
    }
    calls = []

    def answer(request):
        body = json.loads(request.content)
        method = body["method"]
        calls.append((method, body["params"]))
        error, headers = None, {}
        if method == "auth.login":
            if results[method]:
                headers["set-cookie"] = "_session_id=s; Path=/"
        elif "_session_id" not in request.headers.get("cookie", ""):
            error = {"message": "Not authenticated", "code": 1}
        elif method.startswith("core.") and not results["web.connected"]:
            error = {"message": "Unknown method", "code": 2}
        if method == "web.connect":
            results["web.connected"] = True
        result = None if error else results.get(method)
        return httpx.Response(
            200, headers=headers, json={"id": body["id"], "result": result, "error": error}
        )

    deluge_module._clients.clear()  # sessions outlive adapters
    with respx.mock:
        respx.post("https://box.example:443/deluge/json").mock(side_effect=answer)
        yield results, calls


def adapter():
    config = {"host": "box.example", "url_path": "/deluge/", "password": "pw"}
    return create_source_adapter("s", "deluge", config)


async def test_multi_file_paths_use_the_common_folder(deluge):
    item = (await adapter().list_items())[0]
    assert item.remote_id == "a" * 40
    assert item.labels == ["tv"]
    assert item.remote_base_path == "/home/box/downloads/Renamed Folder"
    files = await adapter().get_files(item.remote_id)
    assert [f.relative_path for f in files] == ["e01.mkv", "e02.mkv"]


async def test_listing_filters_by_id_and_includes_file_progress(deluge):
    _, calls = deluge
    [item] = await adapter().list_items(["a" * 40])
    assert calls[-1][1][0] == {"id": ["a" * 40]}
    assert [(f.relative_path, f.done_bytes) for f in item.files] == [
        ("e01.mkv", 10),
        ("e02.mkv", 10),
    ]


async def test_torrent_with_odd_file_data_is_still_listed(deluge):
    results, _ = deluge
    results["core.get_torrents_status"] = {HASH: torrent(file_progress=[])}
    [item] = await adapter().list_items()
    assert item.files is None


async def test_single_file_stays_in_the_download_folder(deluge):
    results, _ = deluge
    single = torrent(files=[{"path": "Example.Movie.mkv", "size": 10}])
    results["core.get_torrents_status"] = {HASH: single}
    item = (await adapter().list_items())[0]
    assert item.remote_base_path == "/home/box/downloads"


@pytest.mark.parametrize(
    "state, finished, expected",
    [
        ("Seeding", True, SourceStatus.COMPLETED),
        ("Queued", True, SourceStatus.COMPLETED),
        ("Paused", True, SourceStatus.STOPPED),
        ("Moving", True, SourceStatus.ACTIVE),
        ("Downloading", False, SourceStatus.ACTIVE),
        ("Error", False, SourceStatus.ERROR),
    ],
)
def test_status(state, finished, expected):
    assert deluge_status(state, finished) == expected


@pytest.mark.parametrize(
    "progress, priorities",
    [
        ([1.0, 0.5], [4, 4]),  # e02 half done
        ([1.0, 1.0], [4, 0]),  # e02 skipped: libtorrent can still report it done
    ],
)
async def test_manifest_has_only_complete_files(deluge, progress, priorities):
    results, _ = deluge
    results["core.get_torrent_status"] = torrent(file_progress=progress, file_priorities=priorities)
    manifest = await adapter().get_manifest("a" * 40)
    assert [f.relative_path for f in manifest] == ["e01.mkv"]


async def test_connects_web_ui_to_its_only_daemon(deluge):
    results, _ = deluge
    results["web.connected"] = False
    results["web.get_hosts"] = [["host-1", "127.0.0.1", 58846, "localclient"]]
    assert len(await adapter().list_items()) == 1


async def test_session_is_reused_between_adapters(deluge):
    _, calls = deluge
    await adapter().list_items()
    await adapter().list_items()
    assert [method for method, _ in calls].count("auth.login") == 1


async def test_wrong_password_fails_the_connection_test_despite_a_live_session(deluge):
    results, _ = deluge
    await adapter().list_items()
    results["auth.login"] = False
    r = await adapter().test_connection()
    assert r["ok"] is False
    assert "password" in r["error"]
