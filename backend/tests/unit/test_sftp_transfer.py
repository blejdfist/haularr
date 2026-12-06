"""SFTPAdapter against an in-process SSH server."""

from __future__ import annotations

import asyncio
import os
from types import SimpleNamespace

import asyncssh
import pytest
import pytest_asyncio
from app.adapters.transfers import create_transfer_adapter
from app.adapters.transfers.sftp import HostKeyChanged, SFTPAdapter
from app.domain.models import RemoteFileDTO

DATA = bytes(range(256)) * 100
FILE = RemoteFileDTO(relative_path="f.mkv", size_bytes=len(DATA))


@pytest_asyncio.fixture
async def server(tmp_path):
    (tmp_path / "dl").mkdir()
    (tmp_path / "dl" / "f.mkv").write_bytes(DATA)
    passwords = []
    client_key = asyncssh.generate_private_key("ssh-ed25519")

    class Server(asyncssh.SSHServer):
        def password_auth_supported(self):
            return True

        def validate_password(self, username, password):
            passwords.append(password)
            return password == "pw"

        def public_key_auth_supported(self):
            return True

        def validate_public_key(self, username, key):
            return key.get_fingerprint() == client_key.get_fingerprint()

    host_key = asyncssh.generate_private_key("ssh-ed25519")
    listener = await asyncssh.listen(
        "127.0.0.1",
        0,
        server_factory=Server,
        server_host_keys=[host_key],
        sftp_factory=lambda chan: asyncssh.SFTPServer(chan, chroot=os.fsencode(tmp_path)),
    )
    port = listener.sockets[0].getsockname()[1]

    def adapter(**kw):
        kw.setdefault("password", "pw")
        return SFTPAdapter("t", "127.0.0.1", port, "u", **kw)

    yield SimpleNamespace(
        adapter=adapter,
        port=port,
        fingerprint=host_key.get_fingerprint(),
        client_key=client_key.export_private_key("openssh").decode(),
        passwords=passwords,
    )
    listener.close()
    await listener.wait_closed()


async def run(task, *args, **kw):
    # a thread, so the server keeps running on the test's loop
    return await asyncio.to_thread(task.inline, *args, **kw)


async def test_first_connection_learns_fingerprint(server):
    adapter = server.adapter()
    r = await run(adapter.test_connection)
    assert r["ok"] is True, r
    assert r["host_fingerprint"] == adapter.host_fingerprint == server.fingerprint


async def test_changed_fingerprint_fails_before_login(server):
    r = await run(server.adapter(host_fingerprint="SHA256:old").test_connection)
    assert r["ok"] is False
    assert r["host_fingerprint"] == server.fingerprint
    assert server.fingerprint in r["error"]
    assert server.passwords == []


async def test_changed_fingerprint_raises_its_own_error(server):
    adapter = server.adapter(host_fingerprint="SHA256:old")
    with pytest.raises(HostKeyChanged, match="Test connection"):
        await run(adapter.inspect, SimpleNamespace(remote_base_path="/dl"), [FILE])


async def test_key_login(server):
    config = {
        "host": "127.0.0.1",
        "port": server.port,
        "username": "u",
        "private_key": server.client_key,
    }
    r = await run(create_transfer_adapter("t", "sftp", config).test_connection)
    assert r["ok"] is True, r


async def test_download_resumes_from_part_file(server, tmp_path):
    part = tmp_path / "f.part"
    part.write_bytes(DATA[:1000])
    adapter = server.adapter()
    r = await run(adapter.transfer_file, FILE, "/dl", str(part), resume_offset=1000)
    await asyncio.to_thread(adapter.close)
    assert r.success is True, r.error
    assert r.bytes_transferred == len(DATA) - 1000
    assert part.read_bytes() == DATA


async def test_files_share_one_connection(server, tmp_path):
    adapter = server.adapter()
    results = [
        await run(adapter.transfer_file, FILE, "/dl", str(tmp_path / f"{i}.part")) for i in range(3)
    ]
    await asyncio.to_thread(adapter.close)
    assert all(r.success for r in results)
    assert server.passwords == ["pw"]


async def test_inspect_lists_only_present_files(server):
    missing = RemoteFileDTO(relative_path="gone.mkv", size_bytes=1)
    item = SimpleNamespace(remote_base_path="/dl")
    manifest = await run(server.adapter().inspect, item, [FILE, missing])
    assert [f.relative_path for f in manifest.files] == ["f.mkv"]
