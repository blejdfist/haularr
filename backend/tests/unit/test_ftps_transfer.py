"""FTPSAdapter.transfer_file error and resume handling."""

from __future__ import annotations

import ssl

from app.adapters.transfers.ftps import FTPSAdapter
from app.domain.models import RemoteFileDTO

DATA = b"0123456789"
FILE = RemoteFileDTO(relative_path="f.mkv", size_bytes=len(DATA))


class FakeConn:
    def __init__(self, data):
        self.blocks = [data]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        pass

    def recv(self, n):
        return self.blocks.pop() if self.blocks else b""


class FakeFTP:
    def voidcmd(self, cmd):
        pass

    def transfercmd(self, cmd, rest=None):
        return FakeConn(DATA)

    def voidresp(self):
        pass

    def getwelcome(self):
        return "220 welcome"

    def quit(self):
        pass

    def close(self):
        pass


def _adapter(connect):
    """An adapter that gets its connection from `connect` instead of a server."""

    class Adapter(FTPSAdapter):
        def _connect(self):
            return connect()

    return Adapter(transfer_id="t", host="seedbox")


def _transfer(connect, part, resume_offset=0):
    return _adapter(connect).transfer_file.inline(
        FILE, "/remote", str(part), resume_offset=resume_offset
    )


def test_connect_error_returns_failed_result(tmp_path):
    def boom():
        raise ssl.SSLCertVerificationError("CERTIFICATE_VERIFY_FAILED")

    r = _transfer(boom, tmp_path / "f.part")
    assert r.success is False
    assert "CERTIFICATE_VERIFY_FAILED" in r.error


def test_fresh_transfer(tmp_path):
    part = tmp_path / "f.part"
    r = _transfer(FakeFTP, part)
    assert r.success is True
    assert r.bytes_transferred == len(DATA)
    assert part.read_bytes() == DATA


def test_resume_mismatch_restarts_from_zero(tmp_path):
    part = tmp_path / "f.part"
    part.write_bytes(b"xx")  # local size 2 != resume offset 5
    r = _transfer(FakeFTP, part, resume_offset=5)
    assert r.success is True
    assert r.resumed_from == 0
    assert r.bytes_transferred == len(DATA)
    assert part.read_bytes() == DATA


def test_resume_appends_from_offset(tmp_path):
    part = tmp_path / "f.part"
    part.write_bytes(DATA[:5])
    rests = []

    class ResumeFTP(FakeFTP):
        def transfercmd(self, cmd, rest=None):
            rests.append(rest)
            return FakeConn(DATA[5:])

    r = _transfer(ResumeFTP, part, resume_offset=5)
    assert r.success is True
    assert rests == [5]
    assert r.resumed_from == 5
    assert r.bytes_transferred == 5
    assert part.read_bytes() == DATA


def test_close_mid_file_closes_the_connection(tmp_path):
    """Pause or cancel mid-file closes the task's generator."""
    closed = []

    class ClosingFTP(FakeFTP):
        def close(self):
            closed.append(True)

    adapter = _adapter(ClosingFTP)
    run = adapter.transfer_file.fn(FILE, "/remote", str(tmp_path / "f.part"))
    assert next(run) == (len(DATA), len(DATA))
    run.close()
    assert closed == [True]


def test_failed_quit_still_closes_the_socket():
    closed = []

    class DeadFTP(FakeFTP):
        def quit(self):
            raise EOFError

        def close(self):
            closed.append(True)

    assert _adapter(DeadFTP).test_connection.inline()["ok"]
    assert closed == [True]


def test_connection_is_kept_for_the_next_file(tmp_path):
    connects = []

    def connect():
        connects.append(1)
        return FakeFTP()

    adapter = _adapter(connect)
    for name in ("a", "b"):
        adapter.transfer_file.inline(FILE, "/remote", str(tmp_path / f"{name}.part"))
    assert len(connects) == 1
