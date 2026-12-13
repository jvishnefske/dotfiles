"""Ceremony policy as a deterministic state machine, plus the hash-chained log.

The *same* ``Ledger`` runs in three places:

* inside each actor, which only acts when its own ledger says the policy is
  satisfied (the CA issues, the release bot publishes);
* in the live auditor that the orchestrator uses to wait for progress;
* in the offline verifier, replaying the server log from line one.

Because the server relays every line to every client in log order (including
an echo to the sender), all three see the same sequence and reach the same
state. The verifier is therefore an exact re-execution, not a heuristic.

Verdicts
--------
accepted   the sentence is valid and changed state
rejected   well formed and correctly signed, but not allowed (e.g. a revoked
           developer approving a release); recorded, ignored, not an error
violation  an *authority* (CA or release bot) did something the policy did
           not allow; this is a log error
invalid    does not parse, is not canonical, is unsigned, the nick does not
           match the speaker, or the signature is wrong; this is a log error
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from dataclasses import dataclass, field
from typing import Callable

from cryptography import x509

import grammar as g
from safepath import inside
from pkicrypto import (cert_cn_ou, compress, decompress, message_digest, sha256,
                       verify_issued_by, verify_raw)

#: Verdict statuses. ``accepted``/``rejected`` are normal ceremony outcomes;
#: ``violation``/``invalid`` make the log itself an error (see the module docstring).
ACCEPTED, REJECTED, VIOLATION, INVALID = "accepted", "rejected", "violation", "invalid"

ROLE_CA, ROLE_CUSTODIAN, ROLE_SECMGR = "ca", "custodian", "secmgr"
ROLE_DEVELOPER, ROLE_SERVICE = "developer", "service"
ROLES = (ROLE_CA, ROLE_CUSTODIAN, ROLE_SECMGR, ROLE_DEVELOPER, ROLE_SERVICE)

#: Roles that enrol over IRC, may be revoked over IRC, and may veto a release.
IRC_ENROLLED = (ROLE_DEVELOPER, ROLE_SECMGR)
#: Roles whose certificate the ceremony itself issues.
CEREMONY_ROLES = (ROLE_CA, ROLE_CUSTODIAN, ROLE_SERVICE)

#: Rejection reasons given by more than one rule. They are part of the ledger's
#: observable output (the verifier prints them), so they live here as constants
#: rather than being re-typed at each site.
REF_IN_USE = "reference already used"
ALREADY_APPROVED = "already approved"

#: Actions only an authority may take; a rejected one is a log error.
AUTHORITY = {(g.ISSUES, g.CERT), (g.ISSUES, g.REVOCATION), (g.PUBLISHES, g.CERT),
             (g.PUBLISHES, g.RELEASE), (g.UNLOCKS, g.TOKEN), (g.SWITCHES, g.TOKEN)}

#: Layout of a run directory, in one place so the writer and the readers agree.
PKI_DIR, IRC_DIR = "pki", "irc"
CERTS_DIR, CRL_DIR = "certs", "crl"
ROOT_DER, ROSTER_JSON, ROSTER_SIG = "root.der", "roster.json", "roster.sig"
SERVER_LOG, SCRIPT_JSON = "server.log", "script.json"
ROSTER_CONTEXT = b"ircpki-roster/1\n"
ROOT_REF = "root"               # the reference the CA publishes the root under
HSM_REF_PREFIX = "hsm-"         # references naming a CA HSM replica
DER_SUFFIX = ".der"

#: IRC commands as they appear in a log line's cmd field.
CMD_JOIN, CMD_PART, CMD_QUIT, CMD_PRIVMSG = "JOIN", "PART", "QUIT", "PRIVMSG"


@dataclass(frozen=True)
class Policy:
    m: int = 3                 # custodian shares needed to unlock the CA token
    n: int = 3                 # custodians holding shares
    sm_approvals: int = 2      # custodian approvals for a security-manager cert or revocation
    release_m: int = 3         # developer approvals for a release
    channel: str = "#pki"

    def __post_init__(self) -> None:
        if not (1 <= self.m <= self.n):
            raise ValueError("need 1 <= m <= n")
        if not (1 <= self.sm_approvals <= self.n):
            raise ValueError("security-manager approvals must be between 1 and n")


@dataclass
class Verdict:
    status: str
    reason: str = ""
    msg: g.Msg | None = None

    @property
    def ok(self) -> bool:
        return self.status == ACCEPTED

    @property
    def is_error(self) -> bool:
        return self.status in (VIOLATION, INVALID)


@dataclass
class CertRec:
    serial: int
    name: str
    role: str
    pub: object
    der: bytes
    revoked: bool = False


@dataclass
class Request:
    kind: str                 # "cert" | "revocation"
    requester: str
    subject: str
    key: str = ""             # requested public key (cert)
    serial: int = 0           # serial to revoke (revocation)
    approvals: list[str] = field(default_factory=list)
    vetoed: bool = False
    done: bool = False


@dataclass
class Release:
    version: str
    digest: str
    submitter: str
    dev_approvals: list[str] = field(default_factory=list)
    sm_approvals: list[str] = field(default_factory=list)
    vetoes: list[str] = field(default_factory=list)
    published: bool = False


Loader = Callable[[str], "bytes | None"]


def cert_rel(serial: int | str) -> str:
    """Path of an issued certificate, relative to the pki directory."""
    return f"{CERTS_DIR}/{serial}{DER_SUFFIX}"


def crl_rel(ref: str) -> str:
    """Path of the CRL issued under ``ref``, relative to the pki directory."""
    return f"{CRL_DIR}/{ref}{DER_SUFFIX}"


class Ledger:
    def __init__(self, policy: Policy, roster: dict, root_der: bytes, load: Loader):
        self.policy = policy
        self.roles: dict[str, str] = dict(roster["roles"])
        self.load = load
        self.root_der = root_der
        self.root = x509.load_der_x509_certificate(root_der)
        if not verify_issued_by(self.root, self.root):
            raise ValueError("root certificate is not self-signed")
        self.certs: dict[int, CertRec] = {}
        self.latest: dict[str, int] = {}      # name -> newest serial (may be revoked)
        self.requests: dict[str, Request] = {}
        self.share_reqs: dict[str, dict] = {}
        self.releases: dict[str, Release] = {}
        self.revoked: dict[int, dt.datetime] = {}
        self.crl_number = 0
        self.unlocked = False
        self.unlock_ref = ""
        self.switches: list[str] = []
        self.next_serial = 2
        self.history: list[tuple[str, str, Verdict]] = []
        for name, serial in roster["ceremony_serials"].items():
            der = load(cert_rel(serial))
            if der is None:
                raise ValueError(f"ceremony cert {serial} for {name} missing")
            self._add_cert(int(serial), name, der, ceremony=True)

    # ---------------------------------------------------------------- helpers
    def _add_cert(self, serial: int, name: str, der: bytes, ceremony: bool = False) -> str | None:
        cert = x509.load_der_x509_certificate(der)
        if cert.serial_number != serial:
            return "serial in certificate does not match"
        if not verify_issued_by(cert, self.root):
            return "certificate is not signed by the root"
        cn, ou = cert_cn_ou(cert)
        if cn != name or ou != self.roles.get(name):
            return f"certificate names {cn}/{ou}, expected {name}/{self.roles.get(name)}"
        if serial in self.certs:
            return "serial already used"
        bc = cert.extensions.get_extension_for_class(x509.BasicConstraints).value
        if bc.ca:
            return "leaf certificate must not be a CA"
        self.certs[serial] = CertRec(serial, name, ou, cert.public_key(), der)
        self.latest[name] = serial
        self.next_serial = max(self.next_serial, serial + 1)
        if ceremony and self.roles.get(name) not in CEREMONY_ROLES:
            raise ValueError("only ca, custodian and service certs come from the ceremony")
        return None

    def active(self, name: str) -> CertRec | None:
        s = self.latest.get(name)
        if s is None:
            return None
        rec = self.certs[s]
        return None if rec.revoked else rec

    def role(self, name: str) -> str | None:
        return self.roles.get(name)

    def active_with_role(self, names: list[str], role: str) -> list[str]:
        """The distinct names in ``names`` that hold ``role`` with a live cert."""
        out = []
        for n in names:
            if n not in out and self.role(n) == role and self.active(n):
                out.append(n)
        return out

    def _quorum_met(self, subject: str, approvals: list[str]) -> bool:
        """A security manager needs sm_approvals custodians; anyone else one
        security manager."""
        if self.role(subject) == ROLE_SECMGR:
            return len(self.active_with_role(approvals, ROLE_CUSTODIAN)) >= self.policy.sm_approvals
        return len(self.active_with_role(approvals, ROLE_SECMGR)) >= 1

    # ------------------------------------------------------------ readiness
    def cert_ready(self, ref: str) -> bool:
        r = self.requests.get(ref)
        if not r or r.kind != g.CERT or r.done or r.vetoed or not self.unlocked:
            return False
        if self.active(r.subject):
            return False
        return self._quorum_met(r.subject, r.approvals)

    def revocation_ready(self, ref: str) -> bool:
        r = self.requests.get(ref)
        if not r or r.kind != g.REVOCATION or r.done or not self.unlocked:
            return False
        tgt = self.active(r.subject)
        if not tgt or tgt.serial != r.serial:
            return False
        # A developer revocation rests on the requesting security manager alone.
        approvals = r.approvals if self.role(r.subject) == ROLE_SECMGR else [r.requester]
        return self._quorum_met(r.subject, approvals)

    def release_ready(self, ref: str) -> bool:
        rel = self.releases.get(ref)
        if not rel or rel.published or rel.vetoes:
            return False
        return (len(self.active_with_role(rel.dev_approvals, ROLE_DEVELOPER)) >= self.policy.release_m
                and len(self.active_with_role(rel.sm_approvals, ROLE_SECMGR)) >= 1)

    def pending(self) -> list[str]:
        return [ref for ref in self.requests
                if self.cert_ready(ref) or self.revocation_ready(ref)]

    # ----------------------------------------------------------------- apply
    def apply(self, nick: str, text: str) -> Verdict:
        v = self._apply(nick, text)
        # An authority that was merely "not allowed" is a breach, not a no-op.
        if v.msg is not None and v.status == REJECTED and (v.msg.verb, v.msg.noun) in AUTHORITY:
            v.status = VIOLATION
        self.history.append((nick, text, v))
        return v

    def _well_formed(self, nick: str, text: str) -> tuple[g.Msg | None, Verdict | None]:
        """Grammar, canonical form, nick binding, schema, signature presence and
        roster membership. Returns (message, failure) with exactly one failure."""
        try:
            m = g.parse(text)
        except g.GrammarError as e:
            return None, Verdict(INVALID, f"grammar: {e}")
        if m.wire() != text:
            return m, Verdict(INVALID, "not in canonical form", m)
        if nick != m.actor:
            return m, Verdict(INVALID, f"spoken by {nick} but claims to be {m.actor}", m)
        err = g.check_schema(m)
        if err:
            return m, Verdict(INVALID, err, m)
        if not m.sig or len(m.sig) != g.SIG_HEX_LEN:
            return m, Verdict(INVALID, "missing or malformed signature", m)
        if self.role(m.actor) is None:
            return m, Verdict(INVALID, f"{m.actor} is not on the roster", m)
        return m, None

    def _signing_key(self, m: g.Msg) -> tuple[object | None, Verdict | None]:
        """The key the sentence must verify against. An enrolment request is
        signed by the very key it carries; everything else by the actor's cert."""
        if self._is_enrolment(m):
            try:
                return decompress(m.get(g.KEY)), None
            except ValueError:
                return None, Verdict(INVALID, "key is not a P-256 point", m)
        s = self.latest.get(m.actor)
        if s is None:
            return None, Verdict(INVALID, f"{m.actor} has no certificate to sign with", m)
        return self.certs[s].pub, None

    @staticmethod
    def _is_enrolment(m: g.Msg) -> bool:
        return (m.verb, m.noun) == (g.REQUESTS, g.CERT)

    def _apply(self, nick: str, text: str) -> Verdict:
        m, bad = self._well_formed(nick, text)
        if bad is not None:
            return bad
        pub, bad = self._signing_key(m)
        if bad is not None:
            return bad
        digest = message_digest(self.policy.channel, m.body())
        if not verify_raw(pub, digest, bytes.fromhex(m.sig)):
            return Verdict(INVALID, "bad signature", m)
        if not self._is_enrolment(m) and not self.active(m.actor):
            return Verdict(REJECTED, f"{m.actor}'s certificate is revoked", m)
        reason = getattr(self, f"_on_{m.verb}_{m.noun}")(m)
        return Verdict(REJECTED, reason, m) if reason else Verdict(ACCEPTED, "", m)

    # ---------------------------------------------------------- certificates
    def _on_publishes_cert(self, m: g.Msg) -> str | None:
        if self.role(m.actor) != ROLE_CA or m.ref != ROOT_REF:
            return "only the ca publishes the root"
        if m.get(g.DIGEST) != sha256(self.root_der).hex():
            return "digest does not match the pinned root"
        return None

    def _on_requests_cert(self, m: g.Msg) -> str | None:
        if self.role(m.actor) not in IRC_ENROLLED:
            return "only developers and the security manager enrol over irc"
        if m.target != m.actor:
            return "a cert can only be requested for oneself"
        if m.ref in self.requests:
            return REF_IN_USE
        if self.active(m.actor):
            return "already holds an active cert"
        if any(compress(c.pub) == m.get(g.KEY) for c in self.certs.values()):
            return "key already certified"
        self.requests[m.ref] = Request(g.CERT, m.actor, m.actor, key=m.get(g.KEY))
        return None

    def _approver_role_for(self, subject: str) -> str:
        """Who may approve for ``subject``: custodians for the security
        manager, the security manager for everyone else."""
        return ROLE_CUSTODIAN if self.role(subject) == ROLE_SECMGR else ROLE_SECMGR

    def _cert_approver_ok(self, r: Request, who: str) -> bool:
        return self.role(who) == self._approver_role_for(r.subject) and who != r.subject

    def _open_request(self, ref: str, kind: str) -> Request | None:
        r = self.requests.get(ref)
        return r if r and r.kind == kind and not r.done else None

    def _on_approves_cert(self, m: g.Msg) -> str | None:
        r = self._open_request(m.ref, g.CERT)
        if not r:
            return "no open cert request with that reference"
        if r.subject != m.target:
            return "request is for someone else"
        if not self._cert_approver_ok(r, m.actor):
            return f"{m.actor} may not approve a cert for {r.subject}"
        if m.actor in r.approvals:
            return ALREADY_APPROVED
        r.approvals.append(m.actor)
        return None

    def _on_rejects_cert(self, m: g.Msg) -> str | None:
        r = self._open_request(m.ref, g.CERT)
        if not r or r.subject != m.target:
            return "no open cert request with that reference"
        if not self._cert_approver_ok(r, m.actor):
            return f"{m.actor} may not reject a cert for {r.subject}"
        r.vetoed = True
        return None

    def _on_issues_cert(self, m: g.Msg) -> str | None:
        if self.role(m.actor) != ROLE_CA:
            return "only the ca issues"
        r = self.requests.get(m.ref)
        if not r or r.kind != g.CERT or r.subject != m.target:
            return "no matching cert request"
        if not self.cert_ready(m.ref):
            return "policy not satisfied for this cert"
        serial = int(m.get(g.SERIAL))
        if serial != self.next_serial:
            return f"serial {serial} is not the next serial {self.next_serial}"
        der = self.load(cert_rel(serial))
        if der is None or sha256(der).hex() != m.get(g.DIGEST):
            return "certificate file missing or digest mismatch"
        if compress(x509.load_der_x509_certificate(der).public_key()) != r.key:
            return "certificate key is not the requested key"
        err = self._add_cert(serial, r.subject, der)
        if err:
            return err
        r.done = True
        return None

    # ----------------------------------------------------------- revocation
    def _on_requests_revocation(self, m: g.Msg) -> str | None:
        tgt = self.active(m.target)
        if not tgt or tgt.serial != int(m.get(g.SERIAL)):
            return "target has no active cert with that serial"
        if m.ref in self.requests:
            return REF_IN_USE
        trole = self.role(m.target)
        if trole not in IRC_ENROLLED:
            return f"{trole} certs are not revocable over irc"
        if self.role(m.actor) != self._approver_role_for(m.target):
            return ("only custodians revoke the security manager" if trole == ROLE_SECMGR
                    else "only the security manager revokes developers")
        self.requests[m.ref] = Request(g.REVOCATION, m.actor, m.target, serial=tgt.serial)
        return None

    def _on_approves_revocation(self, m: g.Msg) -> str | None:
        r = self._open_request(m.ref, g.REVOCATION)
        if not r:
            return "no open revocation with that reference"
        if r.subject != m.target or r.serial != int(m.get(g.SERIAL)):
            return "revocation is for a different cert"
        if self.role(m.actor) != self._approver_role_for(r.subject):
            return f"{m.actor} may not approve this revocation"
        if m.actor in r.approvals:
            return ALREADY_APPROVED
        r.approvals.append(m.actor)
        return None

    def _on_issues_revocation(self, m: g.Msg) -> str | None:
        if self.role(m.actor) != ROLE_CA:
            return "only the ca revokes"
        r = self.requests.get(m.ref)
        if not r or r.kind != g.REVOCATION or r.subject != m.target \
                or r.serial != int(m.get(g.SERIAL)):
            return "no matching revocation request"
        if not self.revocation_ready(m.ref):
            return "policy not satisfied for this revocation"
        der = self.load(crl_rel(m.ref))
        if der is None or sha256(der).hex() != m.get(g.DIGEST):
            return "crl file missing or digest mismatch"
        crl = x509.load_der_x509_crl(der)
        if not crl.is_signature_valid(self.root.public_key()):
            return "crl is not signed by the root"
        listed = {e.serial_number for e in crl}
        if listed != set(self.revoked) | {r.serial}:
            return "crl does not list exactly the revoked serials"
        num = crl.extensions.get_extension_for_class(x509.CRLNumber).value.crl_number
        if num != self.crl_number + 1:
            return "crl number is not sequential"
        self.crl_number = num
        self.revoked[r.serial] = crl.last_update_utc
        self.certs[r.serial].revoked = True
        r.done = True
        return None

    # -------------------------------------------------------- token unlock
    def _on_requests_share(self, m: g.Msg) -> str | None:
        if self.role(m.actor) != ROLE_CA:
            return "only the ca asks for shares"
        if m.ref in self.share_reqs:
            return REF_IN_USE
        self.share_reqs[m.ref] = {"key": m.get(g.KEY), "from": []}
        return None

    def _on_sends_share(self, m: g.Msg) -> str | None:
        if self.role(m.actor) != ROLE_CUSTODIAN:
            return "only custodians hold shares"
        req = self.share_reqs.get(m.ref)
        if req is None:
            return "no share request with that reference"
        if m.actor in req["from"]:
            return "share already sent"
        req["from"].append(m.actor)
        return None

    def _on_unlocks_token(self, m: g.Msg) -> str | None:
        if self.role(m.actor) != ROLE_CA:
            return "only the ca unlocks"
        req = self.share_reqs.get(m.ref)
        if req is None:
            return "no share request with that reference"
        got = self.active_with_role(req["from"], ROLE_CUSTODIAN)
        if len(got) < self.policy.m:
            return f"only {len(got)} of {self.policy.m} required shares were sent"
        self.unlocked = True
        self.unlock_ref = m.ref
        return None

    def _on_switches_token(self, m: g.Msg) -> str | None:
        if self.role(m.actor) != ROLE_CA or not m.ref.startswith(HSM_REF_PREFIX):
            return "only the ca switches between its hsm replicas"
        self.switches.append(m.ref)
        return None

    # ------------------------------------------------------------ releases
    def _open_release(self, ref: str) -> Release | None:
        rel = self.releases.get(ref)
        return rel if rel and not rel.published else None

    def _on_submits_release(self, m: g.Msg) -> str | None:
        if self.role(m.actor) != ROLE_SERVICE:
            return "only the release service submits"
        if m.ref in self.releases:
            return REF_IN_USE
        self.releases[m.ref] = Release(m.get(g.VERSION), m.get(g.DIGEST), m.actor)
        return None

    def _on_approves_release(self, m: g.Msg) -> str | None:
        rel = self._open_release(m.ref)
        if not rel:
            return "no open release with that reference"
        if m.get(g.DIGEST) != rel.digest:
            return "approval is for a different digest"
        role = self.role(m.actor)
        bucket = {ROLE_DEVELOPER: rel.dev_approvals,
                  ROLE_SECMGR: rel.sm_approvals}.get(role)
        if bucket is None:
            return f"{role} may not approve releases"
        if m.actor in bucket:
            return ALREADY_APPROVED
        bucket.append(m.actor)
        return None

    def _on_rejects_release(self, m: g.Msg) -> str | None:
        rel = self._open_release(m.ref)
        if not rel:
            return "no open release with that reference"
        if self.role(m.actor) not in IRC_ENROLLED:
            return "only developers and the security manager can veto"
        rel.vetoes.append(m.actor)
        return None

    def _on_publishes_release(self, m: g.Msg) -> str | None:
        if self.role(m.actor) != ROLE_SERVICE:
            return "only the release service publishes"
        rel = self.releases.get(m.ref)
        if not rel or rel.version != m.get(g.VERSION) or rel.digest != m.get(g.DIGEST):
            return "no matching release"
        if not self.release_ready(m.ref):
            return "release quorum not met"
        rel.published = True
        return None

    # ------------------------------------------------------------- summary
    def summary(self) -> dict:
        return {
            "unlocked": self.unlocked,
            "certs": {s: {"name": c.name, "role": c.role, "revoked": c.revoked}
                      for s, c in sorted(self.certs.items())},
            "revoked_serials": sorted(self.revoked),
            "crl_number": self.crl_number,
            "hsm_switches": self.switches,
            "releases": {k: {"version": r.version, "digest": r.digest, "published": r.published,
                             "dev_approvals": r.dev_approvals, "sm_approvals": r.sm_approvals,
                             "vetoes": r.vetoes}
                         for k, r in self.releases.items()},
        }


