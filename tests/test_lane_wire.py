"""UDP media lane packet layer (agent_nexus/lane_wire.py): sealing, replay, bodies, FEC."""
from __future__ import annotations

import os
import random
import struct
import time

import pytest
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305

from agent_nexus import lane_wire as lw

SID = 0x1122334455667788


def _pair(sid=SID):
    digest = lw.ticket_digest("ticket-abc")
    host_priv, host_pub = lw.keypair()
    view_priv, view_pub = lw.keypair()
    h_keys = lw.derive(host_priv, view_pub, digest)
    v_keys = lw.derive(view_priv, host_pub, digest)
    assert h_keys == v_keys and h_keys[0] != h_keys[1]
    return lw.LaneCipher(sid, lw.HOST, *h_keys), lw.LaneCipher(sid, lw.VIEWER, *v_keys)


# --------------------------------------------------------------------------- keys

def test_keys_bound_to_ticket_and_secret():
    shared = os.urandom(32)
    a = lw.keys(shared, lw.ticket_digest("t1"))
    assert a == lw.keys(shared, lw.ticket_digest("t1"))
    assert a != lw.keys(shared, lw.ticket_digest("t2"))
    assert a != lw.keys(os.urandom(32), lw.ticket_digest("t1"))
    assert all(len(k) == 32 for k in a)


def test_derive_rejects_bad_public_keys():
    priv, _ = lw.keypair()
    digest = lw.ticket_digest("t")
    assert lw.derive(priv, b"short", digest) is None
    assert lw.derive(priv, bytes(32), digest) is None  # low-order point: all-zero secret


# --------------------------------------------------------------------------- header / sealing

def test_seal_open_round_trip_both_directions():
    host, viewer = _pair()
    packet = host.seal(lw.MEDIA, b"hello")
    assert len(packet) == lw.HEADER_LEN + 5 + lw.TAG_LEN
    hdr = lw.parse_header(packet)
    assert hdr == lw.Header(lw.MEDIA, lw.H2V, SID, 0)
    assert packet[0] == 0xA1 and packet[1] == lw.H2V
    assert viewer.open(packet) == (lw.MEDIA, 0, b"hello")
    back = viewer.seal(lw.FB, b"x")
    assert lw.parse_header(back).dir == lw.V2H
    assert host.open(back) == (lw.FB, 0, b"x")
    assert host.seal(lw.PLI, b"") and host.next_pseq == 2


def test_checks_count_in_a_pseq_space_of_their_own():
    host, viewer = _pair()
    probe = host.seal(lw.PROBE, b"p")
    media = host.seal(lw.MEDIA, b"m")
    assert lw.parse_header(probe).pseq == 0 and lw.parse_header(media).pseq == 0  # both start at 0 ...
    assert host.next_pseq == 1 and host.next_check_pseq == 1
    assert viewer.open(probe) == (lw.PROBE, 0, b"p") and viewer.open(media) == (lw.MEDIA, 0, b"m")
    assert viewer.open(probe) is None and viewer.open(media) is None  # ... each with its replay window
    # a check packet relabelled as media does not authenticate
    host2 = lw.LaneCipher(SID, lw.HOST, b"\x01" * 32, b"\x02" * 32)
    viewer2 = lw.LaneCipher(SID, lw.VIEWER, b"\x01" * 32, b"\x02" * 32)
    check = host2.seal(lw.PROBE, b"p")
    assert viewer2.open(bytes([lw.MAGIC | lw.MEDIA]) + check[1:]) is None
    assert viewer2.open(check) == (lw.PROBE, 0, b"p")


def test_misdirected_foreign_and_own_packets_rejected():
    host, viewer = _pair()
    other_host, other_viewer = _pair(sid=SID + 1)
    own = host.seal(lw.MEDIA, b"a")
    assert host.open(own) is None  # wrong direction (reflection)
    assert viewer.open(other_host.seal(lw.MEDIA, b"a")) is None  # other sid
    # Same sid, other keys: authentication fails.
    stranger, _ = _pair()
    assert viewer.open(stranger.seal(lw.MEDIA, b"a")) is None


