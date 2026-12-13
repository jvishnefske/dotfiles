"""Ceremony sentence grammar: lexer, table-driven LL(1) parser, canonical form.

Every ceremony message on IRC is one English-like sentence, for example::

    dev1 requests a cert #r-dev1-1 for dev1, with key 02ab...; signed 9f3c....
    secmgr approves the cert #r-dev1-1 for dev1; signed 77aa....
    ca issues the cert #r-dev1-1 for dev1, serial 7, with digest 5e...; signed ....

Grammar (EBNF; quoted strings are reserved words, UPPER are token classes)::

    Message  = IDENT Verb Article Noun REF Clauses Sig "."
    Verb     = "requests" | "approves" | "rejects" | "issues" | "submits"
             | "publishes" | "sends" | "unlocks" | "switches"
    Article  = "a" | "an" | "the" | (empty)
    Noun     = "cert" | "revocation" | "release" | "share" | "token"
    Clauses  = Comma Clause Clauses | (empty)
    Comma    = "," | (empty)
    Clause   = "for" IDENT | "serial" NUM | "version" VERSION
             | "with" With | "because" IDENT Words
    With     = "key" HEX | "digest" HEX | "secret" HEX
    Words    = IDENT Words | (empty)
    Sig      = ";" "signed" HEX | (empty)

The parse table is built from FIRST/FOLLOW sets at import time and building
it raises if any cell is claimed twice, so "this grammar is LL(1)" is checked
mechanically every time the module loads rather than asserted in a comment.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

# The vocabulary as named constants: every other module in the package speaks
# in these rather than in bare string literals, so a typo is a NameError here
# instead of a silently unmatched comparison there.
REQUESTS, APPROVES, REJECTS, ISSUES = "requests", "approves", "rejects", "issues"
SUBMITS, PUBLISHES = "submits", "publishes"
SENDS, UNLOCKS, SWITCHES = "sends", "unlocks", "switches"

CERT, REVOCATION, RELEASE, SHARE, TOKEN = "cert", "revocation", "release", "share", "token"

FOR, SERIAL, VERSION, WITH, BECAUSE = "for", "serial", "version", "with", "because"
KEY, DIGEST, SECRET = "key", "digest", "secret"

VERBS = (REQUESTS, APPROVES, REJECTS, ISSUES, SUBMITS,
         PUBLISHES, SENDS, UNLOCKS, SWITCHES)
ARTICLES = ("a", "an", "the")
NOUNS = (CERT, REVOCATION, RELEASE, SHARE, TOKEN)
CLAUSE_WORDS = (FOR, SERIAL, VERSION, WITH, BECAUSE)
WITH_WORDS = (KEY, DIGEST, SECRET)
RESERVED = frozenset(VERBS + ARTICLES + NOUNS + CLAUSE_WORDS + WITH_WORDS + ("signed",))

EPS = "ε"
EOF = "$"

MAX_SENTENCE = 400       # characters; a ceremony sentence never needs more
SIG_HEX_LEN = 128        # a P-256 raw (r||s) signature as hex

# Grammar: nonterminal -> list of productions (tuples of symbols).
# A symbol is a nonterminal name, a token class (IDENT, REF, HEX, NUM,
# VERSION), a punctuation literal, or a reserved word.
GRAMMAR: dict[str, list[tuple[str, ...]]] = {
    "Message": [("IDENT", "Verb", "Article", "Noun", "REF", "Clauses", "Sig", ".")],
    "Verb": [(v,) for v in VERBS],
    "Article": [(a,) for a in ARTICLES] + [()],
    "Noun": [(n,) for n in NOUNS],
    "Clauses": [("Comma", "Clause", "Clauses"), ()],
    "Comma": [(",",), ()],
    "Clause": [(FOR, "IDENT"), (SERIAL, "NUM"), (VERSION, "VERSION"),
               (WITH, "With"), (BECAUSE, "IDENT", "Words")],
    "With": [(KEY, "HEX"), (DIGEST, "HEX"), (SECRET, "HEX")],
    "Words": [("IDENT", "Words"), ()],
    "Sig": [(";", "signed", "HEX"), ()],
}
START = "Message"


class GrammarError(ValueError):
    """The message is not a sentence of the ceremony grammar."""


# --------------------------------------------------------------------------- lexer

WS = "ws"
WORD, PUNCT = "WORD", "PUNCT"

# One small anchored pattern per token class instead of a single alternation:
# each stays trivially readable, and taking the first that matches at the
# current offset is exactly the leftmost-alternative semantics one big
# alternation had, so the order below is the whole of the lexer's tie-breaking.
# HEX comes before VERSION and NUM, and all three before WORD, because a run
# of hex digits would otherwise be chopped up by the narrower classes; the
# trailing lookaheads keep a number from being split off an identifier, and
# keep an overlong word or reference from being split into two tokens with
# nothing between them (which the canonical form would then print as two
# words, the first of which can lex as HEX).
_TOKEN_RES: tuple[tuple[str, re.Pattern[str]], ...] = (
    (WS, re.compile(r"\s+")),
    ("REF", re.compile(r"#[a-z0-9][a-z0-9-]{0,47}(?![a-z0-9_-])")),
    ("HEX", re.compile(r"[0-9a-f]{32,256}(?![0-9a-z])")),
    ("VERSION", re.compile(r"\d{1,6}(?:\.\d{1,6}){1,3}(?![0-9a-z])")),
    ("NUM", re.compile(r"\d{1,12}(?![0-9a-z])")),
    (WORD, re.compile(r"[a-z][a-z0-9_-]{0,31}(?![a-z0-9_-])")),
    (PUNCT, re.compile(r"[,;.]")),
)


def _next_token(text: str, i: int) -> tuple[str, str]:
    """The token class and text matched at ``i``. Raises GrammarError."""
    for kind, rx in _TOKEN_RES:
        m = rx.match(text, i)
        if m:
            return kind, m.group()
    raise GrammarError(f"unexpected character {text[i]!r} at {i}")


@dataclass(frozen=True)
class Token:
    kind: str   # terminal symbol: IDENT/REF/HEX/NUM/VERSION, a reserved word, punctuation, or $
    value: str
    pos: int


def tokenize(text: str) -> list[Token]:
    if len(text) > MAX_SENTENCE:
        raise GrammarError(f"sentence longer than {MAX_SENTENCE} characters")
    out: list[Token] = []
    i = 0
    while i < len(text):
        kind, val = _next_token(text, i)
        if kind == WORD:
            kind = val if val in RESERVED else "IDENT"
        elif kind == PUNCT:
            kind = val
        if kind != WS:
            out.append(Token(kind, val, i))
        i += len(val)
    out.append(Token(EOF, "", len(text)))
    return out


# ----------------------------------------------------------- LL(1) table builder

def _is_nt(sym: str) -> bool:
    return sym in GRAMMAR


def _widen_first(first: dict[str, set[str]]) -> bool:
    """One fixed-point pass over FIRST; True when some set grew."""
    changed = False
    for nt, prods in GRAMMAR.items():
        for prod in prods:
            f = first_of_seq(prod, first)
            # Spelled with issuperset, not an inverted '<=': sets are only
            # partially ordered, so "not a subset" is not "a strict superset".
            if not first[nt].issuperset(f):
                first[nt] |= f
                changed = True
    return changed


def first_sets() -> dict[str, set[str]]:
    first: dict[str, set[str]] = {nt: set() for nt in GRAMMAR}
    growing = True
    while growing:
        growing = _widen_first(first)
    return first


def first_of_seq(seq: tuple[str, ...], first: dict[str, set[str]]) -> set[str]:
    out: set[str] = set()
    for sym in seq:
        if not _is_nt(sym):
            out.add(sym)
            return out
        out |= first[sym] - {EPS}
        if EPS not in first[sym]:
            return out
    out.add(EPS)
    return out


def _follow_from_prod(nt: str, prod: tuple[str, ...], first: dict[str, set[str]],
                      follow: dict[str, set[str]]) -> bool:
    """Propagate FOLLOW through one production; True when some set grew."""
    changed = False
    for i, sym in enumerate(prod):
        if not _is_nt(sym):
            continue
        rest = first_of_seq(prod[i + 1:], first)
        add = (rest - {EPS}) | (follow[nt] if EPS in rest else set())
        if not follow[sym].issuperset(add):
            follow[sym] |= add
            changed = True
    return changed


def _widen_follow(first: dict[str, set[str]], follow: dict[str, set[str]]) -> bool:
    changed = False
    for nt, prods in GRAMMAR.items():
        for prod in prods:
            # No short-circuiting: every production must run on every pass.
            changed = _follow_from_prod(nt, prod, first, follow) or changed
    return changed


def follow_sets(first: dict[str, set[str]]) -> dict[str, set[str]]:
    follow: dict[str, set[str]] = {nt: set() for nt in GRAMMAR}
    follow[START].add(EOF)
    growing = True
    while growing:
        growing = _widen_follow(first, follow)
    return follow


def lookaheads_of(nt: str, prod: tuple[str, ...], first: dict[str, set[str]],
                  follow: dict[str, set[str]]) -> set[str]:
    """The terminals that select ``prod`` for ``nt``."""
    f = first_of_seq(prod, first)
    return (f - {EPS}) | (follow[nt] if EPS in f else set())


def build_table() -> dict[tuple[str, str], tuple[str, ...]]:
    first = first_sets()
    follow = follow_sets(first)
    table: dict[tuple[str, str], tuple[str, ...]] = {}
    for nt, prods in GRAMMAR.items():
        for prod in prods:
            for la in lookaheads_of(nt, prod, first, follow):
                _claim(table, (nt, la), prod)
    return table


def _claim(table: dict[tuple[str, str], tuple[str, ...]], key: tuple[str, str],
           prod: tuple[str, ...]) -> None:
    if key in table and table[key] != prod:
        raise AssertionError(f"grammar is not LL(1): conflict at {key}: "
                             f"{table[key]} vs {prod}")
    table[key] = prod


TABLE = build_table()


@dataclass
class Node:
    sym: str
    children: list["Node | Token"] = field(default_factory=list)


Frame = tuple[str, "Node | None"]


def _shift(sym: str, tok: Token, parent: Node) -> None:
    """Consume one terminal, hanging it under its parent node."""
    if tok.kind != sym:
        raise GrammarError(f"expected {sym!r} at {tok.pos}, got {tok.value or 'end'!r}")
    parent.children.append(tok)


def _expand(sym: str, tok: Token, parent: Node | None, root: Node,
            stack: list[Frame]) -> None:
    """Replace a nonterminal with the production TABLE selects for the lookahead."""
    prod = TABLE.get((sym, tok.kind))
    if prod is None:
        raise GrammarError(f"unexpected {tok.value or 'end'!r} at {tok.pos} while reading {sym}")
    node = root if parent is None else Node(sym)
    if parent is not None:
        parent.children.append(node)
    for s in reversed(prod):
        stack.append((s, node))


def parse_tree(text: str) -> Node:
    """Predictive LL(1) parse driven only by TABLE. Raises GrammarError."""
    toks = tokenize(text)
    root = Node(START)
    pos = 0
    # Each stack entry carries the parent node the matched symbol is appended
    # to; the start symbol's "parent" is None, meaning it *is* the root.
    stack: list[Frame] = [(EOF, root), (START, None)]
    while stack:
        sym, parent = stack.pop()
        tok = toks[pos]
        if sym == EOF:
            if tok.kind != EOF:
                raise GrammarError(f"trailing input at {tok.pos}: {tok.value!r}")
            break
        if _is_nt(sym):
            _expand(sym, tok, parent, root, stack)
        else:
            _shift(sym, tok, parent)
            pos += 1
    return root


# ---------------------------------------------------------------------- AST

CLAUSE_ORDER = (FOR, SERIAL, VERSION, KEY, DIGEST, SECRET, BECAUSE)


@dataclass(frozen=True)
class Msg:
    actor: str
    verb: str
    article: str          # "" when omitted
    noun: str
    ref: str              # without the leading '#'
    clauses: tuple[tuple[str, str], ...]  # canonical order, unique keys
    sig: str = ""         # hex, "" when unsigned

    def get(self, key: str) -> str | None:
        for k, v in self.clauses:
            if k == key:
                return v
        return None

    @property
    def target(self) -> str | None:
        return self.get(FOR)

    def body(self) -> str:
        """Canonical sentence text without signature and final period."""
        parts = [self.actor, self.verb]
        if self.article:
            parts.append(self.article)
        parts += [self.noun, "#" + self.ref]
        s = " ".join(parts)
        for i, (k, v) in enumerate(self.clauses):
            s += " " if i == 0 else ", "
            s += f"with {k} {v}" if k in WITH_WORDS else f"{k} {v}"
        return s

    def wire(self) -> str:
        return self.body() + (f"; signed {self.sig}" if self.sig else "") + "."

    def with_sig(self, sig: str) -> "Msg":
        return Msg(self.actor, self.verb, self.article, self.noun, self.ref, self.clauses, sig)


def _leaves(n: Node | Token) -> list[Token]:
    if isinstance(n, Token):
        return [n]
    out: list[Token] = []
    for c in n.children:
        out += _leaves(c)
    return out


def _find(n: Node, sym: str) -> list[Node]:
    out = []
    for c in n.children:
        if isinstance(c, Node):
            if c.sym == sym:
                out.append(c)
            out += _find(c, sym)
    return out


def _clause_pair(cl: Node) -> tuple[str, str]:
    """One Clause subtree as a (key, value) pair."""
    lv = _leaves(cl)
    kw = lv[0].value
    if kw == WITH:                 # "with key HEX" -> ("key", HEX)
        return lv[1].value, lv[2].value
    if kw == BECAUSE:              # the reason is free words
        return BECAUSE, " ".join(t.value for t in lv[1:])
    return kw, lv[1].value


def _clauses(tree: Node) -> dict[str, str]:
    clauses: dict[str, str] = {}
    for cl in _find(tree, "Clause"):
        key, val = _clause_pair(cl)
        if key in clauses:
            raise GrammarError(f"clause {key!r} given twice")
        clauses[key] = val
    return clauses


def _first_leaf_value(n: Node) -> str:
    """Value of the single terminal under an optional one-token nonterminal."""
    leaves = _leaves(n)
    return leaves[0].value if leaves else ""


def parse(text: str) -> Msg:
    tree = parse_tree(text)
    # Message = IDENT Verb Article Noun REF Clauses Sig "."  -- always 8 children.
    actor_tok, verb_n, article_n, noun_n, ref_tok, _, sig_n, _ = tree.children
    clauses = _clauses(tree)
    sig_leaves = _leaves(sig_n)
    if actor_tok.value in RESERVED:
        raise GrammarError("actor name is a reserved word")
    ordered = tuple((k, clauses[k]) for k in CLAUSE_ORDER if k in clauses)
    m = Msg(actor_tok.value, _first_leaf_value(verb_n), _first_leaf_value(article_n),
            _first_leaf_value(noun_n), ref_tok.value[1:], ordered,
            sig_leaves[2].value if sig_leaves else "")
    # The canonical form adds the optional commas and single spaces back, so it
    # can be longer than the text it came from. Accepting such a sentence would
    # hand every caller a Msg whose own wire() does not parse.
    if len(m.wire()) > MAX_SENTENCE:
        raise GrammarError(f"canonical form longer than {MAX_SENTENCE} characters")
    return m


def make(actor: str, verb: str, noun: str, ref: str, article: str = "the", **clauses: str) -> Msg:
    """Build a canonical message; round-trips through the parser to prove it."""
    if "for_" in clauses:
        clauses["for"] = clauses.pop("for_")
    ordered = tuple((k, str(clauses[k])) for k in CLAUSE_ORDER if k in clauses and clauses[k] is not None)
    unknown = set(clauses) - set(CLAUSE_ORDER)
    if unknown:
        raise GrammarError(f"unknown clauses {unknown}")
    m = Msg(actor, verb, article, noun, ref.lstrip("#"), ordered)
    back = parse(m.wire())
    if back != m:
        raise GrammarError(f"message does not round-trip: {m.wire()!r}")
    return m


# Which clauses each (verb, noun) pair requires and allows. Anything else is
# rejected by the ledger even though it parses.
SCHEMA: dict[tuple[str, str], tuple[frozenset[str], frozenset[str]]] = {}


def _s(verb: str, noun: str, required: str, optional: str = "") -> None:
    SCHEMA[(verb, noun)] = (frozenset(required.split()), frozenset(optional.split()))


_s(REQUESTS, CERT, "for key")
_s(APPROVES, CERT, "for")
_s(REJECTS, CERT, "for", "because")
_s(ISSUES, CERT, "for serial digest")
_s(PUBLISHES, CERT, "digest")
_s(REQUESTS, REVOCATION, "for serial", "because")
_s(APPROVES, REVOCATION, "for serial")
_s(ISSUES, REVOCATION, "for serial digest")
_s(REQUESTS, SHARE, "key")
_s(SENDS, SHARE, "key secret")
_s(UNLOCKS, TOKEN, "")
_s(SWITCHES, TOKEN, "", "because")
_s(SUBMITS, RELEASE, "version digest")
_s(APPROVES, RELEASE, "digest")
_s(REJECTS, RELEASE, "digest", "because")
_s(PUBLISHES, RELEASE, "version digest")


def check_schema(m: Msg) -> str | None:
    rule = SCHEMA.get((m.verb, m.noun))
    if rule is None:
        return f"'{m.verb} {m.noun}' is not a ceremony action"
    req, opt = rule
    have = {k for k, _ in m.clauses}
    if not have.issuperset(req):
        return f"missing clauses {sorted(req - have)}"
    if have - req - opt:
        return f"unexpected clauses {sorted(have - req - opt)}"
    return None
