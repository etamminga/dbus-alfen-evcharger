"""Checks every S2 message the driver sends against the official schema (s2-python).
Skipped when s2-python is not installed: pip install s2-python (Python >= 3.11)."""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_s2_rm import CEM, Harness  # noqa: E402

try:
    from s2python.s2_parser import S2Parser
except ImportError:
    S2Parser = None


@unittest.skipIf(S2Parser is None, 's2-python not installed')
class S2SchemaTest(unittest.TestCase):
    def test_all_sent_messages_are_valid(self):
        h = Harness()
        h.poll(amps=(8, 8, 8))
        h.establish()
        h.instruct('10A')
        h.instruct('14A')
        h.clock.t += 121
        h.instruct('Standby')
        for _ in range(6):
            h.poll(amps=(10, 0, 0))      # single-phase car -> new system description
        for kw in ({'car': False}, {'car': True, 'plugged': True},
                   {'max_current': 0},   # Standby-only system description
                   {}):
            h.rm.keepalive(CEM)
            h.poll(**kw)
        self.assertTrue(h.rm.active)
        h.rm.keepalive(CEM)
        h.instruct('8A', delay=10, abnormal=True)   # scheduled instruction
        h.clock.t += 10
        h.rm.tick()
        h.rm.disconnect(CEM)

        seen = set()
        for kind, _, payload in h.sent:
            if kind != 'Message':
                continue
            seen.add(payload['message_type'])
            with self.subTest(payload['message_type']):
                S2Parser.parse_as_any_message(json.dumps(payload))
        self.assertTrue({'Handshake', 'ReceptionStatus', 'ResourceManagerDetails',
                         'OMBC.SystemDescription', 'OMBC.Status', 'OMBC.TimerStatus',
                         'PowerMeasurement'} <= seen, seen)


if __name__ == '__main__':
    unittest.main()
