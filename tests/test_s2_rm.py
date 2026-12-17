"""Unit tests for the S2 resource manager. Run: python3 -m unittest discover tests"""
import json
import os
import sys
import unittest
import uuid

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
from s2_rm import S2ResourceManager, _ts  # noqa: E402

CEM = 'opportunity_loads'


class Clock(object):
    def __init__(self):
        self.t = 1000000.0

    def __call__(self):
        return self.t


class Harness(object):
    def __init__(self, auto=True):
        self.sent = []
        self.changes = 0
        self.auto = auto
        self.clock = Clock()
        self.scheduled = []
        self.rm = S2ResourceManager(self._send, self._change, lambda: self.auto,
                                    {'name': 'Alfen', 'manufacturer': 'Alfen', 'model': 'Eve',
                                     'serial_number': 'ACE0001', 'firmware_version': '7.4.6'},
                                    phases=3, min_on_s=120, min_off_s=120, now=self.clock,
                                    schedule=self.scheduled.append)

    def _send(self, kind, cem, payload):
        self.sent.append((kind, cem, json.loads(payload) if kind == 'Message' else payload))

    def _change(self):
        self.changes += 1

    def msgs(self, mtype=None):
        out = [p for k, _, p in self.sent if k == 'Message']
        return [m for m in out if mtype is None or m['message_type'] == mtype]

    def cem(self, msg):
        msg.setdefault('message_id', str(uuid.uuid4()))
        self.rm.message(CEM, json.dumps(msg))
        return msg['message_id']

    def poll(self, amps=(0, 0, 0), car=True, plugged=False, dt=5, max_current=16):
        """One driver poll, in the driver's call order."""
        self.clock.t += dt
        self.rm.tick()
        self.rm.car_state(car, plugged)
        self.rm.update([a * 230 for a in amps], list(amps), 6, max_current, car)

    def establish(self):
        assert self.rm.connect(CEM, 15)
        self.cem({'message_type': 'HandshakeResponse', 'selected_protocol_version': '0.0.2-beta'})
        self.cem({'message_type': 'SelectControlType', 'control_type': 'OPERATION_MODE_BASED_CONTROL'})
        return self.msgs('OMBC.SystemDescription')[-1]

    def mode_id(self, label):
        for m in self.msgs('OMBC.SystemDescription')[-1]['operation_modes']:
            if m['diagnostic_label'] == label:
                return m['id']
        raise KeyError(label)

    def instruct(self, label, abnormal=False, delay=0, mode_id=None):
        mid = self.cem({'message_type': 'OMBC.Instruction', 'id': str(uuid.uuid4()),
                        'execution_time': _ts(self.clock.t + delay),
                        'operation_mode_id': mode_id or self.mode_id(label),
                        'operation_mode_factor': 1.0, 'abnormal_condition': abnormal})
        return [m for m in self.msgs('ReceptionStatus') if m['subject_message_id'] == mid][-1]


