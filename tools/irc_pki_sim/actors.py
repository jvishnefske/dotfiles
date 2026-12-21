"""Actor processes and HSM replica processes.

Each actor is a separate spawned OS process with its own SoftHSM token
directory, its own vault file and its own IRC connection. The orchestrator
talks to an actor only through a control pipe carrying *intents* ("approve
request #r-dev1-1"); the actor builds, signs and sends the sentence itself, so
no other process ever holds an actor's key, PIN or passphrase.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import inspect
import json
import os
import secrets
import traceback
from multiprocessing.connection import Connection, wait
from typing import Callable

from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec

import aiofile
import grammar as g
from hsm import HsmError, Token
from ircnet import LOOPBACK, IrcClient
from ledger import (CERTS_DIR, CRL_DIR, DER_SUFFIX, HSM_REF_PREFIX, PKI_DIR, ROLE_CA,
                    ROLE_CUSTODIAN, ROLE_DEVELOPER, ROLE_SECMGR, ROLE_SERVICE, ROOT_DER,
                    ROOT_REF, Ledger, Policy, Request, Verdict, file_loader, load_roster)
from pkicrypto import (CURVE, Vault, build_cert, build_crl, compress, decompress, message_digest,
                       open_share, pin_from_secret, seal_share, sha256, shamir_combine,
                       spki_der, verify_raw)
from scenario import PENDING, PUBLISHED, VETOED

ROOT_CN, ROOT_OU = "irc-pki-root", "root"

# Replica control protocol: (op, *args) in, (reply, payload) out.
OP_PROVISION, OP_LOGIN, OP_SIGN, OP_STOP = "provision", "login", "sign", "stop"
REPLY_OK, REPLY_ERR, REPLY_SIG = "ok", "err", "sig"

# Orchestrator -> agent intents.
OP_STORE_SHARE, OP_START = "store_share", "start"
OP_REQUEST_CERT, OP_APPROVE_CERT = "request_cert", "approve_cert"
OP_REQUEST_REVOCATION, OP_APPROVE_REVOCATION = "request_revocation", "approve_revocation"
OP_REVIEW_RELEASE, OP_APPROVE_RELEASE = "review_release", "approve_release"
OP_UNLOCK, OP_LEAKCHECK = "unlock", "leakcheck"

# Agent -> orchestrator events.
EV_PUBKEY, EV_READY, EV_ERROR, EV_STOPPED = "pubkey", "ready", "error", "stopped"
EV_SHARE_STORED, EV_CERT_INSTALLED, EV_DONE = "share_stored", "cert_installed", "done"
EV_LEAKCHECK, EV_REPLICA_HEALTH, EV_REPLICA_FAILED = ("leakcheck", "replica_health",
                                                      "replica_failed")

# Reference prefixes, so a reference always says what it is about.
REF_CERT, REF_REVOCATION, REF_UNLOCK, REF_RELEASE = "r", "v", "u", "rel"

# Release-approval JSON-RPC.
M_SUBMIT, M_STATUS = "release.submit", "release.status"
M_LIST, M_EVIDENCE = "release.list", "release.evidence"
JSONRPC_VERSION = "2.0"
RPC_INTERNAL, RPC_METHOD_NOT_FOUND, RPC_INVALID_PARAMS = -32000, -32601, -32602
MAX_RPC_BODY = 65536
HTTP_HEAD_TIMEOUT = 5
RELEASES_DIR = "releases"

REPLICA_TIMEOUT = 5.0
WAIT_TIMEOUT = 20.0


# =================================================================== replicas

class _Replica:
    """One CA HSM replica: a SoftHSM token holding a copy of the root key."""

    def __init__(self, idx: int, home: str):
        self.home = home
        self.label = f"ca-replica-{idx}"
        self.token: Token | None = None

    def _provision(self, pin: str, d: int) -> tuple[str, tuple[str, bool]]:
        self.token = Token(self.home, self.label)
        self.token.initialise(pin)
        self.token.login(pin)
        pub = self.token.import_private(d)
        locked = self.token.private_is_locked_down()
        self.token.logout()
        return (REPLY_OK, (compress(pub), locked))

    def _login(self, pin: str) -> tuple[str, None]:
        self.token = self.token or Token(self.home, self.label)
        self.token.login(pin)
        return (REPLY_OK, None)

    def handle(self, op: str, args: list) -> tuple[str, object]:
        if op == OP_PROVISION:
            return self._provision(*args)
        if op == OP_LOGIN:
            return self._login(args[0])
        if op == OP_SIGN:
            return (REPLY_SIG, self.token.sign(args[0]))
        if op == OP_STOP:
            return (REPLY_OK, None)
        return (REPLY_ERR, f"unknown op {op}")


def replica_main(idx: int, home: str, ctl: Connection, ca: Connection) -> None:
    """Serve the control pipe and the CA's pipe until both close or we stop."""
    replica = _Replica(idx, home)
    conns = [ctl, ca]
    while conns:
        for c in wait(conns):
            try:
                op, *args = c.recv()
            except EOFError:
                conns.remove(c)
                continue
            try:
                reply = replica.handle(op, args)
            except Exception as e:                 # report, keep serving
                c.send((REPLY_ERR, f"{type(e).__name__}: {e}"))
                del args
                continue
            c.send(reply)
            del args, reply                        # never hold a PIN or key scalar
            if op == OP_STOP:
                return


