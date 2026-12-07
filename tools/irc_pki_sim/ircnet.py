"""Minimal logged IRC server and client (asyncio, RFC 1459 subset).

Server: NICK, USER, JOIN, PART, PRIVMSG, PING, QUIT. Every PRIVMSG to a channel
is appended to the hash-chained log *before* it is relayed, and it is relayed
to every member including the sender (echo-message), all inside one event-loop
step, so every client observes channel traffic in exactly log order.
"""

from __future__ import annotations

import asyncio
import re

from ledger import CMD_JOIN, CMD_PART, CMD_PRIVMSG, CMD_QUIT, LogWriter

NICK_RE = re.compile(r"^[a-z][a-z0-9_-]{0,15}$")
CHAN_RE = re.compile(r"^#[a-z0-9_-]{1,32}$")
MAX_LINE = 512
SERVER = "pki.local"
CRLF = "\r\n"
LOOPBACK = "127.0.0.1"

# Client-to-server commands that are not themselves logged.
CMD_NICK, CMD_USER, CMD_PING = "NICK", "USER", "PING"

# The numerics this server speaks, by their RFC 1459 names.
RPL_WELCOME, RPL_NAMREPLY, RPL_ENDOFNAMES = "001", "353", "366"
ERR_NOSUCHCHANNEL, ERR_CANNOTSENDTOCHAN = "403", "404"
ERR_INPUTTOOLONG, ERR_UNKNOWNCOMMAND, ERR_NOTREGISTERED = "417", "421", "451"
ERR_ERRONEUSNICKNAME, ERR_NICKNAMEINUSE = "432", "433"


def _prefix(nick: str) -> str:
    """The ``:nick!user@host`` prefix the server stamps on relayed messages."""
    return f":{nick}!{nick}@{SERVER}"


class _Session:
    """One connected client: its writer, its nick and whether it registered."""

    def __init__(self, writer: asyncio.StreamWriter):
        self.writer = writer
        self.nick: str | None = None
        self.registered = False

    def raw(self, line: str) -> None:
        self.writer.write((line + CRLF).encode())

    def reply(self, code: str, text: str) -> None:
        self.raw(f":{SERVER} {code} {self.nick or '*'} {text}")


class IrcServer:
    def __init__(self, log_path: str, host: str = LOOPBACK, port: int = 0):
        self.log = LogWriter(log_path)
        self.host, self.port = host, port
        self.clients: dict[str, asyncio.StreamWriter] = {}
        self.channels: dict[str, set[str]] = {}
        self.server: asyncio.base_events.Server | None = None

    async def start(self) -> int:
        self.server = await asyncio.start_server(self._handle, self.host, self.port,
                                                 limit=MAX_LINE * 2)
        self.port = self.server.sockets[0].getsockname()[1]
        return self.port

    async def stop(self) -> None:
        if self.server:
            self.server.close()
            # close() only schedules connection_lost, and there is no await in
            # this loop, so the handlers that remove entries from clients
            # cannot run until after it: iterating the dict directly is safe.
            for w in self.clients.values():
                w.close()
            await self.server.wait_closed()
        self.log.close()

    def _send(self, nick: str, line: str) -> None:
        w = self.clients.get(nick)
        if w is not None and not w.is_closing():
            try:
                w.write((line + CRLF).encode())
            except OSError:
                pass

    def _broadcast(self, chan: str, line: str) -> None:
        for member in sorted(self.channels.get(chan, ())):
            self._send(member, line)

    # ------------------------------------------------------------- commands
    def _cmd_nick(self, s: _Session, rest: str) -> None:
        want = rest.strip().lstrip(":")
        if not NICK_RE.match(want):
            s.reply(ERR_ERRONEUSNICKNAME, f"{want} :Erroneous nickname")
        elif want in self.clients:
            s.reply(ERR_NICKNAMEINUSE, f"{want} :Nickname is already in use")
        elif s.nick is None:
            s.nick = want
            self.clients[want] = s.writer

    def _cmd_join(self, s: _Session, rest: str) -> None:
        chan = rest.strip()
        if not CHAN_RE.match(chan):
            s.reply(ERR_NOSUCHCHANNEL, f"{chan} :No such channel")
            return
        members = self.channels.setdefault(chan, set())
        if s.nick not in members:
            members.add(s.nick)
            self.log.append(CMD_JOIN, s.nick, chan, "")
            self._broadcast(chan, f"{_prefix(s.nick)} {CMD_JOIN} {chan}")
        s.reply(RPL_NAMREPLY, f"= {chan} :{' '.join(sorted(members))}")
        s.reply(RPL_ENDOFNAMES, f"{chan} :End of /NAMES list.")

    def _cmd_part(self, s: _Session, rest: str) -> None:
        chan = rest.split(" ")[0]
        if s.nick in self.channels.get(chan, ()):
            self.log.append(CMD_PART, s.nick, chan, "")
            self._broadcast(chan, f"{_prefix(s.nick)} {CMD_PART} {chan}")
            self.channels[chan].discard(s.nick)

    def _cmd_privmsg(self, s: _Session, rest: str) -> None:
        target, _, text = rest.partition(" :")
        if target not in self.channels or s.nick not in self.channels[target]:
            s.reply(ERR_CANNOTSENDTOCHAN, f"{target} :Cannot send to channel")
            return
        if any(ord(c) < 0x20 for c in text):
            s.reply(ERR_INPUTTOOLONG, ":Control characters are not allowed")
            return
        # Logged before it is relayed, so the log order *is* the observed order.
        self.log.append(CMD_PRIVMSG, s.nick, target, text)
        self._broadcast(target, f"{_prefix(s.nick)} {CMD_PRIVMSG} {target} :{text}")

    def _dispatch(self, s: _Session, line: str) -> bool:
        """Run one command; False means the client asked to quit."""
        cmd, _, rest = line.partition(" ")
        cmd = cmd.upper()
        if cmd == CMD_NICK:
            self._cmd_nick(s, rest)
        elif cmd == CMD_USER and s.nick and not s.registered:
            s.registered = True
            s.reply(RPL_WELCOME, f":Welcome to the ceremony network {s.nick}")
        elif cmd == CMD_PING:
            s.raw(f":{SERVER} PONG {SERVER} {rest}")
        elif not s.registered:
            s.reply(ERR_NOTREGISTERED, ":You have not registered")
        elif cmd == CMD_JOIN:
            self._cmd_join(s, rest)
        elif cmd == CMD_PART:
            self._cmd_part(s, rest)
        elif cmd == CMD_PRIVMSG:
            self._cmd_privmsg(s, rest)
        elif cmd == CMD_QUIT:
            return False
        else:
            s.reply(ERR_UNKNOWNCOMMAND, f"{cmd} :Unknown command")
        return True

    # ------------------------------------------------------------ connection
    async def _lines(self, reader: asyncio.StreamReader, s: _Session):
        """Yield each usable line; stop on EOF, an overlong read or an error."""
        while True:
            try:
                raw = await reader.readuntil(b"\n")
            except asyncio.LimitOverrunError:
                s.reply(ERR_INPUTTOOLONG, ":Input line was too long")
                return
            except (asyncio.IncompleteReadError, OSError):
                return
            if len(raw) > MAX_LINE:
                s.reply(ERR_INPUTTOOLONG, ":Input line was too long")
                continue
            try:
                line = raw.decode("utf-8").rstrip(CRLF)
            except UnicodeDecodeError:
                continue
            if line:
                yield line

    async def _handle(self, reader: asyncio.StreamReader,
                      writer: asyncio.StreamWriter) -> None:
        s = _Session(writer)
        try:
            async for line in self._lines(reader, s):
                if not self._dispatch(s, line):
                    break
                await writer.drain()
        except OSError:
            pass
        finally:
            self._disconnect(s)

    def _disconnect(self, s: _Session) -> None:
        """Part the nick from every channel it joined and drop the connection."""
        if s.nick and self.clients.get(s.nick) is s.writer:
            for chan, members in self.channels.items():
                if s.nick in members:
                    members.discard(s.nick)
                    self.log.append(CMD_QUIT, s.nick, chan, "")
                    self._broadcast(chan, f"{_prefix(s.nick)} {CMD_QUIT} :bye")
            del self.clients[s.nick]
        try:
            s.writer.close()
        except OSError:
            pass


