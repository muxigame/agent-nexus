"""Deterministic LaneReceiver gap regression; use with the candidate source."""
import unittest
from agent_nexus import lane
from agent_nexus import lane_wire as wire

G=7
T=20.
def media(f, payload=b'payload', *, key=False, max_frag=wire.MAX_FRAG):
    return wire.fragment(payload,f,0,key=key,gen=G,max_frag=max_frag)
def push(r,seq,pkt,at):
    r.on_packet(seq,pkt,64,T+at)
def receiver():
    r=lane.LaneReceiver(gen=G,now=T)
    r.set_rtt(.002,.001)
    return r
def missing_pair(start=4,seq=100):
    r=receiver()
    push(r,seq,media(start,key=True)[0],0)
    push(r,seq+2,media(start+2)[0],.016)
    return r

class TestWholeAuGap(unittest.TestCase):
    def test_complete_neighbors_do_not_discard_unseen_au(self):
        r=missing_pair()
        self.assertEqual(r.next,5)
        self.assertIn(6,r.ready)
        self.assertIn(5,r.meta)
        self.assertFalse(r._settled(101))
        self.assertEqual(r._nacks(T+.030),[101])
        self.assertEqual(r.stats['nacked'],1)

    def test_real_fec_reassembly_remains_settled(self):
        r=receiver()
        push(r,100,media(4,key=True)[0],0)
        frags=media(5,b'abcd',max_frag=2)
        push(r,102,frags[1],.010)
        parity,=wire.fec_for(frags)
        push(r,103,parity,.011)
        self.assertEqual(r.stats['recovered'],1)
        self.assertEqual([(f.frame,f.data) for f in r.pop_frames()],[(4,b'payload'),(5,b'abcd')])
        self.assertTrue(r._settled(101))
        self.assertEqual(r._nacks(T+.030),[])

    def test_reorder_just_inside_holdoff_is_not_nacked(self):
        r=missing_pair()
        self.assertEqual(r._nacks(T+.019),[])
        push(r,101,media(5)[0],.020)
        self.assertEqual([f.frame for f in r.pop_frames()],[4,5,6])
        self.assertEqual(r._nacks(T+.035),[])
        self.assertFalse(r.key_wanted)

    def test_expired_gap_still_waits_for_new_key(self):
        r=missing_pair()
        r._advance(T+.20)
        self.assertTrue(r.need_key and r.key_wanted)
        self.assertEqual(r.stats['missed'],1)
        self.assertEqual(r._nacks(T+.20),[])
        self.assertEqual([f.frame for f in r.pop_frames()],[4])

    def test_extended_packet_sequence_across_wire_boundary(self):
        r=missing_pair(start=0xfffffffc,seq=0xffffffff)
        self.assertEqual(r.next,0xfffffffd)
        self.assertEqual(r._nacks(T+.030),[0x100000000])
        push(r,0x100000000,media(0xfffffffd)[0],.034)
        self.assertEqual([f.frame for f in r.pop_frames()],[0xfffffffc,0xfffffffd,0xfffffffe])
        self.assertEqual(r._nacks(T+.039),[])

    def test_frame_zero_and_no_evidence_guard(self):
        r=missing_pair(start=0,seq=1)
        self.assertEqual(r._nacks(T+.030),[2])
        clean=receiver()
        self.assertFalse(clean._settled(0))