# ===================================================================== agent

class Agent:
    def __init__(self, name: str, role: str, home: str, run_dir: str, policy: Policy,
                 ctl: Connection, replicas: list[Connection]):
        self.name, self.role, self.home, self.run_dir = name, role, home, run_dir
        self.pki = os.path.join(run_dir, PKI_DIR)
        self.policy = policy
        self.ctl = ctl
        self.replicas = replicas
        self.primary = 0
        self.dead: set[int] = set()
        self.pending_switches: list[str] = []
        # The memorised secret: generated here, never written, never sent.
        self._passphrase = bytearray(secrets.token_urlsafe(24).encode())
        os.makedirs(home, mode=0o700, exist_ok=True)
        self.vault = Vault(os.path.join(home, "vault.json"), name, self._passphrase)
        self.token: Token | None = None
        self.ledger: Ledger | None = None
        self.irc: IrcClient | None = None
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.counter = 0
        self.busy = False            # CA / release bot: one authority action in flight
        self.share_eph: dict[str, ec.EllipticCurvePrivateKey] = {}
        self.shares: dict[str, list[tuple[int, int]]] = {}
        self.unlock_ref = ""
        self.root_pub = None
        self.rpc_server = None
        self.waiters: list[tuple[Callable[[], bool], asyncio.Future]] = []

    # --------------------------------------------------------------- plumbing
    def tell(self, **event) -> None:
        self.ctl.send({"from": self.name, **event})

    async def say(self, verb: str, noun: str, ref: str, article: str = "the", **cl: str) -> None:
        m = g.make(self.name, verb, noun, ref, article, **cl)
        sig = self.token.sign(message_digest(self.policy.channel, m.body()))
        await self.irc.say(m.with_sig(sig.hex()).wire())

    def next_ref(self, prefix: str) -> str:
        self.counter += 1
        return f"{prefix}-{self.name}-{self.counter}"

    async def wait_until(self, pred) -> None:
        """Block until ``pred()`` is true, at most WAIT_TIMEOUT. No timeout
        parameter: a caller that wants a different bound wraps the call in its
        own ``asyncio.timeout``, rather than threading one through."""
        if pred():
            return
        fut = asyncio.get_running_loop().create_future()
        self.waiters.append((pred, fut))
        async with asyncio.timeout(WAIT_TIMEOUT):
            await fut

    # ------------------------------------------------------------ lifecycle
    def provision(self) -> None:
        pin = secrets.token_hex(16)
        self.token = Token(os.path.join(self.home, "hsm"), self.name)
        self.token.initialise(pin)
        self.vault.seal({"pin": pin})
        self.token.login(pin)
        del pin
        pub = self.token.generate_key()
        assert self.token.private_is_locked_down()
        self.tell(event=EV_PUBKEY, spki=spki_der(pub).hex(), key=compress(pub))

    async def run(self) -> None:
        loop = asyncio.get_running_loop()
        loop.add_reader(self.ctl.fileno(), self._ctl_ready)
        try:
            self.provision()
            if await self._until_started():
                await self._serve()
        finally:
            loop.remove_reader(self.ctl.fileno())
            self.vault.wipe()
            self.tell(event=EV_STOPPED)

    async def _until_started(self) -> bool:
        """Take shares until told to start. False means stop before starting."""
        while True:
            op = await self.inbox.get()
            if op["op"] == OP_STORE_SHARE:
                self.vault.update(share=f"{op['x']}:{op['y']}")
                self.tell(event=EV_SHARE_STORED)
            elif op["op"] == OP_START:
                await self.start(op["port"])
                return True
            elif op["op"] == OP_STOP:
                return False

    async def _serve(self) -> None:
        """Listen to the channel and carry out intents until told to stop."""
        listener = asyncio.create_task(self.listen())
        while True:
            op = await self.inbox.get()
            if op["op"] == OP_STOP:
                break
            try:
                await self.handle(op)
            except Exception as e:
                self.tell(event=EV_ERROR, op=op["op"], error=f"{type(e).__name__}: {e}",
                          trace=traceback.format_exc())
        listener.cancel()
        await self.irc.close()
        if self.rpc_server:
            self.rpc_server.close()

    def _ctl_ready(self) -> None:
        try:
            while self.ctl.poll():
                self.inbox.put_nowait(self.ctl.recv())
        except EOFError:
            self.inbox.put_nowait({"op": OP_STOP})

    async def start(self, port: int) -> None:
        root_der = await aiofile.read_bytes(os.path.join(self.pki, ROOT_DER))
        root = x509.load_der_x509_certificate(root_der)
        self.root_pub = root.public_key()
        roster = load_roster(self.pki, self.root_pub)
        self.ledger = Ledger(self.policy, roster, root_der, file_loader(self.pki))
        mine = self.ledger.active(self.name)
        if mine:
            self._install_cert(mine.serial)
        self.irc = IrcClient(self.name, self.policy.channel)
        await self.irc.connect(LOOPBACK, port)
        if self.role == ROLE_SERVICE:
            self.rpc_server = await asyncio.start_server(self._rpc_conn, LOOPBACK, 0)
            self.tell(event=EV_READY, rpc_port=self.rpc_server.sockets[0].getsockname()[1])
        else:
            self.tell(event=EV_READY)
        if self.role == ROLE_CA:
            await self.say(g.PUBLISHES, g.CERT, ROOT_REF, digest=sha256(root_der).hex())

    def _install_cert(self, serial: int) -> None:
        der = self.ledger.certs[serial].der
        cert = x509.load_der_x509_certificate(der)
        if compress(cert.public_key()) != compress(self.token.public_key()):
            raise HsmError("issued certificate does not match the key in my token")
        self.token.store_cert(der, cert.subject.public_bytes())
        self.tell(event=EV_CERT_INSTALLED, serial=serial)

    # -------------------------------------------------------------- listening
    async def listen(self) -> None:
        async for nick, text in self.irc.messages():
            v = self.ledger.apply(nick, text)
            try:
                await self.react(v)
            except Exception as e:
                self.tell(event=EV_ERROR, op="react", error=f"{type(e).__name__}: {e}",
                          trace=traceback.format_exc())
            self._wake_waiters()

    def _wake_waiters(self) -> None:
        # Rebuilt rather than mutated in place: a waiter whose predicate fires
        # is dropped, everything else (already-cancelled futures included) is
        # kept, and nothing iterates a list it is editing.
        still_waiting = []
        for pred, fut in self.waiters:
            if not fut.done() and pred():
                fut.set_result(True)
            else:
                still_waiting.append((pred, fut))
        self.waiters = still_waiting

    async def react(self, v: Verdict) -> None:
        """Every actor sees every sentence, including the echo of its own."""
        m = v.msg
        if m is None:
            return
        if m.actor == self.name and m.verb in (g.ISSUES, g.PUBLISHES, g.UNLOCKS):
            self.busy = False
        if v.ok and (m.verb, m.noun) == (g.ISSUES, g.CERT) and m.target == self.name:
            self._install_cert(int(m.get(g.SERIAL)))
        if self.role == ROLE_CUSTODIAN and v.ok and (m.verb, m.noun) == (g.REQUESTS, g.SHARE):
            await self._send_share(m)
        if self.role == ROLE_CA:
            if v.ok and (m.verb, m.noun) == (g.SENDS, g.SHARE) and m.ref in self.share_eph:
                await self._collect_share(m)
            await self._ca_work()
        if self.role == ROLE_SERVICE:
            await self._release_work()

    # ----------------------------------------------------------- intents
    async def _do_request_cert(self, _op: dict) -> None:
        await self.say(g.REQUESTS, g.CERT, self.next_ref(REF_CERT), article="a",
                       for_=self.name, key=compress(self.token.public_key()))

    async def _do_approve_cert(self, op: dict) -> None:
        r = self.ledger.requests[op["ref"]]
        await self.say(g.APPROVES, g.CERT, op["ref"], for_=r.subject)

    async def _do_request_revocation(self, op: dict) -> None:
        tgt = self.ledger.active(op["target"])
        await self.say(g.REQUESTS, g.REVOCATION, self.next_ref(REF_REVOCATION), article="a",
                       for_=op["target"], serial=str(tgt.serial),
                       because=op.get("reason", "key compromise"))

    async def _do_approve_revocation(self, op: dict) -> None:
        r = self.ledger.requests[op["ref"]]
        await self.say(g.APPROVES, g.REVOCATION, op["ref"], for_=r.subject,
                       serial=str(r.serial))

    async def _do_review_release(self, op: dict) -> None:
        """Hash the artifact myself; approve only what I can reproduce."""
        rel = self.ledger.releases[op["ref"]]
        mine = await aiofile.sha256_hex(op["artifact"])
        if mine == rel.digest:
            await self.say(g.APPROVES, g.RELEASE, op["ref"], digest=rel.digest)
        else:
            await self.say(g.REJECTS, g.RELEASE, op["ref"], digest=rel.digest,
                           because="hash mismatch")

    async def _do_approve_release(self, op: dict) -> None:
        rel = self.ledger.releases[op["ref"]]
        await self.say(g.APPROVES, g.RELEASE, op["ref"], digest=rel.digest)

    async def _do_unlock(self, _op: dict) -> None:
        eph = ec.generate_private_key(CURVE)
        ref = self.next_ref(REF_UNLOCK)
        self.share_eph[ref] = eph
        self.shares[ref] = []
        await self.say(g.REQUESTS, g.SHARE, ref, article="a",
                       key=compress(eph.public_key()))

    async def _do_leakcheck(self, _op: dict) -> None:
        self.tell(event=EV_LEAKCHECK, **await asyncio.to_thread(self._leakcheck))

    _INTENTS = {
        OP_REQUEST_CERT: _do_request_cert,
        OP_APPROVE_CERT: _do_approve_cert,
        OP_REQUEST_REVOCATION: _do_request_revocation,
        OP_APPROVE_REVOCATION: _do_approve_revocation,
        OP_REVIEW_RELEASE: _do_review_release,
        OP_APPROVE_RELEASE: _do_approve_release,
        OP_UNLOCK: _do_unlock,
        OP_LEAKCHECK: _do_leakcheck,
    }

    async def handle(self, op: dict) -> None:
        kind = op["op"]
        intent = self._INTENTS.get(kind)
        if intent is None:
            raise ValueError(f"unknown op {kind}")
        await intent(self, op)
        self.tell(event=EV_DONE, op=kind)

    def _needles(self) -> dict[str, bytes]:
        """What only I can look for: my passphrase, my PIN and my Shamir share."""
        sealed = self.vault.open()
        needles = {"passphrase": bytes(self._passphrase), "pin": sealed["pin"].encode()}
        if "share" in sealed:
            y_text = sealed["share"].split(":")[1]
            needles["share"] = y_text.encode()
            needles["share_hex"] = int(y_text).to_bytes(16, "big").hex().encode()
        return needles

    def _leakcheck(self) -> dict:
        """Scan every file of the run for my secrets (in any common encoding).
        Only I can run this check, because only I know what to look for."""
        needles = self._needles()
        hits = []
        for path in _walk_files(self.run_dir):
            data = _read_or_none(path)
            if data is None:
                continue
            rel = os.path.relpath(path, self.run_dir)
            hits += [f"{what} in {rel}" for what, needle in needles.items()
                     if needle in data or needle.hex().encode() in data]
        return {"clean": not hits, "hits": hits, "checked": sorted(needles)}

    # ---------------------------------------------------------- custodian
    async def _send_share(self, m: g.Msg) -> None:
        sealed = self.vault.open()
        if "share" not in sealed:
            return
        x, y = (int(t) for t in sealed["share"].split(":"))
        eph, ct = seal_share(m.get(g.KEY), m.ref, self.name, (x, y))
        del sealed, x, y
        await self.say(g.SENDS, g.SHARE, m.ref, article="a", key=eph, secret=ct)

    # ------------------------------------------------------------------ CA
    async def _collect_share(self, m: g.Msg) -> None:
        share = open_share(self.share_eph[m.ref], m.ref, m.actor,
                           m.get(g.KEY), m.get(g.SECRET))
        got = self.shares[m.ref]
        if share[0] not in {x for x, _ in got}:
            got.append(share)
        if len(got) < self.policy.m or self.unlock_ref:
            return
        pin = pin_from_secret(shamir_combine(got[: self.policy.m]))
        self.unlock_ref = m.ref
        health = {i: self._replica_call(i, OP_LOGIN, pin) == (REPLY_OK, None)
                  for i in range(len(self.replicas))}
        del pin
        got.clear()
        self.share_eph.pop(m.ref, None)
        self._probe_replicas(health, m.ref)
        self.tell(event=EV_REPLICA_HEALTH, health=health)
        if not any(health.values()):
            raise HsmError("no CA replica accepted the reconstructed PIN")
        self.dead |= {i for i, ok in health.items() if not ok}
        await self.say(g.UNLOCKS, g.TOKEN, m.ref)

    def _probe_replicas(self, health: dict[int, bool], ref: str) -> None:
        """A replica counts as healthy only once it has really signed something
        the root public key accepts."""
        probe = sha256(b"ircpki replica health " + ref.encode())
        for i in range(len(self.replicas)):
            if health[i]:
                r = self._replica_call(i, OP_SIGN, probe)
                health[i] = r[0] == REPLY_SIG and verify_raw(self.root_pub, probe, r[1])

    def _replica_call(self, i: int, *req, timeout: float = REPLICA_TIMEOUT):
        conn = self.replicas[i]
        try:
            conn.send(req)
            if not conn.poll(timeout):
                return (REPLY_ERR, "timeout")
            return conn.recv()
        except (EOFError, OSError) as e:
            return (REPLY_ERR, f"replica {i} unreachable: {e}")

    def hsm_sign(self, digest: bytes) -> bytes:
        """Sign with the root key, failing over across replicas in order."""
        order = [*range(self.primary, len(self.replicas)), *range(self.primary)]
        for i in order:
            if i in self.dead:
                continue
            r = self._replica_call(i, OP_SIGN, digest)
            if r[0] == REPLY_SIG and verify_raw(self.root_pub, digest, r[1]):
                if i != self.primary:
                    self.pending_switches.append(f"{HSM_REF_PREFIX}{i}")
                    self.primary = i
                return r[1]
            self.dead.add(i)
            self.tell(event=EV_REPLICA_FAILED, replica=i,
                      detail=str(r[1]) if len(r) > 1 else "")
        raise HsmError("all CA replicas are unavailable")

    async def _flush_switches(self) -> None:
        """Announce every failover before the signature that needed it is used."""
        while self.pending_switches:
            ref = self.pending_switches.pop(0)
            await self.say(g.SWITCHES, g.TOKEN, ref, because="primary unreachable")

    def _root_spki(self) -> bytes:
        root = x509.load_der_x509_certificate(self.ledger.root_der)
        return spki_der(root.public_key())

    async def _ca_work(self) -> None:
        if self.busy or not self.ledger.unlocked:
            return
        for ref in self.ledger.pending():
            r = self.ledger.requests[ref]
            if r.kind == g.CERT:
                await self._issue_cert(ref, r)
            else:
                await self._issue_revocation(ref, r)
            return  # one at a time; the echo clears busy and calls us again

    async def _issue_cert(self, ref: str, r: Request) -> None:
        serial = self.ledger.next_serial
        der = build_cert(serial=serial, subject_cn=r.subject,
                         subject_ou=self.ledger.role(r.subject),
                         subject_spki=spki_der(decompress(r.key)),
                         issuer_cn=ROOT_CN, issuer_ou=ROOT_OU, issuer_spki=self._root_spki(),
                         signer=self.hsm_sign, is_ca=False)
        _write_new(os.path.join(self.pki, CERTS_DIR, f"{serial}{DER_SUFFIX}"), der)
        await self._flush_switches()
        self.busy = True
        await self.say(g.ISSUES, g.CERT, ref, for_=r.subject, serial=str(serial),
                       digest=sha256(der).hex())

    async def _issue_revocation(self, ref: str, r: Request) -> None:
        now = dt.datetime.now(dt.timezone.utc)
        revoked = dict(self.ledger.revoked)
        revoked[r.serial] = now
        der = build_crl(number=self.ledger.crl_number + 1, revoked=revoked,
                        issuer_cn=ROOT_CN, issuer_ou=ROOT_OU, issuer_spki=self._root_spki(),
                        signer=self.hsm_sign, now=now)
        _write_new(os.path.join(self.pki, CRL_DIR, f"{ref}{DER_SUFFIX}"), der)
        _write_atomic(os.path.join(self.pki, f"crl{DER_SUFFIX}"), der)
        await self._flush_switches()
        self.busy = True
        await self.say(g.ISSUES, g.REVOCATION, ref, for_=r.subject, serial=str(r.serial),
                       digest=sha256(der).hex())

    # -------------------------------------------------------- release bot
    async def _release_work(self) -> None:
        if self.busy:
            return
        for ref, rel in self.ledger.releases.items():
            if self.ledger.release_ready(ref):
                self.busy = True
                await self.say(g.PUBLISHES, g.RELEASE, ref, version=rel.version,
                               digest=rel.digest)
                return

    @staticmethod
    def _release_state(rel) -> str:
        """A release's lifecycle state as the JSON-RPC reports it."""
        if rel.published:
            return PUBLISHED
        return VETOED if rel.vetoes else PENDING

    def _release_status(self, ref: str) -> dict:
        rel = self.ledger.releases.get(ref)
        if rel is None:
            raise KeyError(f"no release {ref}")
        state = self._release_state(rel)
        devs = self.ledger.active_with_role(rel.dev_approvals, ROLE_DEVELOPER)
        sms = self.ledger.active_with_role(rel.sm_approvals, ROLE_SECMGR)
        return {"id": ref, "version": rel.version, "digest": rel.digest, "state": state,
                "developer_approvals": devs, "security_approvals": sms, "vetoes": rel.vetoes,
                "required": {"developers": self.policy.release_m, "security": 1}}

    # ------------------------------------------------------------ JSON-RPC
    async def _rpc_submit(self, params: dict) -> object:
        path = os.path.realpath(params["artifact"])
        rel_root = os.path.realpath(os.path.join(self.run_dir, RELEASES_DIR))
        if not path.startswith(rel_root + os.sep):
            raise PermissionError("artifact must live under the releases directory")
        version = str(params["version"])
        digest = await aiofile.sha256_hex(path)
        ref = self.next_ref(REF_RELEASE)
        await self.say(g.SUBMITS, g.RELEASE, ref, article="a", version=version, digest=digest)
        await self.wait_until(lambda: ref in self.ledger.releases)
        return {"id": ref, "version": version, "digest": digest}

    def _rpc_status(self, params: dict) -> object:
        return self._release_status(params["id"])

    def _rpc_list(self, _params: dict) -> object:
        return [self._release_status(r) for r in self.ledger.releases]

    def _rpc_evidence(self, params: dict) -> object:
        """Everything needed to check a release offline: the sentences and the
        certificates whose keys signed them."""
        ref = params["id"]
        lines = [{"nick": n, "text": t, "status": v.status}
                 for n, t, v in self.ledger.history
                 if v.msg is not None and v.msg.noun == g.RELEASE and v.msg.ref == ref]
        nicks = {line["nick"] for line in lines}
        certs = {c.name: c.der.hex() for c in self.ledger.certs.values() if c.name in nicks}
        return {"status": self._release_status(ref), "sentences": lines, "certs": certs,
                "channel": self.policy.channel}

    _RPC = {M_SUBMIT: _rpc_submit, M_STATUS: _rpc_status,
            M_LIST: _rpc_list, M_EVIDENCE: _rpc_evidence}

    async def rpc(self, method: str, params: dict) -> object:
        handler = self._RPC.get(method)
        if handler is None:
            raise LookupError(method)
        res = handler(self, params)
        return await res if inspect.isawaitable(res) else res

    @staticmethod
    async def _read_rpc_head(reader: asyncio.StreamReader,
                             writer: asyncio.StreamWriter) -> int | None:
        """Content-Length of a valid POST /rpc, or None after replying 404."""
        async with asyncio.timeout(HTTP_HEAD_TIMEOUT):
            head = await reader.readuntil(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        method, path, _ = lines[0].split(" ", 2)
        hdrs = {k.lower(): v.strip()
                for k, _, v in (h.partition(":") for h in lines[1:] if h)}
        n = int(hdrs.get("content-length", "0"))
        if method != "POST" or path != "/rpc" or not (0 < n <= MAX_RPC_BODY):
            writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")
            return None
        return n

    async def _rpc_response(self, body: bytes) -> dict:
        """One JSON-RPC response object, error paths included."""
        rid = None
        try:
            req = json.loads(body)
            rid = req.get("id")
            if req.get("jsonrpc") != JSONRPC_VERSION or not isinstance(req.get("method"), str):
                raise ValueError("not a JSON-RPC 2.0 request")
            result = await self.rpc(req["method"], req.get("params") or {})
            return {"jsonrpc": JSONRPC_VERSION, "id": rid, "result": result}
        except LookupError as e:
            # KeyError means bad params; a bare LookupError means no such method.
            code = RPC_INVALID_PARAMS if isinstance(e, KeyError) else RPC_METHOD_NOT_FOUND
            return {"jsonrpc": JSONRPC_VERSION, "id": rid,
                    "error": {"code": code, "message": str(e)}}
        except Exception as e:
            return {"jsonrpc": JSONRPC_VERSION, "id": rid,
                    "error": {"code": RPC_INTERNAL, "message": f"{type(e).__name__}: {e}"}}

    async def _rpc_conn(self, reader: asyncio.StreamReader,
                        writer: asyncio.StreamWriter) -> None:
        """JSON-RPC 2.0 over HTTP/1.1 POST /rpc, loopback only."""
        try:
            n = await self._read_rpc_head(reader, writer)
            if n is not None:
                body = await reader.readexactly(n)
                out = json.dumps(await self._rpc_response(body)).encode()
                writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                             + f"Content-Length: {len(out)}\r\nConnection: close\r\n\r\n".encode()
                             + out)
        except (asyncio.IncompleteReadError, asyncio.TimeoutError, ValueError,
                asyncio.LimitOverrunError):
            pass
        finally:
            await writer.drain()
            writer.close()


def _walk_files(root: str):
    for dirpath, _, files in os.walk(root):
        for fn in files:
            yield os.path.join(dirpath, fn)


def _read_or_none(path: str) -> bytes | None:
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def _write_new(path: str, data: bytes) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    with os.fdopen(fd, "wb") as f:
        f.write(data)


def _write_atomic(path: str, data: bytes) -> None:
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


def agent_main(name: str, role: str, home: str, run_dir: str, policy: dict,
               ctl: Connection, replicas: list[Connection]) -> None:
    agent = Agent(name, role, home, run_dir, Policy(**policy), ctl, replicas)
    try:
        asyncio.run(agent.run())
    except Exception as e:
        try:
            ctl.send({"from": name, "event": EV_ERROR, "op": "main",
                      "error": f"{type(e).__name__}: {e}", "trace": traceback.format_exc()})
        except OSError:
            pass
