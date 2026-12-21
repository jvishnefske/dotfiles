#!/usr/bin/env python3
"""Simulate a PKCS#11 key-signing ceremony between actors on a logged IRC server.

    python3 irc_pki_sim.py run   [--m 3 --n 3 --devs 5 --hsm 3 --release-m 3] [--vm] [--serve]
    python3 irc_pki_sim.py verify RUN_DIR [--root-fp HEX]
    python3 irc_pki_sim.py vm     RUN_DIR
    python3 irc_pki_sim.py rpc    PORT METHOD [JSON_PARAMS]
    python3 irc_pki_sim.py grammar

Cast (defaults): ``ca`` (CA operator, root key in --hsm SoftHSM replicas),
``custodian1..n`` (each holds one Shamir share of the CA token PIN; m are
needed to unlock), ``secmgr`` (approves developer certs; its own cert and its
revocation need two custodian approvals), ``dev1..5`` and ``releasebot``
(serves the JSON-RPC release-approval API). See README.md.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import multiprocessing as mp
import os
import re
import shutil
import sys
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402

import aiofile  # noqa: E402
import grammar as g  # noqa: E402
from actors import (EV_CERT_INSTALLED, EV_ERROR, EV_LEAKCHECK, EV_PUBKEY, EV_READY,  # noqa: E402
                    EV_REPLICA_HEALTH, EV_SHARE_STORED, JSONRPC_VERSION, M_EVIDENCE, M_LIST,
                    M_STATUS, M_SUBMIT, OP_APPROVE_CERT, OP_APPROVE_RELEASE,
                    OP_APPROVE_REVOCATION, OP_LEAKCHECK, OP_PROVISION, OP_REQUEST_CERT,
                    OP_REQUEST_REVOCATION, OP_REVIEW_RELEASE, OP_START, OP_STOP,
                    OP_STORE_SHARE, OP_UNLOCK, RELEASES_DIR, REPLY_OK, ROOT_CN, ROOT_OU,
                    agent_main, replica_main)
from ircnet import LOOPBACK, IrcClient, IrcServer  # noqa: E402
from ledger import (ACCEPTED, CERTS_DIR, CRL_DIR, DER_SUFFIX, HSM_REF_PREFIX,  # noqa: E402
                    IRC_DIR, PKI_DIR, REJECTED, ROLE_CA, ROOT_DER, ROSTER_CONTEXT,
                    ROSTER_JSON, ROSTER_SIG, SCRIPT_JSON, SERVER_LOG, Ledger, Policy,
                    file_loader, load_roster)
from pkicrypto import (CURVE, build_cert, compress, new_ca_secret, pin_from_secret,  # noqa: E402
                       sha256, shamir_split, software_signer, spki_der)
from scenario import (DO_ENROLL, DO_FAIL_PRIMARY, DO_RELEASE, DO_REVOKE,  # noqa: E402
                      DO_RPC_CHECKS, DO_UNLOCK, PUBLISHED, Cast, default_script)
from verify import verify_run  # noqa: E402
import safepath  # noqa: E402

DEFAULT_KERNEL = "/boot/vmlinuz"
REPORT_JSON = "report.json"
ROOT_SERIAL = 1
ROOT_DAYS = 3650
ARTIFACT_BYTES = 4096
SETTLE = 0.3                 # let the last echoes land before the leak check
AGENT_JOIN_TIMEOUT = 10
REPLICA_JOIN_TIMEOUT = 5
EVENT_TIMEOUT = 60.0
UNTIL_TIMEOUT = 30.0
RPC_TIMEOUT = 30
MIN_WAIT = 0.01              # never ask for a zero or negative timeout window
ELIDE_HEX = 24               # hex runs at least this long are shortened for display

CMD_RUN, CMD_VERIFY, CMD_VM, CMD_RPC, CMD_GRAMMAR = "run", "verify", "vm", "rpc", "grammar"

#: The release-approval JSON-RPC endpoint. Plaintext HTTP on purpose: the host
#: is written out rather than interpolated from LOOPBACK so that a reader -- and
#: a scanner -- can see this never leaves the loopback interface. The assert
#: keeps the two spellings of the address from drifting apart.
RPC_URL = "http://127.0.0.1:{port}/rpc"
assert RPC_URL.startswith(f"http://{LOOPBACK}:"), "the JSON-RPC must stay on loopback"


def rpc_call(port: int, method: str, params: dict | None = None,
             timeout: float = RPC_TIMEOUT) -> dict:
    """Loopback only: the host is fixed, the port and method are validated."""
    port, method = safepath.port(port), safepath.rpc_method(method)
    body = json.dumps({"jsonrpc": JSONRPC_VERSION, "id": 1, "method": method,
                       "params": params or {}}).encode()
    req = urllib.request.Request(RPC_URL.format(port=port), data=body,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


class Auditor:
    """Read-only IRC observer running its own ledger, used to await progress."""

    def __init__(self, policy: Policy, pki: str):
        self.policy, self.pki = policy, pki
        self.ledger: Ledger | None = None
        self.client = IrcClient("auditor", policy.channel)
        self.changed = asyncio.Event()
        self.task: asyncio.Task | None = None

    async def start(self, port: int) -> None:
        root_der = await aiofile.read_bytes(os.path.join(self.pki, ROOT_DER))
        roster = load_roster(self.pki, x509.load_der_x509_certificate(root_der).public_key())
        self.ledger = Ledger(self.policy, roster, root_der, file_loader(self.pki))
        await self.client.connect(LOOPBACK, port)
        self.task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        async for nick, text in self.client.messages():
            v = self.ledger.apply(nick, text)
            flag = {ACCEPTED: "+", REJECTED: "~"}.get(v.status, "!")
            print(f"  {flag} <{nick}> {_short(text)}"
                  + (f"   [{v.status}: {v.reason}]" if not v.ok else ""), flush=True)
            self.changed.set()

    async def until(self, pred, what: str):
        """Wait until ``pred(ledger)`` is truthy, and return what it returned.
        Bounded by UNTIL_TIMEOUT; a caller wanting a different bound wraps the
        call in its own ``asyncio.timeout`` instead of passing one in."""
        deadline = time.monotonic() + UNTIL_TIMEOUT
        while True:
            r = pred(self.ledger)
            if r:
                return r
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError(f"timed out waiting for: {what}")
            self.changed.clear()
            try:
                async with asyncio.timeout(left):
                    await self.changed.wait()
            except TimeoutError:
                pass


def _short(text: str) -> str:
    """Elide long hex runs so the live transcript stays readable."""
    return re.sub(rf"[0-9a-f]{{{ELIDE_HEX},}}", lambda m: m.group()[:10] + "…", text)


class Simulation:
    def __init__(self, run_dir: str, policy: Policy, cast: Cast, hsm_replicas: int,
                 script: list[dict] | None = None):
        self.run_dir = os.path.abspath(run_dir)
        self.pki = os.path.join(self.run_dir, PKI_DIR)
        self.policy, self.cast, self.n_hsm = policy, cast, hsm_replicas
        self.script = script if script is not None else default_script(cast, policy, hsm_replicas)
        self.ctx = mp.get_context("spawn")
        self.agents: dict[str, dict] = {}
        self.replicas: list[dict] = []
        self.events: dict[str, asyncio.Queue] = {}
        self.errors: list[dict] = []
        self.server: IrcServer | None = None
        self.auditor: Auditor | None = None
        self.rpc_port = 0
        self.extra: dict = {}

    # ------------------------------------------------------------ processes
    def _spawn_replicas(self) -> None:
        for i in range(self.n_hsm):
            ctl_a, ctl_b = self.ctx.Pipe()
            ca_a, ca_b = self.ctx.Pipe()
            home = os.path.join(self.run_dir, "hsm", f"replica{i}")
            p = self.ctx.Process(target=replica_main, name=f"{HSM_REF_PREFIX}{i}",
                                 args=(i, home, ctl_b, ca_b))
            p.start()
            self.replicas.append({"proc": p, "ctl": ctl_a, "ca_end": ca_a})

    def _spawn_agents(self) -> None:
        for name, role in self.cast.roles().items():
            a, b = self.ctx.Pipe()
            # Only the CA operator is handed the replica pipes.
            reps = [r["ca_end"] for r in self.replicas] if role == ROLE_CA else []
            p = self.ctx.Process(target=agent_main, name=name, args=(
                name, role, os.path.join(self.run_dir, "agents", name), self.run_dir,
                self.policy.__dict__, b, reps))
            p.start()
            self.agents[name] = {"proc": p, "ctl": a, "role": role}
            self.events[name] = asyncio.Queue()
            asyncio.get_running_loop().add_reader(a.fileno(), self._pump, name)

    def _spawn(self) -> None:
        self._spawn_replicas()
        self._spawn_agents()

    def _pump(self, name: str) -> None:
        conn = self.agents[name]["ctl"]
        try:
            while conn.poll():
                ev = conn.recv()
                if ev.get("event") == EV_REPLICA_HEALTH:
                    self.extra["replica_health"] = {str(k): v for k, v in ev["health"].items()}
                if ev.get("event") == EV_ERROR:
                    self.errors.append(ev)
                    print(f"  !! {name}: {ev['error']}\n{ev.get('trace', '')}", file=sys.stderr)
                self.events[name].put_nowait(ev)
        except (EOFError, OSError):
            asyncio.get_running_loop().remove_reader(conn.fileno())

    async def expect(self, name: str, event: str) -> dict:
        """The next ``event`` from ``name``, within EVENT_TIMEOUT. As with
        Auditor.until, the bound is not a parameter: wrap the call instead."""
        deadline = time.monotonic() + EVENT_TIMEOUT
        while True:
            async with asyncio.timeout(max(MIN_WAIT, deadline - time.monotonic())):
                ev = await self.events[name].get()
            if ev.get("event") == event:
                return ev
            if ev.get("event") == EV_ERROR:
                raise RuntimeError(f"{name}: {ev['error']}")

    def send(self, name: str, **op) -> None:
        self.agents[name]["ctl"].send(op)

    # -------------------------------------------------------------- ceremony
    async def _issue_ceremony_certs(self, sign, root_spki: bytes,
                                    pubs: dict) -> dict[str, int]:
        """Certify the roles that exist before IRC does: CA, custodians, bot."""
        roles = self.cast.roles()
        ceremony = [self.cast.ca, *self.cast.custodians, self.cast.releasebot]
        serials = {}
        for serial, name in enumerate(ceremony, start=ROOT_SERIAL + 1):
            der = build_cert(serial=serial, subject_cn=name, subject_ou=roles[name],
                             subject_spki=bytes.fromhex(pubs[name]["spki"]), issuer_cn=ROOT_CN,
                             issuer_ou=ROOT_OU, issuer_spki=root_spki, signer=sign, is_ca=False)
            await aiofile.write_bytes(
                os.path.join(self.pki, CERTS_DIR, f"{serial}{DER_SUFFIX}"), der)
            serials[name] = serial
        return serials

    async def _write_roster(self, sign, serials: dict[str, int]) -> None:
        roster = {"version": 1, "roles": self.cast.roles(), "ceremony_serials": serials,
                  "policy": self.policy.__dict__, "hsm_replicas": self.n_hsm,
                  "cast": {k: list(v) if isinstance(v, tuple) else v
                           for k, v in self.cast.__dict__.items()}}
        raw = json.dumps(roster, indent=2, sort_keys=True).encode()
        await aiofile.write_bytes(os.path.join(self.pki, ROSTER_JSON), raw)
        await aiofile.write_bytes(os.path.join(self.pki, ROSTER_SIG),
                                  sign(sha256(ROSTER_CONTEXT + raw)).hex().encode())

    def _load_replicas(self, root, secret: int) -> None:
        """Each replica imports the root key as a non-extractable object.
        Synchronous on purpose: nothing else may run while the key is in hand."""
        d = root.private_numbers().private_value
        for i, r in enumerate(self.replicas):
            r["ctl"].send((OP_PROVISION, pin_from_secret(secret), d))
            status, payload = r["ctl"].recv()
            if status != REPLY_OK or payload != (compress(root.public_key()), True):
                raise RuntimeError(f"replica {i} failed to provision: {status} {payload}")
        del d

    async def _deal_shares(self, secret: int) -> None:
        shares = shamir_split(secret, self.policy.m, self.policy.n)
        for (x, y), name in zip(shares, self.cast.custodians):
            self.send(name, op=OP_STORE_SHARE, x=x, y=y)
            await self.expect(name, EV_SHARE_STORED)
        del shares

    async def ceremony(self) -> str:
        """Root key ceremony. The root key exists in memory only here, long
        enough to self-sign, certify the ceremony roles and be loaded into each
        replica as a non-extractable object; the CA PIN is split m-of-n and
        only the shares leave this function."""
        pubs = {name: await self.expect(name, EV_PUBKEY) for name in self.agents}
        root = ec.generate_private_key(CURVE)
        sign = software_signer(root)
        root_spki = spki_der(root.public_key())
        os.makedirs(os.path.join(self.pki, CERTS_DIR), exist_ok=True)
        os.makedirs(os.path.join(self.pki, CRL_DIR), exist_ok=True)
        root_der = build_cert(serial=ROOT_SERIAL, subject_cn=ROOT_CN, subject_ou=ROOT_OU,
                              subject_spki=root_spki, issuer_cn=ROOT_CN, issuer_ou=ROOT_OU,
                              issuer_spki=root_spki, signer=sign, is_ca=True, days=ROOT_DAYS)
        await aiofile.write_bytes(os.path.join(self.pki, ROOT_DER), root_der)
        serials = await self._issue_ceremony_certs(sign, root_spki, pubs)
        await self._write_roster(sign, serials)

        secret = new_ca_secret()
        self._load_replicas(root, secret)
        await self._deal_shares(secret)
        del root, sign, secret
        fp = sha256(root_der).hex()
        print(f"root certificate sha256 (pin this out of band): {fp}")
        return fp

    # ----------------------------------------------------------------- steps
    async def _step_unlock(self, _st: dict) -> None:
        self.send(self.cast.ca, op=OP_UNLOCK)
        await self.auditor.until(lambda L: L.unlocked, "CA token unlocked")

    async def _gather_approvals(self, approvers: list[str], ref: str, op: str) -> None:
        for a in approvers:
            self.send(a, op=op, ref=ref)
            await self.auditor.until(lambda L, who=a: who in L.requests[ref].approvals,
                                     f"{a} approves {ref}")

    @staticmethod
    def _open_request(kind: str, subject: str):
        """A predicate finding the reference of ``subject``'s open request."""
        return lambda L: next((k for k, r in L.requests.items()
                               if r.kind == kind and r.subject == subject and not r.done), None)

    async def _step_enroll(self, st: dict) -> None:
        who = st["who"]
        self.send(who, op=OP_REQUEST_CERT)
        ref = await self.auditor.until(self._open_request(g.CERT, who),
                                       f"cert request from {who}")
        await self._gather_approvals(st["approvers"], ref, OP_APPROVE_CERT)
        await self.auditor.until(lambda L: L.active(who) is not None, f"cert issued to {who}")
        await self.expect(who, EV_CERT_INSTALLED)

    async def _step_fail_primary(self, _st: dict) -> None:
        p = self.replicas[0]["proc"]
        p.terminate()
        await asyncio.to_thread(p.join, REPLICA_JOIN_TIMEOUT)
        print(f"   killed primary CA HSM replica (pid {p.pid})")

    async def _write_artifacts(self, st: dict) -> tuple[str, str]:
        """The honest source and the artifact the bot is handed; a tampered
        step makes the two differ, so the reviewers' hashes must not match."""
        art_dir = os.path.join(self.run_dir, RELEASES_DIR)
        os.makedirs(os.path.join(art_dir, "src"), exist_ok=True)
        honest = os.urandom(ARTIFACT_BYTES) + st["version"].encode()
        src = os.path.join(art_dir, "src", f"app-{st['version']}.tar")
        await aiofile.write_bytes(src, honest)
        art = os.path.join(art_dir, f"app-{st['version']}.tar")
        await aiofile.write_bytes(art, honest + (b"\nbackdoor()\n" if st.get("tamper") else b""))
        return src, art

    async def _review_release(self, st: dict, rid: str, src: str) -> None:
        for r in st["reviewers"]:
            n_before = len(self.auditor.ledger.history)
            self.send(r, op=OP_REVIEW_RELEASE, ref=rid, artifact=src)
            await self.auditor.until(
                lambda L, who=r, n=n_before: any(
                    v.msg and v.msg.actor == who and v.msg.ref == rid
                    for _, _, v in L.history[n:]),
                f"{r} reviews {rid}")

    async def _step_release(self, st: dict) -> None:
        src, art = await self._write_artifacts(st)
        res = await asyncio.to_thread(rpc_call, self.rpc_port, M_SUBMIT,
                                      {"version": st["version"], "artifact": art})
        if "error" in res:
            raise RuntimeError(f"{M_SUBMIT}: {res['error']}")
        rid = res["result"]["id"]
        await self._review_release(st, rid, src)
        if st["expect"] == PUBLISHED:
            self.send(self.cast.secmgr, op=OP_APPROVE_RELEASE, ref=rid)
            await self.auditor.until(lambda L: L.releases[rid].published, f"{rid} published")
        status = (await asyncio.to_thread(rpc_call, self.rpc_port, M_STATUS,
                                          {"id": rid}))["result"]
        print(f"   rpc {M_STATUS} -> {status['state']} "
              f"devs={status['developer_approvals']} sec={status['security_approvals']}")
        if status["state"] != st["expect"]:
            raise AssertionError(f"release {rid} is {status['state']}, expected {st['expect']}")
        self.extra.setdefault("releases", {})[rid] = status

    async def _step_revoke(self, st: dict) -> None:
        who = st["who"]
        serial = self.auditor.ledger.active(who).serial
        self.send(st["by"], op=OP_REQUEST_REVOCATION, target=who,
                  reason=st.get("reason", "compromise"))
        ref = await self.auditor.until(self._open_request(g.REVOCATION, who),
                                       f"revocation of {who}")
        await self._gather_approvals(st["approvers"], ref, OP_APPROVE_REVOCATION)
        await self.auditor.until(lambda L: L.certs[serial].revoked, f"{who} revoked")

    async def _step_rpc_checks(self, _st: dict) -> None:
        # Exercise the API's error paths; none of these may touch the log.
        outside = os.path.join(self.run_dir, SCRIPT_JSON)
        calls = {"list": (M_LIST, {}),
                 "unknown_method": ("release.delete", {"id": "x"}),   # no such method
                 "unknown_id": (M_STATUS, {"id": "rel-nope"}),
                 "outside_artifact": (M_SUBMIT, {"version": "9.9.9", "artifact": outside}),
                 "evidence": (M_EVIDENCE, {"id": next(iter(self.auditor.ledger.releases))})}
        out = {}
        for k, (method, params) in calls.items():
            out[k] = await asyncio.to_thread(rpc_call, self.rpc_port, method, params)
        self.extra["rpc_checks"] = out
        print("   " + ", ".join(
            f"{k}: {'error ' + str(v['error']['code']) if 'error' in v else 'ok'}"
            for k, v in out.items()))

    _STEPS = {
        DO_UNLOCK: _step_unlock,
        DO_ENROLL: _step_enroll,
        DO_FAIL_PRIMARY: _step_fail_primary,
        DO_RELEASE: _step_release,
        DO_REVOKE: _step_revoke,
        DO_RPC_CHECKS: _step_rpc_checks,
    }

    async def step(self, st: dict) -> None:
        do = st["do"]
        print(f"\n== {do} {json.dumps({k: v for k, v in st.items() if k != 'do'})}")
        run_step = self._STEPS.get(do)
        if run_step is None:
            raise ValueError(f"unknown step {do}")
        await run_step(self, st)

    # ------------------------------------------------------------------- run
    async def _bootstrap(self) -> int:
        """A fresh run directory, the logged IRC server and every process."""
        if os.path.exists(self.run_dir):
            shutil.rmtree(self.run_dir)
        os.makedirs(self.run_dir)
        await aiofile.write_bytes(os.path.join(self.run_dir, SCRIPT_JSON),
                                  json.dumps(self.script, indent=2).encode())
        self.server = IrcServer(os.path.join(self.run_dir, IRC_DIR, SERVER_LOG))
        port = await self.server.start()
        print(f"irc server on {LOOPBACK}:{port}, log {self.server.log.path}")
        self._spawn()
        return port

    async def _start_actors(self, port: int) -> None:
        self.auditor = Auditor(self.policy, self.pki)
        await self.auditor.start(port)
        for name in self.agents:
            self.send(name, op=OP_START, port=port)
        for name in self.agents:
            ev = await self.expect(name, EV_READY)
            if "rpc_port" in ev:
                self.rpc_port = ev["rpc_port"]
        print(f"release approval JSON-RPC on {LOOPBACK}:{self.rpc_port}/rpc")

    async def _leakchecks(self) -> dict:
        """Every actor hunts the whole run for its own secrets."""
        for name in self.agents:
            self.send(name, op=OP_LEAKCHECK)
        leaks = {}
        for name in self.agents:
            ev = await self.expect(name, EV_LEAKCHECK)
            leaks[name] = {k: ev[k] for k in ("clean", "hits", "checked")}
        return leaks

    def _report(self, fp: str, leaks: dict) -> dict:
        report = verify_run(self.run_dir, fp)
        report["secrets_leak_check"] = leaks
        report["agent_errors"] = [{"from": e["from"], "op": e.get("op"), "error": e["error"]}
                                  for e in self.errors]
        report["rpc"] = self.extra.get("releases", {})
        report["rpc_checks"] = self.extra.get("rpc_checks", {})
        report["replica_health"] = self.extra.get("replica_health", {})
        if not all(v["clean"] for v in leaks.values()) or self.errors:
            report["ok"] = False
        return report

    async def run(self, serve: float = 0) -> dict:
        port = await self._bootstrap()
        leaks: dict = {}
        try:
            fp = await self.ceremony()
            await self._start_actors(port)
            for st in self.script:
                await self.step(st)
            if serve:
                print(f"\nserving for {serve:.0f}s; try:\n"
                      f"  python3 {sys.argv[0]} {CMD_RPC} {self.rpc_port} {M_LIST}")
                await asyncio.sleep(serve)
            await asyncio.sleep(SETTLE)
            leaks = await self._leakchecks()
        finally:
            await self.shutdown()
        return self._report(fp, leaks)

    # -------------------------------------------------------------- shutdown
    async def _stop_agents(self) -> None:
        loop = asyncio.get_running_loop()
        for a in self.agents.values():
            try:
                a["ctl"].send({"op": OP_STOP})
            except OSError:
                pass
        for a in self.agents.values():
            await asyncio.to_thread(a["proc"].join, AGENT_JOIN_TIMEOUT)
            if a["proc"].is_alive():
                a["proc"].kill()
            try:
                loop.remove_reader(a["ctl"].fileno())
            except (ValueError, OSError):
                pass

    async def _stop_replicas(self) -> None:
        for r in self.replicas:
            if not r["proc"].is_alive():
                continue
            try:
                r["ctl"].send((OP_STOP,))
            except OSError:
                pass
            await asyncio.to_thread(r["proc"].join, REPLICA_JOIN_TIMEOUT)
            if r["proc"].is_alive():
                r["proc"].kill()

    async def _stop_observers(self) -> None:
        if self.auditor:
            await self.auditor.client.close()
            if self.auditor.task:
                self.auditor.task.cancel()
        if self.server:
            await self.server.stop()

    async def shutdown(self) -> None:
        await self._stop_agents()
        await self._stop_replicas()
        await self._stop_observers()


