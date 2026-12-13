"""Inputs the fuzz targets in fuzz/ found, kept as plain tests.

    python3 -m pytest -q test_fuzz_regressions.py
"""

from __future__ import annotations

import os
import tempfile
import unittest

import grammar as g
from ledger import IRC_DIR, SERVER_LOG, LogWriter, read_log


class LexerTest(unittest.TestCase):
    def test_an_overlong_word_is_refused_not_split_in_two(self):
        """A 44-letter word lexed as a 32-letter IDENT and a 12-letter IDENT with
        nothing between them; the canonical form then printed a space there and
        the first half re-lexed as HEX, so the message's own wire() did not parse."""
        text = "ca switches an token #hc because prary " + "d" * 43 + "o."
        with self.assertRaises(g.GrammarError):
            g.parse(text)

    def test_an_overlong_reference_is_refused_not_split_in_two(self):
        with self.assertRaises(g.GrammarError):
            g.parse("ca unlocks the token #" + "a" * 49 + ".")

    def test_words_and_references_at_their_limits_still_parse(self):
        m = g.parse("ca switches the token #" + "h" * 48 + " because " + "w" * 32 + ".")
        self.assertEqual(g.parse(m.wire()), m)


class CanonicalFormTest(unittest.TestCase):
    def test_a_sentence_whose_canonical_form_is_too_long_is_refused(self):
        """400 characters without the optional commas is 402 with them, and
        parse() used to accept it and hand back a Msg whose wire() it refused."""
        reason = " ".join(["w"] * 140)
        text = ("dev1 rejects a release #r for dev1 with digest " + "cd" * 32
                + " because " + reason)[:399].rstrip() + "."
        self.assertEqual(len(text), 400)
        with self.assertRaises(g.GrammarError):
            g.parse(text)


class LogReaderTest(unittest.TestCase):
    def _run(self, d: str, data: bytes) -> str:
        os.makedirs(os.path.join(d, IRC_DIR), exist_ok=True)
        with open(os.path.join(d, IRC_DIR, SERVER_LOG), "wb") as f:
            f.write(data)
        return d

    def test_a_line_that_is_not_utf8_is_an_error_not_a_crash(self):
        with tempfile.TemporaryDirectory() as d:
            entries, errors = read_log(self._run(d, b"\xff\xfe\n"))
        self.assertEqual(entries, [])
        self.assertEqual(errors, ["line 1: not UTF-8"])

    def test_a_sequence_number_that_is_not_a_number_is_an_error_not_a_crash(self):
        with tempfile.TemporaryDirectory() as d:
            entries, errors = read_log(self._run(d, b"x\tt\tc\tn\t#c\ttext\th\n"))
        self.assertEqual(entries, [])
        self.assertTrue(any("sequence number" in e for e in errors), errors)

    def test_a_stray_carriage_return_is_reported_on_its_own_line(self):
        """Text mode split the line at the CR and blamed the field count."""
        with tempfile.TemporaryDirectory() as d:
            w = LogWriter(os.path.join(d, IRC_DIR, SERVER_LOG))
            for i in range(3):
                w.append("PRIVMSG", "dev1", "#pki", f"line {i}")
            w.close()
            path = os.path.join(d, IRC_DIR, SERVER_LOG)
            with open(path, "rb") as f:
                data = f.read()
            with open(path, "wb") as f:
                f.write(data.replace(b"line 1", b"li\rne 1"))
            entries, errors = read_log(d)
        self.assertEqual(len(entries), 3)
        self.assertEqual(errors, ["line 2: hash chain broken"])


if __name__ == "__main__":
    unittest.main()
