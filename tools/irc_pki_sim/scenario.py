"""The key-signing script: what the ceremony is supposed to do, as data.

The orchestrator *executes* the script and the verifier *checks the log
against* it, so they cannot drift apart. Each step expands into an ordered
list of expected sentences; the log must contain them as an ordered
subsequence, and the number of accepted authority actions (unlocks, issues,
publishes) must match the script exactly — nothing extra was signed.
"""

from __future__ import annotations

from dataclasses import dataclass

import grammar as g
from ledger import (ACCEPTED, REJECTED, ROLE_CA, ROLE_CUSTODIAN, ROLE_DEVELOPER,
                    ROLE_SECMGR, ROLE_SERVICE, Policy, Verdict)

#: Script step kinds. The orchestrator dispatches on these and the verifier
#: derives the expected sentences from them, so they must stay in step.
DO_UNLOCK, DO_ENROLL, DO_RELEASE = "unlock", "enroll", "release"
DO_REVOKE, DO_FAIL_PRIMARY, DO_RPC_CHECKS = "revoke", "fail_primary", "rpc_checks"

#: Release lifecycle states, as reported over the JSON-RPC and asserted by scripts.
PUBLISHED, VETOED, PENDING = "published", "vetoed", "pending"


@dataclass(frozen=True)
class Cast:
    custodians: tuple[str, ...]
    developers: tuple[str, ...]
    secmgr: str = "secmgr"
    ca: str = "ca"
    releasebot: str = "releasebot"

    @classmethod
    def make(cls, n_custodians: int, n_devs: int) -> "Cast":
        return cls(tuple(f"custodian{i}" for i in range(1, n_custodians + 1)),
                   tuple(f"dev{i}" for i in range(1, n_devs + 1)))

    def roles(self) -> dict[str, str]:
        r = {self.ca: ROLE_CA, self.secmgr: ROLE_SECMGR, self.releasebot: ROLE_SERVICE}
        r.update(dict.fromkeys(self.custodians, ROLE_CUSTODIAN))
        r.update(dict.fromkeys(self.developers, ROLE_DEVELOPER))
        return r


def default_script(cast: Cast, policy: Policy, hsm_replicas: int) -> list[dict]:
    devs, cust = cast.developers, cast.custodians
    k = policy.release_m
    if len(devs) < k + 1:
        raise ValueError(f"the default script needs at least release_m+1 = {k + 1} developers")
    steps: list[dict] = [{"do": DO_UNLOCK},
                         {"do": DO_ENROLL, "who": cast.secmgr,
                          "approvers": list(cust[: policy.sm_approvals])}]
    for i, d in enumerate(devs):
        step = {"do": DO_ENROLL, "who": d, "approvers": [cast.secmgr]}
        if i == min(2, len(devs) - 1) and hsm_replicas > 1:
            # Kill the primary CA HSM; the next signature must come from a replica.
            steps.append({"do": DO_FAIL_PRIMARY})
            step["failover"] = True
        steps.append(step)
    steps += [
        {"do": DO_RELEASE, "version": "1.0.0", "reviewers": list(devs[:k]), "expect": PUBLISHED},
        {"do": DO_RELEASE, "version": "1.1.0", "reviewers": [devs[0]], "tamper": True,
         "expect": VETOED},
        {"do": DO_REVOKE, "who": devs[-1], "by": cast.secmgr, "approvers": [],
         "reason": "lost laptop"},
        # The revoked developer tries to approve; that approval must not count.
        {"do": DO_RELEASE, "version": "1.2.0", "reviewers": [devs[-1]] + list(devs[1:1 + k]),
         "revoked": [devs[-1]], "expect": PUBLISHED},
        {"do": DO_REVOKE, "who": cast.secmgr, "by": cust[0],
         "approvers": list(cust[: policy.sm_approvals]), "reason": "role change"},
        {"do": DO_RPC_CHECKS},
    ]
    return steps


@dataclass(frozen=True)
class Expect:
    actor: str | None
    verb: str
    noun: str
    target: str | None = None
    version: str | None = None
    status: str = "accepted"
    count: int = 1
    bind: bool = False       # this match fixes the reference for the rest of the step
    any_of: tuple[str, ...] = ()
    own_ref: bool = False    # carries its own reference (not the step's bound one)


# Every builder takes the same (step, cast, policy) triple so the dispatch
# table below can call them uniformly; a leading underscore marks the
# arguments a particular builder has no use for.
def _expect_unlock(_step: dict, cast: Cast, policy: Policy) -> list[Expect]:
    return [Expect(cast.ca, g.REQUESTS, g.SHARE, bind=True),
            Expect(None, g.SENDS, g.SHARE, count=policy.m, any_of=cast.custodians),
            Expect(cast.ca, g.UNLOCKS, g.TOKEN)]


def _expect_enroll(step: dict, cast: Cast, _policy: Policy) -> list[Expect]:
    who = step["who"]
    switch = [Expect(cast.ca, g.SWITCHES, g.TOKEN, own_ref=True)] if step.get("failover") else []
    return ([Expect(who, g.REQUESTS, g.CERT, who, bind=True)]
            + [Expect(a, g.APPROVES, g.CERT, who) for a in step["approvers"]]
            + switch + [Expect(cast.ca, g.ISSUES, g.CERT, who)])


