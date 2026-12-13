"""Fuzz the ceremony ledger with correctly signed, fuzzer-chosen sentences.

Random text never gets past the signature check, so the input instead picks
(actor, action, reference, clause values, flags) from small pools and the
harness builds and signs the sentence with the test suite's software-key
Fixture. Flags spoof the nick, sign with the wrong key, or bend the text out
of canonical form. A first byte picks how far the ceremony has got before the
fuzzed sentences start (fresh, token unlocked, security manager enrolled,
developers enrolled), replayed from a history recorded once at start-up.

Oracles:
  * apply never raises and always returns one of the four verdicts;
  * a sentence that is not accepted changes no ledger state;
  * replaying the same (nick, text) sequence into a fresh ledger gives the
    same verdicts -- the offline verifier's whole claim is that it is an exact
    re-execution.
"""
import dataclasses
import sys

import _common
import atheris

_common.setup_environment()

with atheris.instrument_imports(include=["ledger", "grammar"]):
    import grammar as g
    from ledger import ACCEPTED, INVALID, REJECTED, VIOLATION, Ledger
    from pkicrypto import compress, message_digest, sha256, software_signer
    from test_irc_pki_sim import Fixture

STATUSES = {ACCEPTED, REJECTED, VIOLATION, INVALID}
FIX = Fixture()


def _record(fix: Fixture) -> list[list[tuple[str, str]]]:
    """Histories for each starting point, recorded from one ceremony."""
    marks = [0]
    fix.unlock()
    marks.append(len(fix.ledger.history))
    fix.enroll_secmgr()
    marks.append(len(fix.ledger.history))
    for dev in fix.cast.developers:
        fix.enroll_dev(dev)
    fix.say(fix.cast.releasebot, "submits", "release", "rel-1", version="1.0.0",
            digest="ab" * 32)
    marks.append(len(fix.ledger.history))
    lines = [(nick, text) for nick, text, _ in fix.ledger.history]
    return [lines[:m] for m in marks]


PREFIXES = _record(FIX)
NAMES = sorted(FIX.roles)
ACTIONS = sorted(g.SCHEMA)
REFS = ("u1", "r-sm", "r-dev1", "r-dev2", "rv-1", "rel-1", "hsm-2", "root", "x-9")
POOLS = {
    g.FOR: NAMES + ["nobody"],
    g.SERIAL: [str(n) for n in range(1, 14)],
    g.VERSION: ["1.0.0", "1.1.0"],
    g.KEY: [compress(FIX.keys[n].public_key()) for n in NAMES] + ["02" + "11" * 32],
    g.DIGEST: sorted({sha256(der).hex() for der in FIX.files.values()}
                     | {sha256(FIX.root_der).hex(), "ab" * 32, "cd" * 32}),
    g.SECRET: ["33" * 33],
    g.BECAUSE: ["lost laptop", "x"],
}


def _ledger() -> Ledger:
    return Ledger(FIX.policy, FIX.roster, FIX.root_der, FIX.files.get)


def _state(ledger: Ledger) -> str:
    return repr((
        {s: (c.name, c.role, c.revoked) for s, c in sorted(ledger.certs.items())},
        sorted(ledger.latest.items()),
        sorted((k, dataclasses.astuple(r)) for k, r in ledger.requests.items()),
        sorted((k, v["key"], tuple(v["from"])) for k, v in ledger.share_reqs.items()),
        sorted((k, dataclasses.astuple(r)) for k, r in ledger.releases.items()),
        sorted(ledger.revoked), ledger.crl_number, ledger.unlocked, ledger.unlock_ref,
        tuple(ledger.switches), ledger.next_serial,
    ))


def _sentence(record: bytes) -> tuple[str, str]:
    actor = NAMES[record[0] % len(NAMES)]
    verb, noun = ACTIONS[record[1] % len(ACTIONS)]
    ref = REFS[record[2] % len(REFS)]
    required, optional = g.SCHEMA[(verb, noun)]
    choice, flags = record[3], record[4]
    clauses = {}
    for index, key in enumerate(sorted(required | (optional if flags & 8 else set()))):
        pool = POOLS[key]
        clauses["for_" if key == g.FOR else key] = pool[(choice + 7 * index) % len(pool)]
    m = g.make(actor, verb, noun, ref, **clauses)
    signer = FIX.keys[NAMES[record[5] % len(NAMES)] if flags & 1 else actor]
    sig = software_signer(signer)(message_digest(FIX.policy.channel, m.body()))
    text = m.with_sig(sig.hex()).wire()
    if flags & 2:
        text = text.replace(", ", " ", 1)
    nick = NAMES[record[5] % len(NAMES)] if flags & 4 else actor
    return nick, text


def test_one_input(data: bytes) -> None:
    if not data:
        return
    lines = list(PREFIXES[data[0] % len(PREFIXES)])
    rest = data[1:]
    for at in range(0, min(len(rest), 6 * 12) - 5, 6):
        lines.append(_sentence(rest[at:at + 6]))
    first = _ledger()
    verdicts = []
    for nick, text in lines:
        before = _state(first)
        v = first.apply(nick, text)
        assert v.status in STATUSES, v
        if v.status != ACCEPTED:
            assert _state(first) == before, (nick, text, v)
        verdicts.append((v.status, v.reason))
    second = _ledger()
    assert [(v.status, v.reason) for v in (second.apply(n, t) for n, t in lines)] == verdicts


def main() -> None:
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
