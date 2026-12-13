# Fuzzing irc_pki_sim

Coverage-guided fuzzing with [atheris](https://github.com/google/atheris) (libFuzzer for Python) of the
parts of the simulator that read untrusted strings. Every target checks properties, not just "did not raise".

| Target | Entry points | Oracles |
| --- | --- | --- |
| `grammar` | `grammar.tokenize`, `grammar.parse`, `check_schema` | only `GrammarError`; tokens sit at their positions without overlap; `parse(m.wire()) == m` and `wire()` is a fixed point, so the ledger's canonical-form test means something |
| `log` | `ledger.LogWriter`, `ledger.read_log` | any file gives a list of errors, never an exception; a clean report numbers entries from 1; whatever the writer accepts reads back exactly with no errors |
| `ircserver` | `IrcServer._dispatch` with three fake sessions | never raises; every line written is CRLF-terminated with no LF inside; nothing one client sends reaches another with a control character in it; channel members are connected clients; the log's hash chain is intact and channels empty out on disconnect |
| `ledger` | `Ledger.apply` with sentences signed by the test suite's `Fixture` | always one of the four verdicts; a sentence that is not accepted changes no state; replaying the same lines into a fresh ledger gives the same verdicts |

`grammar` reads the input as UTF-8 text. `log` uses the first byte to choose raw file bytes (odd) or records
for the writer (even, one per line, fields separated by `0x1e`). `ircserver` takes one client line per input
line, the first byte choosing the session. `ledger` takes a starting point byte, then 6-byte records
(actor, action, reference, clause choice, flags, other party).

## Run locally

From `tools/irc_pki_sim`:

```sh
python -m venv .venv && .venv/bin/pip install -r requirements.txt atheris==3.1.0   # Python 3.11-3.13
mkdir -p fuzz/work/grammar
.venv/bin/python fuzz/fuzz_grammar.py -max_total_time=60 fuzz/work/grammar fuzz/corpus/grammar
```

The first directory collects new inputs (git-ignored); `fuzz/corpus/<target>/` holds the checked-in seeds
and is only read. Reproduce a crash with `.venv/bin/python fuzz/fuzz_<target>.py <crash-file>`. What the
targets found is kept in `test_fuzz_regressions.py`.

## CI

`.github/workflows/fuzz.yml` runs every target for 60 s on pull requests and pushes to `main`, for 10 minutes
on the daily schedule, and for a chosen number of seconds via `workflow_dispatch`. The generated corpus is
carried between runs with `actions/cache`; crashing inputs are uploaded as artifacts.
`.github/workflows/irc-pki-sim.yml` runs the simulator's test suite, with SoftHSM2 installed so the
end-to-end ceremonies run rather than skip.
