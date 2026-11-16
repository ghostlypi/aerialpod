"""End-to-end over a real socket: LanService listening, a peer dialling in.

The unit tests cover the handshake and the merge separately; this one checks
they are actually wired to each other — that a client holding the account key
gets through Qt's socket layer, is identified, and is handed a snapshot.
"""

from __future__ import annotations

import socket
import time

import pytest

from aerialpod.db import repo
from aerialpod.lan import crypto, discovery, pairing
from aerialpod.lan.protocol import Channel
from aerialpod.lan.service import LanService, plain_address

PORT = 47999
SECRET = b"a-shared-pairing-secret"
DEADLINE_SECS = 5


@pytest.fixture()
def service(fresh_db, qapp, monkeypatch):
    """A listening service holding a known pairing secret — no keyring touched."""
    monkeypatch.setattr(pairing, "secret", lambda: SECRET)
    repo.set_state("lan_port", PORT)
    repo.set_state("lan_scan_subnets", False)  # no sweeping from a test
    svc = LanService()
    svc.start_service()
    if svc._server is None:
        pytest.skip(f"port {PORT} unavailable in this environment")
    yield svc
    svc.stop_service()


PEER_ID = "0123456789abcdef0123456789abcdef"
PEER_PORT = 47998   # deliberately not the port the service listens on
PEER_IDENT = {"type": "ident", "device_id": PEER_ID, "caption": "pytest-peer",
              "port": PEER_PORT}


def converse(sock: socket.socket, channel: Channel, qapp, want: str) -> dict:
    """Drive both sides — Qt's loop and ours — until `want` arrives.

    Sends our ident the moment the channel comes up, the way a real peer does:
    the service stays quiet until it knows who it is talking to.
    """
    sock.settimeout(0.05)
    introduced = False
    deadline = time.monotonic() + DEADLINE_SECS
    while time.monotonic() < deadline:
        qapp.processEvents()
        if channel.established and not introduced:
            introduced = True
            channel.send(PEER_IDENT)
        out = channel.take_output()
        if out:
            sock.sendall(out)
        try:
            data = sock.recv(65536)
        except TimeoutError:
            continue
        if not data:
            raise AssertionError("peer closed the connection")
        for message in channel.feed(data):
            if message.get("type") == want:
                return message
    raise AssertionError(f"timed out waiting for {want!r}")


def dial(key: bytes) -> tuple[socket.socket, Channel]:
    channel = Channel("client", key)
    sock = socket.create_connection(("127.0.0.1", PORT), timeout=DEADLINE_SECS)
    channel.start()
    sock.sendall(channel.take_output())
    return sock, channel


def test_authenticated_peer_is_identified_and_sent_a_snapshot(service, qapp):
    sock, channel = dial(crypto.channel_key(SECRET))
    try:
        ident = converse(sock, channel, qapp, "ident")
        assert ident["device_id"] == repo.lan_device_id()
        assert ident["caption"]

        snapshot = converse(sock, channel, qapp, "snapshot")
        assert snapshot["v"] == 1
        assert {"intents", "settings", "positions"} <= set(snapshot)
    finally:
        sock.close()


def test_the_peer_is_remembered_for_next_time(service, qapp):
    """Discovery is expensive; a peer that has authenticated once should be
    reachable by a direct dial afterwards."""
    sock, channel = dial(crypto.channel_key(SECRET))
    try:
        converse(sock, channel, qapp, "snapshot")
        peers = repo.known_peers()
        assert [p["device_id"] for p in peers] == [PEER_ID]
        assert peers[0]["caption"] == "pytest-peer"
        # The peer said where it listens; assuming our own port would strand
        # any pair of machines configured differently.
        assert peers[0]["port"] == PEER_PORT
    finally:
        sock.close()


