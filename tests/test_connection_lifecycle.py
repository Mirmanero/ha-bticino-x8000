"""Offline tests: background tasks of XOpenConnection across reconnections.

A fake stream pair replaces the socket; no network or thermostat is involved.
"""
import asyncio
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from test_resume_automatic import modules  # noqa: F401  (fixture)


class FakeLink:
    """One fake TCP session: answers every command unless muted."""

    def __init__(self):
        self.incoming = asyncio.Queue()
        self.closed = False
        self.mute = False
        self.keepalives = 0

    # StreamReader side
    async def read(self, _size):
        return await self.incoming.get()

    # StreamWriter side
    def write(self, raw):
        text = raw.decode()
        if "device_keep_alive" in text:
            self.keepalives += 1
        if self.mute:
            return
        seq = re.findall(r'SeqID ID="([^"]*)"', text)[0]
        self.incoming.put_nowait((
            '<OWNMsg Profile="V3"><Payload><Service TYPE="RSP" />'
            f'<SeqID ID="{seq}" Progress="0" /><Address WHO="4" WHERE="" />'
            '<ActionID>AckMsg</ActionID><ParamList /></Payload></OWNMsg>').encode())

    async def drain(self):
        pass

    def is_closing(self):
        return self.closed

    def close(self):
        if not self.closed:
            self.closed = True
            self.incoming.put_nowait(b"")

    async def wait_closed(self):
        pass

    def drop(self):
        """The remote end closes the session."""
        self.incoming.put_nowait(b"")


def make_connection(m, monkeypatch):
    monkeypatch.setattr(m.connection, "KEEPALIVE_INTERVAL", 0.01)
    monkeypatch.setattr(m.connection, "KEEPALIVE_TIMEOUT", 0.02)
    monkeypatch.setattr(m.connection, "RECONNECT_BASE_DELAY", 0.01)
    conn = m.connection.XOpenConnection("offline.invalid", password="0")
    links = []

    async def fake_connect():
        link = FakeLink()
        links.append(link)
        conn._reader = conn._writer = link
        conn._buffer = ""
        conn._authenticated = True

    conn._do_connect = fake_connect
    return conn, links


def background_tasks(conn):
    """Live reader/keep-alive tasks of this connection, by coroutine name."""
    names = {"reader": 0, "keepalive": 0}
    for task in asyncio.all_tasks():
        coro = task.get_coro()
        frame = getattr(coro, "cr_frame", None)
        if frame is None or frame.f_locals.get("self") is not conn:
            continue
        name = getattr(coro, "__name__", "")
        if name == "_reader_loop":
            names["reader"] += 1
        elif name == "_keepalive_loop":
            names["keepalive"] += 1
    return names


async def wait_for(predicate, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.005)


def test_reconnect_after_remote_close_keeps_one_task_of_each_kind(modules, monkeypatch):
    async def scenario():
        conn, links = make_connection(modules, monkeypatch)
        disconnects = []
        conn.on_disconnect(lambda: disconnects.append(1))
        await conn.connect()
        try:
            for round_number in range(1, 4):
                links[-1].drop()
                await wait_for(lambda n=round_number: len(links) == n + 1 and conn.authenticated)
                await wait_for(lambda: links[-1].keepalives >= 2)
                assert background_tasks(conn) == {"reader": 1, "keepalive": 1}
                assert len(disconnects) == round_number
        finally:
            await conn.disconnect()
        await asyncio.sleep(0.05)
        assert background_tasks(conn) == {"reader": 0, "keepalive": 0}

    asyncio.run(scenario())


def test_reconnect_after_keepalive_failures_keeps_one_task_of_each_kind(modules, monkeypatch):
    async def scenario():
        conn, links = make_connection(modules, monkeypatch)
        disconnects = []
        conn.on_disconnect(lambda: disconnects.append(1))
        await conn.connect()
        try:
            links[-1].mute = True  # session stays open but stops answering
            await wait_for(lambda: len(links) == 2 and conn.authenticated)
            await wait_for(lambda: links[-1].keepalives >= 2)
            assert links[0].closed
            assert background_tasks(conn) == {"reader": 1, "keepalive": 1}
            assert len(disconnects) == 1
        finally:
            await conn.disconnect()
        await asyncio.sleep(0.05)
        assert background_tasks(conn) == {"reader": 0, "keepalive": 0}

    asyncio.run(scenario())


NACK = ('<OWNMsg Profile="V3"><Payload><Service TYPE="RSP" /><SeqID ID="0" Progress="0" />'
        '<Address></Address><ActionID>NackMsg</ActionID><ParamList /></Payload></OWNMsg>')


def failing_session(m, monkeypatch, replies):
    """A session that is accepted at TCP level but never authenticates."""
    monkeypatch.setattr(m.connection, "AUTH_TIMEOUT", 0.05)
    link = FakeLink()
    link.mute = True
    for reply in replies:
        link.incoming.put_nowait(reply)

    async def fake_open_connection(_host, _port):
        return link, link

    monkeypatch.setattr(asyncio, "open_connection", fake_open_connection)
    return m.connection.XOpenConnection("offline.invalid", password="0"), link


def assert_connect_fails_and_closes(m, monkeypatch, replies, error):
    async def scenario():
        conn, link = failing_session(m, monkeypatch, replies)
        try:
            await conn.connect()
        except error:
            pass
        else:
            raise AssertionError("connect() should have failed")
        assert link.closed
        assert conn._writer is None and conn._reader is None
        assert not conn.connected
        assert background_tasks(conn) == {"reader": 0, "keepalive": 0}

    asyncio.run(scenario())


def test_rejected_handshake_closes_the_socket(modules, monkeypatch):
    assert_connect_fails_and_closes(
        modules, monkeypatch, [b"*#*1##", NACK.encode()],
        modules.connection.AuthenticationError)


def test_silent_peer_closes_the_socket(modules, monkeypatch):
    assert_connect_fails_and_closes(
        modules, monkeypatch, [], modules.connection.ConnectionError)


def test_peer_hanging_up_during_handshake_closes_the_socket(modules, monkeypatch):
    assert_connect_fails_and_closes(
        modules, monkeypatch, [b"*#*1##", b""], modules.connection.ConnectionError)