# =========================================================== hash-chained log

GENESIS = hashlib.sha256(b"ircpki-log/1").hexdigest()


def chain(prev: str, content: str) -> str:
    # Deliberately simple so a busybox shell in the QEMU guest can recompute
    # it:  printf '%s\n%s' "$prev" "$content" | sha256sum
    return hashlib.sha256(f"{prev}\n{content}".encode()).hexdigest()


class LogWriter:
    """Append-only server log. Line = seq TAB ts TAB cmd TAB nick TAB target TAB text TAB hash."""

    def __init__(self, path: str):
        self.path = path
        self.seq = 0
        self.head = GENESIS
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.f = open(path, "a", encoding="utf-8")

    def append(self, cmd: str, nick: str, target: str, text: str) -> None:
        for field_ in (cmd, nick, target, text):
            if any(ord(c) < 0x20 for c in field_):
                raise ValueError("control characters are not allowed in the log")
        self.seq += 1
        ts = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        content = "\t".join([f"{self.seq:06d}", ts, cmd, nick, target, text])
        self.head = chain(self.head, content)
        self.f.write(f"{content}\t{self.head}\n")
        self.f.flush()
        os.fsync(self.f.fileno())

    def close(self) -> None:
        self.f.close()


@dataclass
class LogEntry:
    seq: int
    ts: str
    cmd: str
    nick: str
    target: str
    text: str
    hash: str