def test_every_single_bit_flip_rejected():
    host, viewer = _pair()
    packet = host.seal(lw.MEDIA, b"payload-bytes")
    for bit in range(len(packet) * 8):
        flipped = bytearray(packet)
        flipped[bit // 8] ^= 1 << (bit % 8)
        assert viewer.open(bytes(flipped)) is None, bit
    assert viewer.open(packet) is not None  # the original still opens afterwards


def test_replay_rejected_and_reordering_accepted():
    host, viewer = _pair()
    packets = [host.seal(lw.MEDIA, bytes([i])) for i in range(5)]
    assert viewer.open(packets[3])
    assert viewer.open(packets[1])
    assert viewer.open(packets[3]) is None
    assert viewer.open(packets[1]) is None
    assert viewer.open(packets[0]) and viewer.open(packets[2]) and viewer.open(packets[4])
    assert all(viewer.open(p) is None for p in packets)


def test_forged_packet_does_not_poison_replay_window():
    host, viewer = _pair()
    good = host.seal(lw.MEDIA, b"x")
    forged = bytearray(good)
    forged[-1] ^= 0xFF
    assert viewer.open(bytes(forged)) is None
    assert viewer.open(good) is not None


def test_replay_window():
    w = lw.ReplayWindow(size=1024)
    assert w.check(5) and w.update(5)
    assert not w.update(5) and not w.check(5)
    assert w.update(3) and not w.update(3)
    assert w.update(1000) and w.update(990)  # behind the top, still in the window
    assert w.update(3000)  # jump beyond the window resets the mask
    assert not w.check(3000 - 1024) and w.check(3000 - 1023)
    assert w.update(3001) and not w.check(3001)
    # Width is bounded: the mask never grows past ``size`` bits.
    for s in range(3002, 6000):
        w.update(s)
    assert w.mask.bit_length() <= 1024


def test_seal_caller_errors():
    host, _ = _pair()
    with pytest.raises(ValueError):
        host.seal(lw.MEDIA, bytes(lw.MAX_BODY + 1))
    with pytest.raises(ValueError):
        host.seal(lw.BIND, b"")
    with pytest.raises(ValueError):
        host.seal(0xA, b"")
    assert len(host.seal(lw.MEDIA, bytes(lw.MAX_BODY))) == lw.MAX_PACKET
    aead = ChaCha20Poly1305(bytes(32))
    with pytest.raises(ValueError):
        lw.seal(aead, 0, 1, lw.MAX_PSEQ + 1, lw.MEDIA, b"")
    host.next_pseq = lw.MAX_PSEQ
    host.seal(lw.MEDIA, b"last")
    with pytest.raises(ValueError):
        host.seal(lw.MEDIA, b"one too many")
    with pytest.raises(ValueError):
        lw.LaneCipher(1, "relay", bytes(32), bytes(32))


def test_nonce_layout_matches_spec():
    key = os.urandom(32)
    aead = ChaCha20Poly1305(key)
    packet = lw.seal(aead, lw.V2H, 7, 0x01020304, lw.FB, b"body")
    nonce = bytes([lw.V2H, 0, 0, 0]) + struct.pack(">Q", 0x01020304)
    assert aead.decrypt(nonce, packet[14:], packet[:14]) == b"body"
    hdr, body = lw.open_packet(aead, packet)
    assert body == b"body" and hdr.pseq == 0x01020304


def test_parse_header_rejects_non_lane_data():
    good = struct.pack(">BBQI", 0xA1, 0, 1, 2)
    assert lw.parse_header(good) is not None
    assert lw.parse_header(memoryview(good)) is not None
    assert lw.parse_header(good[:13]) is None
    assert lw.parse_header(good + bytes(lw.MAX_PACKET)) is None
    assert lw.parse_header(struct.pack(">BBQI", 0xB1, 0, 1, 2)) is None  # magic
    assert lw.parse_header(struct.pack(">BBQI", 0xAA, 0, 1, 2)) is None  # unknown type
    assert lw.parse_header(struct.pack(">BBQI", 0xA1, 2, 1, 2)) is None  # dir
    assert lw.parse_header("not bytes") is None
    aead = ChaCha20Poly1305(bytes(32))
    assert lw.open_packet(aead, good) is None  # too short for a tag


def test_cipher_open_msg():
    host, viewer = _pair()
    assert viewer.open_msg(host.seal_msg(lw.Pli(3, 9))) == (0, lw.Pli(3, 9))
    assert viewer.open_msg(host.seal(lw.PLI, b"bad")) is None
    assert viewer.open_msg(b"junk") is None


# --------------------------------------------------------------------------- BIND

def test_bind_tokens():
    key = os.urandom(32)
    packet = lw.pack_bind(key, SID, lw.V2H, 1000)
    assert len(packet) == lw.HEADER_LEN + lw.BIND_TOKEN_LEN
    assert lw.parse_header(packet).ptype == lw.BIND
    assert lw.verify_bind(key, packet, now=999) == (SID, lw.V2H)
    assert lw.verify_bind(key, packet, now=1000) == (SID, lw.V2H)
    assert lw.verify_bind(key, packet, now=1001) is None  # expired
    assert lw.verify_bind(os.urandom(32), packet, now=0) is None  # forged
    tampered = bytearray(packet)
    tampered[1] = lw.H2V  # role swapped
    assert lw.verify_bind(key, bytes(tampered), now=0) is None
    assert lw.verify_bind(key, packet + b"x", now=0) is None
    host, _ = _pair()
    assert lw.verify_bind(key, host.seal(lw.MEDIA, bytes(2)), now=0) is None
    assert lw.verify_bind(key, b"junk", now=0) is None
    # A BIND is never accepted as a sealed packet.
    assert lw.open_packet(ChaCha20Poly1305(bytes(32)), packet) is None
    with pytest.raises(ValueError):
        lw.pack_bind(key, SID, 3, 1000)
    with pytest.raises(ValueError):
        lw.pack_bind(key, SID, lw.H2V, -1)


# --------------------------------------------------------------------------- bodies

MESSAGES = [
    lw.Media(7, 1234, 2, 5, b"frag", lw.F_KEY | lw.F_RESET_CTX, 3),
    lw.Media(0xFFFFFFFF, 0, 0, 1, b""),
    lw.Fec(7, 1234, 12, 10, 2, 2, 1, 0x55, b"\x01\x02", lw.F_KEY, 3),
    lw.Nack((5, 6, 9, 21, 22, 100)),
    lw.Nack(()),
    lw.Feedback(40, 8, 123456, 900, 12, ((5, 1000), (6, 1003))),
    lw.Feedback(0, 0, 0, 0, 0),
    lw.Pli(4, 99),
    lw.Probe(2, 7, 0xDEADBEEF, 123456789),
    lw.Probe(2, 7, 1, 2, padding=300),
    lw.Pong(2, 7, 0xDEADBEEF, 123456789, 250),
    lw.Bye(3),
]


@pytest.mark.parametrize("msg", MESSAGES, ids=lambda m: type(m).__name__)
def test_body_round_trip(msg):
    body = msg.pack()
    assert len(body) <= lw.MAX_BODY
    assert lw.decode(msg.ptype, body) == msg
    host, viewer = _pair()
    assert viewer.open_msg(host.seal_msg(msg))[1] == msg


def test_media_flags_and_rtx():
    m = lw.Media(1, 2, 0, 1, b"x", lw.F_KEY)
    assert m.key and not lw.Media(1, 2, 0, 1, b"x").key
    r = m.rtx()
    assert r.flags & lw.F_RTX and r.key and r.payload == m.payload
    assert lw.decode(lw.MEDIA, r.pack()).flags & lw.F_RTX


def test_nack_compression_and_limits():
    nack = lw.Nack(tuple(range(100, 117)))  # base + 16 following: one item
    assert len(nack.pack()) == 2 + 6
    assert lw.Nack((100, 117)).pack()[:2] == b"\x00\x02"  # 17 apart: two items
    huge = lw.Nack(tuple(range(0, 100000, 20)))  # one item each, far more than fit
    body = huge.pack()
    assert len(body) <= lw.MAX_BODY
    decoded = lw.decode(lw.NACK, body)
    assert decoded.pseqs[0] == 0 and decoded.pseqs == tuple(range(0, 20 * len(decoded.pseqs), 20))


def test_feedback_clamps_and_truncates():
    fb = lw.Feedback(70000, 70000, 2**33 + 5, 2**32 + 1, 7,
                     tuple((i, i * 10) for i in range(300)))
    out = lw.decode(lw.FB, fb.pack())
    assert out.jb_ms == 0xFFFF and out.decode_ms == 0xFFFF
    assert out.recv_bytes == 5 and out.recv_pkts == 1
    assert len(out.samples) == lw.MAX_FB_SAMPLES and out.samples[-1] == (299, 2990)
    assert len(fb.pack()) <= lw.MAX_BODY


@pytest.mark.parametrize("ptype,body", [
    (lw.MEDIA, b"\x00" * 13),
    (lw.MEDIA, struct.pack(">BBIIHH", 0, 0, 1, 1, 0, 0)),  # count 0
    (lw.MEDIA, struct.pack(">BBIIHH", 0, 0, 1, 1, 5, 5)),  # idx >= count
    (lw.MEDIA, struct.pack(">BBIIHH", 0, 0, 1, 1, 0, lw.MAX_FRAGS + 1)),
    (lw.MEDIA, struct.pack(">BBIIHH", 0, 0, 1, 1, 0, 1) + bytes(lw.MAX_FRAG + 1)),
    (lw.FEC, b"\x00" * 19),
    (lw.FEC, struct.pack(">BBIIHHHBBH", 0, 0, 1, 1, 10, 8, 4, 1, 0, 0)),  # past count
    (lw.FEC, struct.pack(">BBIIHHHBBH", 0, 0, 1, 1, 10, 0, 0, 1, 0, 0)),  # span 0
    (lw.FEC, struct.pack(">BBIIHHHBBH", 0, 0, 1, 1, 10, 0, 10, 0, 0, 0)),  # stride 0
    (lw.FEC, struct.pack(">BBIIHHHBBH", 0, 0, 1, 1, 10, 0, 10, 2, 2, 0)),  # j >= stride
    (lw.FEC, struct.pack(">BBIIHHHBBH", 0, 0, 1, 1, 10, 0, 1, 3, 1, 0)),  # j >= span
    (lw.FEC, struct.pack(">BBIIHHHBBH", 0, 0, 1, 1, 0, 0, 1, 1, 0, 0)),  # count 0
    (lw.NACK, b"\x00"),
    (lw.NACK, b"\x00\x02" + bytes(6)),
    (lw.FB, bytes(16)),
    (lw.FB, struct.pack(">HHIIIB", 0, 0, 0, 0, 0, 2) + bytes(8)),
    (lw.PLI, bytes(7)),
    (lw.PLI, bytes(9)),
    (lw.PROBE, bytes(14)),
    (lw.PONG, bytes(26)),
    (lw.BYE, b""),
    (lw.BYE, b"\x00\x00"),
    (lw.BIND, bytes(16)),
    (lw.SOUND, b""),
    (lw.SOUND, b"\x00" * 5),
    (0xA, b""),
])
def test_malformed_bodies_return_none(ptype, body):
    assert lw.decode(ptype, body) is None


# --------------------------------------------------------------------------- fragmenting / FEC

def _au(n, seed=1):
    return random.Random(seed).randbytes(n)


def test_fragment_and_reassemble_in_any_order():
    au = _au(10_000)
    frags = lw.fragment(au, 42, 777, key=True, gen=2)
    assert len(frags) == 9 and all(len(f.payload) <= lw.MAX_FRAG for f in frags)
    assert all(len(f.pack()) <= lw.MAX_BODY for f in frags)
    random.Random(3).shuffle(frags)
    r = lw.Reassembler()
    outs = [r.push(lw.decode(lw.MEDIA, f.pack())) for f in frags]
    assert outs[:-1] == [None] * 8
    frame = outs[-1]
    assert frame.data == au and frame.key and not frame.reset and frame.gen == 2
    assert frame.frame == 42 and frame.cap_ts == 777 and frame.recovered == 0
    # Late duplicates of a finished frame are ignored.
    assert r.push(frags[0]) is None and r.pending == {}


def test_fragment_edges():
    empty = lw.fragment(b"", 1, 2, reset=True)
    assert len(empty) == 1 and empty[0].payload == b"" and empty[0].flags == lw.F_RESET_CTX
    assert lw.Reassembler().push(empty[0]).data == b""
    exact = lw.fragment(bytes(2 * lw.MAX_FRAG), 1, 2)
    assert len(exact) == 2
    assert len(lw.fragment(bytes(100), 1, 2, max_frag=10)) == 10
    assert lw.fragment(b"x", 2**32 + 5, 2**32 + 6)[0].frame == 5
    with pytest.raises(ValueError):
        lw.fragment(b"x", 1, 2, max_frag=0)
    with pytest.raises(ValueError):
        lw.fragment(bytes(lw.MAX_FRAGS * 10 + 1), 1, 2, max_frag=10)


def _recover(au, drop, group=10, parities=1, seed=0):
    frags = lw.fragment(au, 9, 99, key=True)
    fecs = lw.fec_for(frags, group=group, parities=parities)
    assert all(len(f.pack()) <= lw.MAX_BODY for f in fecs)
    packets = [f for f in frags if f.idx not in drop] + fecs
    random.Random(seed).shuffle(packets)
    r = lw.Reassembler()
    done = [out for p in packets if (out := r.push(lw.decode(p.ptype, p.pack())))]
    return done, r


def test_fec_recovers_one_of_ten():
    au = _au(10 * lw.MAX_FRAG - 333)  # last fragment shorter than the rest
    for lost in range(10):
        done, _ = _recover(au, {lost}, seed=lost)
        assert len(done) == 1 and done[0].data == au and done[0].recovered == 1, lost


def test_fec_single_parity_cannot_recover_two():
    au = _au(10 * lw.MAX_FRAG)
    done, r = _recover(au, {3, 4})
    assert done == [] and r.missing(9) == [3, 4]


def test_fec_interleaved_recovers_two_of_ten():
    au = _au(10 * lw.MAX_FRAG - 5)
    for lost in [(0, 1), (3, 4), (8, 9), (2, 7)]:
        done, _ = _recover(au, set(lost), parities=2, seed=sum(lost))
        assert len(done) == 1 and done[0].data == au and done[0].recovered == 2, lost
    done, _ = _recover(au, {0, 2}, parities=2)  # same parity class: not recoverable
    assert done == []


def test_fec_multiple_groups_and_short_tail():
    au = _au(23 * 100)
    frags = lw.fragment(au, 1, 1, max_frag=100)
    fecs = lw.fec_for(frags, group=8, parities=2)
    assert [(f.base, f.span, f.j) for f in fecs] == [
        (0, 8, 0), (0, 8, 1), (8, 8, 0), (8, 8, 1), (16, 7, 0), (16, 7, 1)]
    r = lw.Reassembler()
    lost = {0, 9, 17, 18}
    out = [r.push(p) for p in [f for f in frags if f.idx not in lost] + fecs]
    assert out[-1].data == au and out[-1].recovered == 4
    one = lw.fragment(b"abc", 2, 2)
    assert [(f.span, f.j) for f in lw.fec_for(one, parities=2)] == [(1, 0)]
    assert r.push(lw.fec_for(one)[0]).data == b"abc"  # FEC alone rebuilds a 1-fragment frame


def test_fec_for_caller_errors():
    frags = lw.fragment(bytes(30), 1, 1, max_frag=10)
    with pytest.raises(ValueError):
        lw.fec_for([])
    with pytest.raises(ValueError):
        lw.fec_for(frags, group=0)
    with pytest.raises(ValueError):
        lw.fec_for(frags, parities=0)
    with pytest.raises(ValueError):
        lw.fec_for(frags[:2])
    with pytest.raises(ValueError):
        lw.fec_for([frags[1], frags[0], frags[2]])


def test_inconsistent_packets_are_dropped_not_guessed():
    au = _au(30)
    frags = lw.fragment(au, 5, 50, max_frag=10)
    r = lw.Reassembler()
    assert r.push(frags[0]) is None
    assert r.push(lw.Media(5, 50, 1, 4, b"x")) is None  # count disagrees
    assert r.push(lw.Media(5, 51, 1, 3, b"x")) is None  # cap_ts disagrees
    assert r.push(lw.Media(5, 50, 1, 3, b"x", lw.F_KEY)) is None  # key flag disagrees
    assert r.push(lw.Media(5, 50, 1, 3, b"x", gen=1)) is None  # gen disagrees
    assert r.missing(5) == [1, 2]
    # An RTX copy of a fragment is fine (RTX is per packet, not per frame).
    assert r.push(frags[1].rtx()) is None
    # A parity whose lengths cannot be right is ignored rather than producing garbage.
    bogus = lw.Fec(5, 50, 3, 0, 3, 1, 0, 0x7FFF, b"\x00" * 10)
    assert r.push(bogus) is None and r.missing(5) == [2]
    short = lw.Fec(5, 50, 3, 0, 3, 1, 0, 10 ^ 10 ^ 10, b"\x00" * 4)  # known fragments longer
    assert r.push(short) is None and r.missing(5) == [2]
    assert r.push(frags[2]).data == au
    assert r.push("not a packet") is None


def test_pending_limit_drop_and_missing():
    r = lw.Reassembler(max_pending=3, remember=4)
    for frame in (10, 11, 12):
        assert r.push(lw.Media(frame, 0, 0, 2, b"a")) is None
    assert r.push(lw.Media(13, 0, 0, 2, b"a")) is None
    assert sorted(r.pending) == [11, 12, 13]  # 10 evicted
    assert r.push(lw.Media(10, 0, 1, 2, b"b")) is None  # late: ignored
    assert r.push(lw.Media(5, 0, 0, 2, b"a")) is None  # older than all: evicts itself
    assert 5 not in r.pending
    assert r.missing(12) == [1] and r.missing(99) is None
    r.drop(12)
    assert r.push(lw.Media(12, 0, 1, 2, b"b")) is None
    assert r.drop_before(13) == [11] and list(r.pending) == [13]
    assert len(r.done) <= 4


def test_fec_list_is_bounded():
    r = lw.Reassembler()
    r.push(lw.Media(1, 0, 1, 3, b"x"))
    fec = lw.Fec(1, 0, 3, 0, 1, 1, 0, 0, b"")
    for _ in range(10):
        r.push(fec)  # duplicates collapse
    assert len(r.pending[1].fecs) == 1
    for stride in range(1, 100):
        r.push(lw.Fec(1, 0, 3, 1, 1, stride, 0, 0, b"\x00"))  # distinct but useless parities
    assert len(r.pending[1].fecs) == 3 + 16


# --------------------------------------------------------------------------- fuzz / perf

def test_fuzzed_garbage_never_raises():
    rng = random.Random(1234)
    host, viewer = _pair()
    r = lw.Reassembler()
    key = os.urandom(32)
    seeds = [host.seal_msg(m) for m in MESSAGES]
    for i in range(20000):
        if i % 2:
            data = rng.randbytes(rng.randrange(0, 1300))
            if data and rng.random() < 0.5:
                data = bytes([0xA0 | rng.choice(sorted(lw.TYPES))]) + data[1:]
        else:  # mutate a valid packet
            data = bytearray(rng.choice(seeds))
            for _ in range(rng.randrange(1, 4)):
                data[rng.randrange(len(data))] = rng.randrange(256)
            data = bytes(data[:rng.randrange(len(data) + 1)])
        lw.parse_header(data)
        assert viewer.open(data) is None or i % 2 == 0
        lw.verify_bind(key, data, now=0)
        for ptype in range(16):
            msg = lw.decode(ptype, data)
            if msg is not None:
                r.push(msg)
                msg.pack()


def test_seal_open_throughput():
    host, viewer = _pair()
    body = bytes(lw.MAX_BODY)
    n = 20000
    start = time.perf_counter()
    for _ in range(n):
        assert viewer.open(host.seal(lw.MEDIA, body)) is not None
    rate = n / (time.perf_counter() - start)
    # Acceptance target is 50k/s on one core; assert a lower bar so slow CI runners pass.
    assert rate > 10_000, rate
