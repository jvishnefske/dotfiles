"""Fuzz the hash-chained server log: LogWriter and read_log.

Oracles:
  * read_log reports what is wrong with ANY file as a list of errors and
    never raises -- it is the offline verifier's first step, and a damaged log
    is exactly what it exists to describe;
  * a clean report means one entry per line, numbered from 1;
  * whatever LogWriter accepts, read_log reads back exactly, with no errors
    (LogWriter may refuse a field with ValueError, as documented).
"""
import os
import sys
import tempfile

import _common
import atheris

_common.setup_environment()

with atheris.instrument_imports(include=["ledger", "safepath"]):
    from ledger import IRC_DIR, SERVER_LOG, LogWriter, read_log

_SHM = "/dev/shm" if os.path.isdir("/dev/shm") else None


def _raw(data: bytes) -> None:
    with tempfile.TemporaryDirectory(dir=_SHM) as run:
        os.mkdir(os.path.join(run, IRC_DIR))
        with open(os.path.join(run, IRC_DIR, SERVER_LOG), "wb") as f:
            f.write(data)
        entries, errors = read_log(run)
    assert all(isinstance(e, str) for e in errors)
    if not errors:
        assert [e.seq for e in entries] == list(range(1, len(entries) + 1))


def _round_trip(data: bytes) -> None:
    records = []
    for line in data.decode("utf-8", "replace").split("\n")[:16]:
        fields = (line.split("\x1e") + ["", "", "", ""])[:4]
        records.append(tuple(fields))
    with tempfile.TemporaryDirectory(dir=_SHM) as run:
        writer = LogWriter(os.path.join(run, IRC_DIR, SERVER_LOG))
        kept = []
        try:
            for cmd, nick, target, text in records:
                try:
                    writer.append(cmd, nick, target, text)
                except ValueError:
                    continue
                kept.append((cmd, nick, target, text))
        finally:
            writer.close()
        entries, errors = read_log(run)
    assert errors == [], (errors, kept)
    assert [(e.cmd, e.nick, e.target, e.text) for e in entries] == kept, (entries, kept)


def TestOneInput(data: bytes) -> None:
    if not data:
        return
    if data[0] & 1:
        _raw(data[1:])
    else:
        _round_trip(data[1:])


def main() -> None:
    atheris.Setup(sys.argv, TestOneInput)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