LOG_FIELDS = 7           # seq, ts, cmd, nick, target, text, hash


def _is_seq(field_: str) -> bool:
    """A sequence number as the writer formats it: ASCII decimal digits."""
    return field_.isascii() and field_.isdigit()


def _check_line(lineno: int, parts: list[str], prev: str, last_ts: str) -> list[str]:
    """Everything that can be wrong with one already-split log line."""
    errors = []
    if parts[6] != chain(prev, "\t".join(parts[:6])):
        errors.append(f"line {lineno}: hash chain broken")
    if not _is_seq(parts[0]) or int(parts[0]) != lineno:
        errors.append(f"line {lineno}: sequence number {parts[0]!r}")
    if parts[1] < last_ts:
        errors.append(f"line {lineno}: timestamp goes backwards")
    return errors


def read_log(run_dir: str) -> tuple[list[LogEntry], list[str]]:
    """Read and chain-check <run_dir>/irc/server.log.

    A damaged log is reported, never raised: the verifier exists to say what is
    wrong with a log, so a line that is not UTF-8 or whose sequence number is
    not a number is an error in the list, not a traceback. The file is split on
    LF alone, as the writer writes it; text mode would also split on a stray CR
    and report the damage as the wrong thing.
    """
    entries: list[LogEntry] = []
    errors: list[str] = []
    prev, last_ts = GENESIS, ""
    with open(inside(run_dir, IRC_DIR, SERVER_LOG), "rb") as f:
        for lineno, raw in enumerate(f, 1):
            try:
                line = raw.decode("utf-8")
            except UnicodeDecodeError:
                errors.append(f"line {lineno}: not UTF-8")
                continue
            parts = line.rstrip("\n").split("\t")
            if len(parts) != LOG_FIELDS:
                errors.append(f"line {lineno}: expected {LOG_FIELDS} fields, got {len(parts)}")
                continue
            errors += _check_line(lineno, parts, prev, last_ts)
            prev, last_ts = parts[6], parts[1]
            if _is_seq(parts[0]):
                entries.append(LogEntry(int(parts[0]), *parts[1:]))
    return entries, errors


def load_roster(pki_dir: str, root_pub) -> dict:
    """roster.json is signed by the root key at the ceremony (roster.sig)."""
    with open(inside(pki_dir, ROSTER_JSON), "rb") as f:
        raw = f.read()
    with open(inside(pki_dir, ROSTER_SIG)) as f:
        sig = bytes.fromhex(f.read().strip())
    if not verify_raw(root_pub, sha256(ROSTER_CONTEXT + raw), sig):
        raise ValueError("roster signature does not verify against the root")
    return json.loads(raw)


def file_loader(pki_dir: str) -> Loader:
    def load(rel: str) -> bytes | None:
        try:
            p = inside(pki_dir, rel)
        except ValueError:
            return None
        try:
            with open(p, "rb") as f:
                return f.read()
        except FileNotFoundError:
            return None
    return load