def print_report(report: dict) -> None:
    print("\n========== verification ==========")
    print(f"log lines {report['log_lines']}, sentences {report['sentences']}, "
          f"script steps {report['script_steps']}")
    print(f"log head  {report['log_head']}")
    print(f"root      {report['root_sha256']}")
    for r in report["rejected_but_expected_to_be_harmless"]:
        print(f"rejected  {r}")
    for name, lc in sorted(report.get("secrets_leak_check", {}).items()):
        if not lc["clean"]:
            print(f"LEAK      {name}: {lc['hits']}")
    for e in report["errors"] + [f"{e['from']}: {e['error']}"
                                 for e in report.get("agent_errors", [])]:
        print(f"ERROR     {e}")
    if "vm" in report:
        vm = report["vm"]
        print(f"vm        {'ok' if vm.get('ok') else 'FAILED'}: {vm}")
    print("RESULT    " + ("PASS" if report["ok"] else "FAIL"))


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser(CMD_RUN, help="run the full ceremony and verify it")
    r.add_argument("--dir", default="run",
                   type=safepath.argtype(lambda p: safepath.run_dir(p, must_exist=False)))
    r.add_argument("--m", type=int, default=3, help="custodian shares needed to unlock the CA")
    r.add_argument("--n", type=int, default=3, help="custodians (shares issued)")
    r.add_argument("--devs", type=int, default=5)
    r.add_argument("--hsm", type=int, default=3, help="SoftHSM replicas holding the root key")
    r.add_argument("--release-m", type=int, default=3, help="developer approvals per release")
    r.add_argument("--sm-approvals", type=int, default=2,
                   help="custodian approvals for a security-manager cert or revocation")
    r.add_argument("--vm", action="store_true", help="also re-verify the archive inside QEMU")
    r.add_argument("--kernel", default=DEFAULT_KERNEL)  # validated when --vm runs
    r.add_argument("--serve", type=float, default=0,
                   help="keep the RPC up N seconds after the script")
    v = sub.add_parser(CMD_VERIFY, help="verify a finished run directory offline")
    v.add_argument("dir", type=safepath.argtype(safepath.run_dir))
    v.add_argument("--root-fp")
    q = sub.add_parser(CMD_VM, help="archive a run to ISO and verify it inside QEMU")
    q.add_argument("dir", type=safepath.argtype(safepath.run_dir))
    q.add_argument("--kernel", default=DEFAULT_KERNEL, type=safepath.argtype(safepath.kernel))
    c = sub.add_parser(CMD_RPC, help="call the release-approval JSON-RPC")
    c.add_argument("port", type=safepath.argtype(safepath.port))
    c.add_argument("method", type=safepath.argtype(safepath.rpc_method))
    c.add_argument("params", nargs="?", default="{}")
    sub.add_parser(CMD_GRAMMAR, help="print the grammar and its LL(1) table size")
    return ap


