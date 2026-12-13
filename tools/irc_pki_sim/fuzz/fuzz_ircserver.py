"""Fuzz the IRC server's command dispatch with up to three fake sessions.

Each input line is one client line; its first character picks the session
and the rest is what that client sent. Lines are cut the way the server's
reader cuts them (LF-terminated, trailing CR/LF stripped, at most MAX_LINE).

Oracles:
  * _dispatch never raises;
  * everything written to a client is CRLF-terminated with no LF inside;
  * nothing one client sends reaches ANOTHER client with a control character
    in it (no line injection into someone else's stream);
  * every channel member is a connected client;
  * the log the server wrote reads back with an intact hash chain, and once
    every session has disconnected no channel has members.
"""
import os
import sys
import tempfile

import _common
import atheris

_common.setup_environment()

with atheris.instrument_imports(include=["ircnet", "ledger", "grammar", "safepath"]):
    from ircnet import MAX_LINE, IrcServer, _Session
    from ledger import IRC_DIR, SERVER_LOG, read_log

_SHM = "/dev/shm" if os.path.isdir("/dev/shm") else None


class FakeWriter:
    def __init__(self) -> None:
        self.writes: list[bytes] = []
        self.closed = False

    def write(self, data: bytes) -> None:
        self.writes.append(data)

    def is_closing(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True


def _check_writes(writer: FakeWriter, start: int, foreign: bool) -> None:
    for data in writer.writes[start:]:
        text = data.decode("utf-8")
        assert text.endswith("\r\n") and "\n" not in text[:-1], text
        if foreign:
            assert not any(ord(c) < 0x20 for c in text[:-2]), text


def _lines(data: bytes):
    """(session index, line) pairs, cut the way the server's reader cuts them."""
    for raw in data.split(b"\n")[:64]:
        if not raw or len(raw) > MAX_LINE:
            continue
        try:
            line = raw[1:].decode("utf-8").rstrip("\r\n")
        except UnicodeDecodeError:
            continue
        if line:
            yield raw[0] % 3, line


def _step(server: IrcServer, sessions: list[_Session], who: int, line: str) -> None:
    marks = [len(s.writer.writes) for s in sessions]
    speaker = sessions[who]
    if not server._dispatch(speaker, line):
        server._disconnect(speaker)
        sessions[who] = _Session(FakeWriter())
    for index, s in enumerate(sessions):
        _check_writes(s.writer, marks[index], foreign=index != who)
    for chan, members in server.channels.items():
        assert members <= set(server.clients), (chan, members)


def TestOneInput(data: bytes) -> None:
    with tempfile.TemporaryDirectory(dir=_SHM) as run:
        server = IrcServer(os.path.join(run, IRC_DIR, SERVER_LOG))
        sessions = [_Session(FakeWriter()) for _ in range(3)]
        try:
            for who, line in _lines(data):
                _step(server, sessions, who, line)
            for s in sessions:
                server._disconnect(s)
            assert not any(server.channels.values()), server.channels
        finally:
            server.log.close()
        errors = read_log(run)[1]
        assert errors == [], errors


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