class S2Test(unittest.TestCase):
    def test_handshake_and_bootstrap(self):
        h = Harness()
        desc = h.establish()
        types = [m['message_type'] for m in h.msgs()]
        self.assertEqual(types[:3], ['Handshake', 'ReceptionStatus', 'ResourceManagerDetails'])
        self.assertIn('OMBC.Status', types)
        labels = [m['diagnostic_label'] for m in desc['operation_modes']]
        self.assertEqual(labels, ['Standby'] + ['%dA' % a for a in range(6, 17)])
        n = len(labels)
        self.assertEqual(len(desc['transitions']), n * (n - 1))
        ten = desc['operation_modes'][labels.index('10A')]
        self.assertEqual(len(ten['power_ranges']), 3)
        self.assertEqual(ten['power_ranges'][0]['end_of_range'], 2300)
        self.assertTrue(h.rm.active)
        self.assertEqual(h.rm.requested_current(), 0)

    def test_instruction_and_timers(self):
        h = Harness()
        h.establish()
        self.assertEqual(h.instruct('10A')['status'], 'OK')
        self.assertEqual(h.rm.requested_current(), 10)
        self.assertEqual(h.msgs('OMBC.Status')[-1]['active_operation_mode_id'], h.mode_id('10A'))
        self.assertEqual(len(h.msgs('OMBC.TimerStatus')), 1)
        # step change is free, stopping is blocked by min-on
        self.assertEqual(h.instruct('14A')['status'], 'OK')
        self.assertEqual(h.instruct('Standby')['status'], 'TEMPORARY_ERROR')
        self.assertEqual(h.rm.requested_current(), 14)
        h.clock.t += 121
        self.assertEqual(h.instruct('Standby')['status'], 'OK')
        self.assertEqual(h.rm.requested_current(), 0)
        # min-off now blocks restart unless abnormal
        self.assertEqual(h.instruct('6A')['status'], 'TEMPORARY_ERROR')
        self.assertEqual(h.instruct('6A', abnormal=True)['status'], 'OK')

    def test_rejected_when_not_auto(self):
        h = Harness()
        h.establish()
        h.auto = False
        self.assertEqual(h.instruct('10A')['status'], 'TEMPORARY_ERROR')

    def test_power_measurement_and_watchdog(self):
        h = Harness()
        h.establish()
        h.poll(amps=(10, 10, 10))
        pm = h.msgs('PowerMeasurement')[-1]
        self.assertEqual([v['value'] for v in pm['values']], [2300, 2300, 2300])
        h.rm.keepalive(CEM)
        h.poll(dt=30)            # 30 s < 15 * 2.5
        self.assertTrue(h.rm.connected)
        h.poll(dt=30)            # 60 s silence
        self.assertFalse(h.rm.connected)
        self.assertEqual(h.sent[-1][0], 'Disconnect')
        self.assertIsNone(h.rm.requested_current())

    def test_disconnect_releases(self):
        h = Harness()
        h.establish()
        h.instruct('10A')
        before = h.changes
        h.rm.disconnect(CEM)
        self.assertIsNone(h.rm.requested_current())
        self.assertGreater(h.changes, before)

    def test_second_cem_rejected(self):
        h = Harness()
        h.establish()
        self.assertFalse(h.rm.connect('dynamic_ess', 15))
        self.assertFalse(h.rm.keepalive('dynamic_ess'))

    def test_single_phase_car_updates_model(self):
        h = Harness()
        h.establish()
        h.instruct('10A')
        for _ in range(6):
            h.poll(amps=(10, 0, 0))
        desc = h.msgs('OMBC.SystemDescription')[-1]
        self.assertEqual(len(desc['operation_modes'][1]['power_ranges']), 1)
        self.assertEqual(h.rm.requested_current(), 10)

    def test_plug_in_starts_in_standby(self):
        h = Harness()
        h.establish()
        h.instruct('10A')
        h.poll(car=False)
        h.poll(car=True, plugged=True)
        self.assertEqual(h.rm.requested_current(), 0)

    def test_bootstrap_follows_charging_state(self):
        h = Harness()
        h.poll(amps=(11.2, 11.1, 11.0))
        h.establish()
        self.assertEqual(h.rm.requested_current(), 11)


    # ---- review fixes ------------------------------------------------------------------

    def test_plug_in_standby_before_setpoint(self):
        # car_state() alone (called before the driver picks its setpoint) must already drop the
        # previous session's current, without waiting for update()
        h = Harness()
        h.establish()
        h.instruct('10A')
        h.poll(car=False)
        h.clock.t += 5
        h.rm.car_state(True, True)
        self.assertEqual(h.rm.requested_current(), 0)

    def test_watchdog_runs_without_measurements(self):
        # charger unreachable: the driver only calls tick(); a silent CEM must still be dropped
        h = Harness()
        h.establish()
        h.instruct('10A')
        h.clock.t += 60
        h.rm.tick()
        self.assertFalse(h.rm.connected)
        self.assertIsNone(h.rm.requested_current())
        self.assertTrue(h.rm.connect('dynamic_ess', 15))

    def test_standby_only_when_max_below_min(self):
        h = Harness()
        h.establish()
        ten = h.mode_id('10A')
        h.instruct('10A')
        h.poll(max_current=0)
        desc = h.msgs('OMBC.SystemDescription')[-1]
        self.assertEqual([m['diagnostic_label'] for m in desc['operation_modes']], ['Standby'])
        self.assertEqual(desc['transitions'], [])
        self.assertEqual(h.rm.requested_current(), 0)
        status = h.instruct(None, mode_id=ten)
        self.assertEqual(status['status'], 'INVALID_CONTENT')
        self.assertEqual(h.instruct('Standby')['status'], 'OK')
        h.poll(max_current=16)          # limit raised again: charge modes come back
        self.assertIn('10A', [m['diagnostic_label'] for m in
                              h.msgs('OMBC.SystemDescription')[-1]['operation_modes']])

    def test_bootstrap_with_max_below_min(self):
        h = Harness()
        h.poll(amps=(10, 10, 10), max_current=0)
        h.establish()
        self.assertEqual(h.rm.requested_current(), 0)

    def test_scheduled_instruction_waits_for_execution_time(self):
        h = Harness()
        h.establish()
        self.assertEqual(h.instruct('10A', delay=30)['status'], 'OK')
        self.assertEqual(h.rm.requested_current(), 0)
        self.assertEqual(len(h.scheduled), 1)
        self.assertAlmostEqual(h.scheduled[0], 30, delta=0.01)
        h.clock.t += 20
        h.rm.tick()
        self.assertEqual(h.rm.requested_current(), 0)
        h.clock.t += 10
        changes = h.changes
        h.rm.tick()
        self.assertEqual(h.rm.requested_current(), 10)
        self.assertGreater(h.changes, changes)
        self.assertEqual(h.msgs('OMBC.Status')[-1]['active_operation_mode_id'], h.mode_id('10A'))

    def test_scheduled_instruction_checked_against_timers(self):
        h = Harness()
        h.establish()
        h.instruct('10A')                      # min-on runs for 120 s
        self.assertEqual(h.instruct('Standby', delay=60)['status'], 'TEMPORARY_ERROR')
        self.assertEqual(h.instruct('Standby', delay=130)['status'], 'OK')
        for _ in range(13):                    # keep the session alive while time passes
            h.clock.t += 10
            h.rm.keepalive(CEM)
            h.rm.tick()
        self.assertEqual(h.rm.requested_current(), 0)

    def test_scheduled_instruction_dropped_on_plug_in_and_disconnect(self):
        h = Harness()
        h.establish()
        h.instruct('10A', delay=30)
        h.poll(car=True, plugged=True)
        h.clock.t += 30
        h.rm.tick()
        self.assertEqual(h.rm.requested_current(), 0)
        h.instruct('10A', delay=30)
        h.rm.disconnect(CEM)
        self.assertEqual(h.rm.pending, [])

    def test_unparsable_execution_time_is_immediate(self):
        h = Harness()
        h.establish()
        h.cem({'message_type': 'OMBC.Instruction', 'id': 'i', 'execution_time': 'now',
               'operation_mode_id': h.mode_id('10A'), 'operation_mode_factor': 1.0,
               'abnormal_condition': False})
        self.assertEqual(h.rm.requested_current(), 10)


if __name__ == '__main__':
    unittest.main()
