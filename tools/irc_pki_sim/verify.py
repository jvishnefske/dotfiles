"""Offline verifier for a finished run directory.

Checks, independently of any running process:

1. the server log's hash chain, sequence numbers and timestamps;
2. the root certificate against a pinned SHA-256 fingerprint;
3. the roster signature (made by the root key at the ceremony);
4. a full replay of every #pki sentence through the policy ledger
   (grammar, canonical form, nick binding, signature, policy);
5. that every certificate and CRL file on disk is accounted for by the log;
6. conformance of the log to the key-signing script.
"""

from __future__ import annotations

import json
import os

from cryptography import x509

import grammar as g
import safepath
from safepath import inside
from ledger import (CERTS_DIR, CMD_PRIVMSG, CRL_DIR, DER_SUFFIX, PKI_DIR, REJECTED, ROOT_DER,
                    SCRIPT_JSON, Ledger, LogEntry, Policy, file_loader, load_roster, read_log)
from pkicrypto import sha256
from scenario import Cast, check_conformance

MAX_QUOTED_TEXT = 80      # characters of an offending sentence to echo in an error


def _replay(ledger: Ledger, entries: list[LogEntry],
            policy: Policy) -> tuple[list[str], list[str]]:
    """Re-execute every channel sentence through the policy ledger. Returns
    (harmlessly rejected, log errors)."""
    rejected: list[str] = []
    errors: list[str] = []
    for e in entries:
        if e.cmd != CMD_PRIVMSG:
            continue
        if e.target != policy.channel:
            errors.append(f"line {e.seq}: traffic on unexpected channel {e.target}")
            continue
        v = ledger.apply(e.nick, e.text)
        if v.is_error:
            errors.append(f"line {e.seq}: {v.status}: {v.reason}: {e.text[:MAX_QUOTED_TEXT]}")
        elif v.status == REJECTED:
            rejected.append(f"line {e.seq}: {e.nick}: {v.reason}")
    return rejected, errors


def _unaccounted(names: list[str], known: set[str], label: str, key=lambda fn: fn) -> list[str]:
    """Names the log never issued, reported against ``label``."""
    return [f"{label}/{fn} was never issued in the log"
            for fn in names if key(fn) not in known]


def _check_artifacts(ledger: Ledger, pki: str) -> list[str]:
    """Every certificate and CRL on disk must correspond to a log entry.
    A missing certs/ directory is itself a broken run, so listing it raises."""
    certs = {f"{s}{DER_SUFFIX}" for s in ledger.certs}
    errors = _unaccounted(sorted(os.listdir(inside(pki, CERTS_DIR))), certs,
                          f"{PKI_DIR}/{CERTS_DIR}")
    # No revocation in the script means no crl/ directory at all.
    crl_dir = inside(pki, CRL_DIR)
    if os.path.isdir(crl_dir):
        issued = {v.msg.ref for _, _, v in ledger.history
                  if v.ok and (v.msg.verb, v.msg.noun) == (g.ISSUES, g.REVOCATION)}
        errors += _unaccounted(sorted(os.listdir(crl_dir)), issued, f"{PKI_DIR}/{CRL_DIR}",
                               key=lambda fn: fn.removesuffix(DER_SUFFIX))
    return errors


def _check_script(run_dir: str, ledger: Ledger, cast: Cast,
                  policy: Policy) -> tuple[list[dict], list[str]]:
    """The log must conform to the key-signing script it was run from."""
    path = inside(run_dir, SCRIPT_JSON)
    if not os.path.exists(path):
        return [], [f"{SCRIPT_JSON} missing; cannot check conformance"]
    with open(path) as f:
        script = json.load(f)
    return script, [f"script: {e}"
                    for e in check_conformance(ledger.history, script, cast, policy)]


def _load_ceremony(pki: str, root_der: bytes) -> tuple[Policy, Cast, Ledger]:
    """Policy, cast and a fresh ledger, all taken from the signed roster."""
    root = x509.load_der_x509_certificate(root_der)
    roster = load_roster(pki, root.public_key())
    policy = Policy(**roster["policy"])
    cast = Cast(**{k: tuple(v) if isinstance(v, list) else v
                   for k, v in roster["cast"].items()})
    return policy, cast, Ledger(policy, roster, root_der, file_loader(pki))


def verify_run(run_dir: str, root_fp: str | None = None) -> dict:
    run_dir = safepath.run_dir(run_dir)
    pki = inside(run_dir, PKI_DIR)
    entries, chain_errors = read_log(run_dir)
    errors = [f"log: {e}" for e in chain_errors]

    with open(inside(pki, ROOT_DER), "rb") as f:
        root_der = f.read()
    fp = sha256(root_der).hex()
    if root_fp and fp != root_fp.lower():
        errors.append(f"root fingerprint {fp} does not match the pinned {root_fp}")

    policy, cast, ledger = _load_ceremony(pki, root_der)
    rejected, replay_errors = _replay(ledger, entries, policy)
    errors += replay_errors
    errors += _check_artifacts(ledger, pki)
    script, script_errors = _check_script(run_dir, ledger, cast, policy)
    errors += script_errors

    return {
        "ok": not errors,
        "errors": errors,
        "rejected_but_expected_to_be_harmless": rejected,
        "root_sha256": fp,
        "log_lines": len(entries),
        "log_head": entries[-1].hash if entries else None,
        "sentences": sum(1 for e in entries if e.cmd == CMD_PRIVMSG),
        "script_steps": len(script),
        "state": ledger.summary(),
    }