def _cmd_grammar(_a) -> int:
    print(g.__doc__)
    print(f"LL(1) table: {len(g.TABLE)} entries, no conflicts")
    return 0


def _cmd_rpc(a) -> int:
    print(json.dumps(rpc_call(a.port, a.method, json.loads(a.params)), indent=2))
    return 0


def _cmd_verify(a) -> int:
    rep = verify_run(a.dir, a.root_fp)
    print_report(rep)
    return 0 if rep["ok"] else 1


def _cmd_vm(a) -> int:
    from vm import verify_in_vm        # optional deps: imported only on demand
    rep = verify_run(a.dir)
    rep["vm"] = verify_in_vm(a.dir, rep, a.kernel)
    rep["ok"] = rep["ok"] and rep["vm"]["ok"]
    print_report(rep)
    return 0 if rep["ok"] else 1


def _vm_report(run_dir: str, report: dict, kernel: str) -> dict:
    from vm import VmUnavailable, verify_in_vm
    try:
        return verify_in_vm(run_dir, report, kernel)
    except VmUnavailable as e:
        return {"ok": False, "skipped": str(e)}


def _cmd_run(a) -> int:
    policy = Policy(m=a.m, n=a.n, sm_approvals=a.sm_approvals, release_m=a.release_m)
    sim = Simulation(a.dir, policy, Cast.make(a.n, a.devs), a.hsm)
    report = asyncio.run(sim.run(serve=a.serve))
    if a.vm:
        report["vm"] = _vm_report(sim.run_dir, report, a.kernel)
        report["ok"] = report["ok"] and report["vm"]["ok"]
    with open(os.path.join(sim.run_dir, REPORT_JSON), "w") as f:
        json.dump(report, f, indent=2, sort_keys=True, default=str)
    print_report(report)
    return 0 if report["ok"] else 1


_COMMANDS = {CMD_RUN: _cmd_run, CMD_VERIFY: _cmd_verify, CMD_VM: _cmd_vm,
             CMD_RPC: _cmd_rpc, CMD_GRAMMAR: _cmd_grammar}


def main(argv: list[str] | None = None) -> int:
    a = _build_parser().parse_args(argv)
    return _COMMANDS[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