def test_an_unpaired_device_gets_nowhere(service, qapp):
    """Wrong key: the server must hang up rather than serve any state."""
    sock, channel = dial(crypto.channel_key(b"not-the-pairing-secret"))
    try:
        with pytest.raises(AssertionError, match="closed the connection|timed out"):
            converse(sock, channel, qapp, "ident")
        assert not channel.established
    finally:
        sock.close()


# ---------------------------------------------------------------- addresses


@pytest.mark.parametrize("reported,stored", [
    ("::ffff:192.168.1.24", "192.168.1.24"),   # IPv4 peer, dual-stack listener
    ("192.168.1.24", "192.168.1.24"),          # IPv4 peer, IPv4 listener
    ("fe80::1", "fe80::1"),                    # a real IPv6 peer is left alone
])
def test_peer_addresses_are_stored_in_one_form(reported, stored):
    """Otherwise the same machine looks like two peers depending on who dialled,
    and we open a second session on every retry only to drop it again."""
    assert plain_address(reported) == stored


def test_a_dialled_peer_matches_the_one_that_dialled_us(service, qapp):
    """The address recorded from an inbound connection has to be the same
    string we would dial, or reconnecting after a restart opens a duplicate."""
    sock, channel = dial(crypto.channel_key(SECRET))
    try:
        converse(sock, channel, qapp, "snapshot")
        assert repo.known_peers()[0]["address"] == "127.0.0.1"
    finally:
        sock.close()


# ---------------------------------------------------------------- late joiners


def test_a_window_opening_later_is_told_who_is_connected(service, qapp):
    """Peer links are established once and then just sit there, so a front end
    that starts afterwards never sees the connect event. It has to be able to
    ask, or Settings claims nothing is connected while sync works fine."""
    sock, channel = dial(crypto.channel_key(SECRET))
    try:
        converse(sock, channel, qapp, "snapshot")

        announced: list = []
        service.peersChanged.connect(announced.append)
        status: list = []
        service.statusChanged.connect(status.append)

        service.announce()
        qapp.processEvents()

        assert announced, "a window opening now would show no devices"
        assert [p["caption"] for p in announced[-1]] == ["pytest-peer"]
        assert status and "port" in status[-1].lower()
    finally:
        sock.close()


def test_announcing_with_no_peers_says_so(service, qapp):
    announced: list = []
    service.peersChanged.connect(announced.append)
    service.announce()
    qapp.processEvents()
    assert announced == [[]]


# ---------------------------------------------------------------- resync


def drain(sock: socket.socket, channel: Channel, qapp, secs: float = 0.6) -> list[dict]:
    """Everything the service sends us in the next `secs`, and nothing more.

    converse() waits for a message to arrive; this is its opposite — used to
    show that nothing arrives, which needs a bounded window rather than a
    deadline.
    """
    sock.settimeout(0.05)
    seen: list[dict] = []
    deadline = time.monotonic() + secs
    while time.monotonic() < deadline:
        qapp.processEvents()
        out = channel.take_output()
        if out:
            sock.sendall(out)
        try:
            data = sock.recv(65536)
        except TimeoutError:
            continue
        if data:
            seen.extend(channel.feed(data))
    return seen


def test_periodic_resync_says_nothing_when_nothing_changed(service, qapp):
    """A full snapshot is hundreds of KiB on a real library and costs the
    receiver a lookup per record. Re-sending an identical one every five
    minutes is pure waste, and on a phone it is waste paid in battery."""
    sock, channel = dial(crypto.channel_key(SECRET))
    try:
        converse(sock, channel, qapp, "snapshot")   # the one sent on connect

        service.resync_if_changed()
        assert [m["type"] for m in drain(sock, channel, qapp)] == []
    finally:
        sock.close()