def _expect_release(step: dict, cast: Cast, _policy: Policy) -> list[Expect]:
    version = step["version"]
    out = [Expect(cast.releasebot, g.SUBMITS, g.RELEASE, version=version, bind=True)]
    if step["expect"] == VETOED:
        return out + [Expect(r, g.REJECTS, g.RELEASE) for r in step["reviewers"]]
    revoked = step.get("revoked", [])
    # A revoked reviewer still speaks; the ledger must only refuse to count it.
    out += [Expect(r, g.APPROVES, g.RELEASE, status=REJECTED if r in revoked else ACCEPTED)
            for r in step["reviewers"]]
    return out + [Expect(cast.secmgr, g.APPROVES, g.RELEASE),
                  Expect(cast.releasebot, g.PUBLISHES, g.RELEASE, version=version)]


def _expect_revoke(step: dict, cast: Cast, _policy: Policy) -> list[Expect]:
    who = step["who"]
    return ([Expect(step["by"], g.REQUESTS, g.REVOCATION, who, bind=True)]
            + [Expect(a, g.APPROVES, g.REVOCATION, who) for a in step["approvers"]]
            + [Expect(cast.ca, g.ISSUES, g.REVOCATION, who)])


def _expect_nothing(_step: dict, _cast: Cast, _policy: Policy) -> list[Expect]:
    return []  # observable only through the next enrol step's switch


_EXPECTATIONS = {
    DO_UNLOCK: _expect_unlock,
    DO_ENROLL: _expect_enroll,
    DO_RELEASE: _expect_release,
    DO_REVOKE: _expect_revoke,
    DO_FAIL_PRIMARY: _expect_nothing,
    DO_RPC_CHECKS: _expect_nothing,
}


def expectations(step: dict, cast: Cast, policy: Policy) -> list[Expect]:
    """The sentences a script step must produce, in order."""
    build = _EXPECTATIONS.get(step["do"])
    if build is None:
        raise ValueError(f"unknown step {step['do']}")
    return build(step, cast, policy)


COUNTED = ((g.UNLOCKS, g.TOKEN), (g.ISSUES, g.CERT), (g.ISSUES, g.REVOCATION),
           (g.PUBLISHES, g.RELEASE), (g.SWITCHES, g.TOKEN))


def _matches(e: Expect, v: Verdict, ref: str | None, seen_actors: set[str]) -> bool:
    m = v.msg
    return (m.verb == e.verb and m.noun == e.noun and v.status == e.status
            and (e.actor is None or m.actor == e.actor)
            and (not e.any_of or m.actor in e.any_of)
            and (e.target is None or m.target == e.target)
            and (e.version is None or m.get(g.VERSION) == e.version)
            and (ref is None or e.bind or e.own_ref or m.ref == ref)
            and m.actor not in seen_actors)


def _scan(events: list[Verdict], cursor: int, e: Expect,
          ref: str | None) -> tuple[int, int, str | None]:
    """Consume events from ``cursor`` until ``e`` has matched ``e.count``
    distinct actors. Returns (matches found, new cursor, bound reference)."""
    found = 0
    seen_actors: set[str] = set()
    j = cursor
    while j < len(events) and found < e.count:
        v = events[j]
        if _matches(e, v, ref, seen_actors):
            found += 1
            seen_actors.add(v.msg.actor)
            if e.bind:
                ref = v.msg.ref
        j += 1
    return found, j, ref


def _shortfall(sno: int, step: dict, e: Expect, cursor: int, found: int) -> str:
    who = e.actor or "/".join(e.any_of) or "anyone"
    return (f"step {sno} ({step['do']}): expected {e.count}x "
            f"'{who} {e.verb} {e.noun}"
            f"{' for ' + e.target if e.target else ''}' ({e.status}) "
            f"after event {cursor}, found {found}")


def _check_step(sno: int, step: dict, events: list[Verdict], cursor: int, cast: Cast,
                policy: Policy, expected_counts: dict) -> tuple[int, str | None]:
    """Match one step's expectations as an ordered subsequence of the log."""
    ref = None
    for e in expectations(step, cast, policy):
        if (e.verb, e.noun) in COUNTED:
            expected_counts[(e.verb, e.noun)] += e.count
        found, nxt, ref = _scan(events, cursor, e, ref)
        if found < e.count:
            return cursor, _shortfall(sno, step, e, cursor, found)
        cursor = nxt
    return cursor, None


def _accepted_counts(events: list[Verdict]) -> dict:
    actual = dict.fromkeys(COUNTED, 0)
    for v in events:
        k = (v.msg.verb, v.msg.noun)
        if k in actual and v.ok:
            actual[k] += 1
    return actual


def check_conformance(history: list[tuple[str, str, Verdict]], script: list[dict],
                      cast: Cast, policy: Policy) -> list[str]:
    events = [v for _, _, v in history if v.msg is not None]
    cursor = 0
    expected_counts = dict.fromkeys(COUNTED, 0)
    for sno, step in enumerate(script, 1):
        cursor, error = _check_step(sno, step, events, cursor, cast, policy, expected_counts)
        if error:
            return [error]      # the first divergence explains everything after it
    actual = _accepted_counts(events)
    # Nothing extra may have been signed, even if every expected sentence is there.
    return [f"script expects {expected_counts[k]} accepted '{k[0]} {k[1]}' "
            f"but the log has {actual[k]}"
            for k in COUNTED if actual[k] != expected_counts[k]]
