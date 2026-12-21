"""Bounded receiver-side aggregation. Synthetic sequence IDs and timing only."""
import unittest
from agent_nexus.vnc_cadence import FenceCadence

class ViewerFenceTests(unittest.TestCase):
    def test_optional_schema_bounds_and_route_reset(self):
        c = FenceCadence()
        for value in (None, {}, [True, 0, None], [1, 0, [0, 2, 0, 1, 4]], [1, 0, [0, 2, 0, 0, 1]], [1,1,[0,0,0,0,0]]):
            c.viewer_probe(value)
        self.assertNotIn("viewer_fence", c.report(0))
        c.confirmed(0, 2.3, 0xfffffffe); c.confirmed(.1, .080, 0)
        c.viewer_probe([2,0,[0xfffffffe, 1200, 1, 1, 1000]])
        c.viewer_probe([3,3,None])
        self.assertEqual(c.report(1)["viewer_fence"], {"seen":5,"unknown_tail":3,
                          "max_local_example":[0xfffffffe,1200,1,1,1000,2300]})
        c.boundary()
        self.assertNotIn("viewer_fence", c.report(1))
        c.viewer_probe([1,0,[0,100,1,2,30]])
        self.assertIsNone(c.report(1)["viewer_fence"]["max_local_example"][-1])

    def test_recent_receipts_bounded_and_unknown_is_not_zero(self):
        c=FenceCadence()
        for i in range(300): c.confirmed(i*.01, .042, i)
        self.assertEqual(len(c.receipts),256)
        c.viewer_probe([1,0,[0,400,0,0,0]])
        self.assertIsNone(c.report(4)["viewer_fence"]["max_local_example"][-1])
        pack=[1,0,[299,2000,1,0,0]]
        c.viewer_probe(pack); pack[2][1]=123
        self.assertEqual(c.report(4)["viewer_fence"]["max_local_example"], [299,2000,1,0,0,42])
