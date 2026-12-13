"""Fuzz the ceremony sentence grammar.

Oracles:
  * tokenize and parse raise only GrammarError;
  * tokens sit at their positions and never overlap;
  * a parsed message is canonical-stable: its wire() parses back to the same
    Msg and is its own canonical form, so the ledger's "is this canonical"
    test (m.wire() == text) is meaningful;
  * check_schema answers with None or a reason, never an exception.
"""
import sys

import _common
import atheris

_common.setup_environment()

with atheris.instrument_imports(include=["grammar"]):
    import grammar as g


def test_one_input(data: bytes) -> None:
    text = data.decode("utf-8", "replace")
    try:
        tokens = g.tokenize(text)
    except g.GrammarError:
        tokens = None
    if tokens is not None:
        end = 0
        for tok in tokens[:-1]:
            assert tok.pos >= end and text.startswith(tok.value, tok.pos), (tok, text)
            end = tok.pos + len(tok.value)
        assert tokens[-1].kind == g.EOF and tokens[-1].pos == len(text)
    try:
        m = g.parse(text)
    except g.GrammarError:
        return
    wire = m.wire()
    again = g.parse(wire)
    assert again == m, (text, wire, again)
    assert again.wire() == wire
    reason = g.check_schema(m)
    assert reason is None or isinstance(reason, str)


def main() -> None:
    atheris.Setup(sys.argv, test_one_input)
    atheris.Fuzz()


if __name__ == "__main__":
    main()