def test_periodic_resync_sends_once_something_changes(service, qapp):
    sock, channel = dial(crypto.channel_key(SECRET))
    try:
        converse(sock, channel, qapp, "snapshot")
        service.resync_if_changed()
        assert not drain(sock, channel, qapp), "nothing changed yet"

        repo.set_podcast_setting(
            repo.upsert_podcast("https://example.com/feed.xml"), "playback_speed", 1.5)

        service.resync_if_changed()
        assert "snapshot" in [m["type"] for m in drain(sock, channel, qapp)]
    finally:
        sock.close()


def test_a_change_driven_push_never_checks_the_version(service, qapp):
    """replicated_version() is second-resolution, so an edit landing in the
    same second as the last push would read as 'no change'. The change-driven
    path must therefore send unconditionally — only the timer may skip."""
    sock, channel = dial(crypto.channel_key(SECRET))
    try:
        converse(sock, channel, qapp, "snapshot")
        service.broadcast_snapshot()
        assert "snapshot" in [m["type"] for m in drain(sock, channel, qapp)]

        service.broadcast_snapshot()   # again, still nothing changed
        assert "snapshot" in [m["type"] for m in drain(sock, channel, qapp)]
    finally:
        sock.close()


# ------------------------------------------------------------ addresses by hand


@pytest.mark.parametrize("typed, stored", [
    ("192.168.29.227", "192.168.29.227"),
    ("  10.0.0.2 ", "10.0.0.2"),
    ("127.0.0.1", "127.0.0.1"),
    ("223.255.255.255", "223.255.255.255"),
])
def test_ipv4_addresses_are_accepted(typed, stored):
    assert discovery.parse_ipv4(typed) == stored


@pytest.mark.parametrize("typed", [
    "192.168.1.29:227",      # the one that started this: a typo'd address and port
    "192.168.29.227:47722",  # address and port in the address box
    "192.168.1",             # too few octets
    "192.168.1.2.3",         # too many
    "192.168.1.256",         # out of range
    "192.168.01.2",          # leading zero — octal to some resolvers
    "0.0.0.0",               # "this network", not a peer
    "224.0.0.1",             # multicast
    "255.255.255.255",       # broadcast
    "pi-desktop.local",      # hostnames are not addresses
    "fe80::1",               # IPv6 is out of scope
    "1.2.3.-4",
    "1.2.3.4 5",
    "",
])
def test_anything_else_is_refused(typed):
    assert discovery.parse_ipv4(typed) is None


def test_a_malformed_address_is_never_stored(service, qapp):
    service.add_peer("192.168.1.29:227", 47722)
    service.add_peer("192.168.29.227", 70000)
    assert repo.manual_peers() == []


def test_a_good_address_is_stored_clean(service, qapp):
    service.add_peer(" 192.168.29.227 ", 47722)
    assert repo.manual_peers() == [("192.168.29.227", 47722)]


def test_a_malformed_address_saved_earlier_is_not_dialled(service, qapp, monkeypatch):
    repo.add_manual_peer("192.168.1.29:227", 47722)
    repo.add_manual_peer("127.0.0.1", 9)
    dialled = []
    monkeypatch.setattr(service, "_connect_to", lambda a, p: dialled.append((a, p)))
    service._connect_known_peers()
    assert dialled == [("127.0.0.1", 9)]


# ------------------------------------------------------------ discovery


def test_the_sweep_skips_peers_already_connected():
    probed = []

    def fake_probe(address, port, timeout):
        probed.append(address)
        return True

    import aerialpod.lan.discovery as d
    original = d.probe
    d.probe = fake_probe
    try:
        found = d.sweep(47722, ["10.0.0.2", "10.0.0.3", "10.0.0.4"],
                        exclude=frozenset({"10.0.0.3"}))
    finally:
        d.probe = original
    assert sorted(probed) == ["10.0.0.2", "10.0.0.4"]
    assert sorted(found) == ["10.0.0.2", "10.0.0.4"]


def test_the_sweep_runs_often_enough_to_find_a_phone_quickly():
    from aerialpod.lan import service as svc
    assert svc.DISCOVERY_INTERVAL_MS <= 60_000