class IrcClient:
    """Joins one channel and yields (nick, text) for every PRIVMSG there."""

    def __init__(self, nick: str, channel: str):
        self.nick, self.channel = nick, channel
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None

    async def connect(self, host: str, port: int) -> None:
        self.reader, self.writer = await asyncio.open_connection(host, port, limit=MAX_LINE * 2)
        self._raw(f"{CMD_NICK} {self.nick}")
        self._raw(f"{CMD_USER} {self.nick} 0 * :{self.nick}")
        await self._wait_for(f" {RPL_WELCOME} ")
        self._raw(f"{CMD_JOIN} {self.channel}")
        await self._wait_for(f" {RPL_ENDOFNAMES} ")

    def _raw(self, line: str) -> None:
        data = (line + CRLF).encode()
        if len(data) > MAX_LINE:
            raise ValueError(f"IRC line too long ({len(data)} bytes)")
        self.writer.write(data)

    async def _wait_for(self, marker: str) -> None:
        while True:
            line = (await self.reader.readline()).decode()
            if not line:
                raise ConnectionError("server closed the connection")
            if marker in line:
                return
            if f" {ERR_NICKNAMEINUSE} " in line or f" {ERR_ERRONEUSNICKNAME} " in line:
                raise ConnectionError(line.strip())

    async def say(self, text: str) -> None:
        self._raw(f"{CMD_PRIVMSG} {self.channel} :{text}")
        await self.writer.drain()

    async def messages(self):
        while True:
            line = await self.reader.readline()
            if not line:
                return
            line = line.decode("utf-8", "replace").rstrip(CRLF)
            if line.startswith(CMD_PING):
                self._raw("PONG" + line[len(CMD_PING):])
                continue
            if not line.startswith(":"):
                continue
            prefix, _, rest = line[1:].partition(" ")
            cmd, _, args = rest.partition(" ")
            if cmd == CMD_PRIVMSG:
                target, _, text = args.partition(" :")
                if target == self.channel:
                    yield prefix.split("!")[0], text

    async def close(self) -> None:
        if self.writer:
            try:
                self._raw(f"{CMD_QUIT} :done")
                await self.writer.drain()
            except (ConnectionError, RuntimeError):
                pass
            self.writer.close()
