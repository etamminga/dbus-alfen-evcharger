"""
S2 Resource Manager for GX Opportunity Loads / Dynamic ESS (Venus OS >= 3.80).

Victron's CEMs talk S2 (EN 50491-12-2) to loads over D-Bus: the load exports interface
com.victronenergy.S2 on object /S2/0/Rm of its own service, with methods
Discover() -> b, Connect(s cem_id, i keepalive_s) -> b, Disconnect(s), Message(s cem_id, s json),
KeepAlive(s) -> b, and signals Message(s cem_id, s json) and Disconnect(s cem_id, s reason).

The charger is offered as Operation Mode Based Control (OMBC): a Standby mode plus one
fixed-power mode per charge current step (min_current .. max_current). Switching between
Standby and charging is guarded by min-on / min-off timers.

S2ResourceManager is pure protocol logic (no D-Bus) so it can be unit tested;
S2DbusExport puts it on the bus.
"""
import json
import logging
import math
import time
import uuid
from datetime import datetime, timezone

log = logging.getLogger('alfen.s2')

S2_IFACE = 'com.victronenergy.S2'
S2_PATH = '/S2/0/Rm'
PROTOCOL_VERSIONS = ['0.0.2-beta']
CONTROL_NONE = 'NOT_CONTROLABLE'      # sic, spelled like this in the S2 schema
CONTROL_OMBC = 'OPERATION_MODE_BASED_CONTROL'
DYNAMIC_ESS_CLIENT = 'dynamic_ess'    # does not implement OMBC.TimerStatus
# Opportunity Loads derives the EV current from end_of_range / 230, so keep this at 230.
NOMINAL_VOLTAGE = 230.0
MAX_STEPS = 31                        # (steps + 1) * steps transitions must stay <= 1000
WATCHDOG_FACTOR = 2.5                 # x keep-alive interval of silence drops the session
PHASE_ACTIVE_A = 1.0
PHASE_STABLE_S = 20
EXECUTION_TOLERANCE_S = 1.0           # execution_time this close to now counts as immediate


def _uuid(seed):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, 'alfen-s2:' + seed))


def _msg_id():
    return str(uuid.uuid4())


def _ts(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat()


def _parse_ts(value):
    """S2 date-time string -> epoch seconds, or None when missing or unparsable."""
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
    except ValueError:
        log.warning('S2 unparsable execution_time %r, executing immediately', value)
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


class ChargeModel(object):
    """Standby + ascending fixed charge steps. modes[0] is Standby (amps 0)."""

    def __init__(self, resource_id, phases, min_current, max_current):
        self.phases = phases if phases in (1, 2, 3) else 3
        lo = int(math.ceil(min_current - 1e-9)) or 6
        hi = int(math.floor(max_current + 1e-9))
        if hi < lo:
            amps = []                 # no charge current fits: offer Standby only
        else:
            step = 1
            while (hi - lo + step - 1) // step + 1 > MAX_STEPS:
                step += 1
            amps = list(range(lo, hi, step)) + [hi]
        self.modes = [(_uuid(resource_id + ':standby'), 'Standby', 0)]
        self.modes += [(_uuid('%s:charge-%dA' % (resource_id, a)), '%dA' % a, a) for a in amps]
        self.min_on_id = _uuid(resource_id + ':timer-min-on')
        self.min_off_id = _uuid(resource_id + ':timer-min-off')
        self.signature = (self.phases, tuple(amps))

    @property
    def standby(self):
        return self.modes[0]

    def find(self, mode_id):
        for m in self.modes:
            if m[0] == mode_id:
                return m
        return None

    def nearest(self, amps):
        """Charge mode closest to amps, or Standby when no charge mode is offered."""
        if len(self.modes) == 1:
            return self.standby
        return min(self.modes[1:], key=lambda m: (abs(m[2] - amps), m[2]))

    def timers_for(self, frm, to):
        """(start_timers, blocking_timers) for a transition."""
        if frm[2] == 0 and to[2] > 0:
            return [self.min_on_id], [self.min_off_id]
        if frm[2] > 0 and to[2] == 0:
            return [self.min_off_id], [self.min_on_id]
        return [], []

    def system_description(self, resource_id, now, min_on_s, min_off_s):
        modes = []
        for mid, label, amps in self.modes:
            p = amps * NOMINAL_VOLTAGE
            modes.append({
                'id': mid,
                'diagnostic_label': label,
                'power_ranges': [{'commodity_quantity': 'ELECTRIC.POWER.L%d' % ph,
                                  'start_of_range': p, 'end_of_range': p}
                                 for ph in range(1, self.phases + 1)],
                'abnormal_condition_only': False,
            })
        transitions = []
        for frm in self.modes:
            for to in self.modes:
                if frm is to:
                    continue
                start, blocking = self.timers_for(frm, to)
                transitions.append({
                    'id': _uuid('%s:transition:%s:%s' % (resource_id, frm[0], to[0])),
                    'from': frm[0], 'to': to[0],
                    'start_timers': start, 'blocking_timers': blocking,
                    'abnormal_condition_only': False,
                })
        return {
            'message_type': 'OMBC.SystemDescription',
            'message_id': _msg_id(),
            'valid_from': _ts(now),
            'operation_modes': modes,
            'transitions': transitions,
            'timers': [
                {'id': self.min_on_id, 'diagnostic_label': 'min-on', 'duration': int(min_on_s * 1000)},
                {'id': self.min_off_id, 'diagnostic_label': 'min-off', 'duration': int(min_off_s * 1000)},
            ],
        }


class S2ResourceManager(object):
    """
    send(kind, cem_id, payload): kind is 'Message' (payload = JSON string) or 'Disconnect'
    (payload = reason). on_change(): called when the requested charge current changed.
    auto_mode(): True when the charger is in Auto mode; S2 only controls in Auto.
    schedule(delay_s): optional; asks the driver to call tick() after delay_s seconds, so an
    instruction with a future execution_time is applied on time instead of at the next poll.

    Driver call order per poll: tick() always (also when the charger cannot be read), then
    car_state() before the setpoint is chosen, then update() with fresh measurements.
    """

    def __init__(self, send, on_change, auto_mode, details, phases=3, min_on_s=120,
                 min_off_s=120, now=time.time, schedule=None):
        self.send = send
        self.on_change = on_change
        self.schedule = schedule
        self.auto_mode = auto_mode
        self.details = details          # name, manufacturer, model, serial_number, firmware_version
        self.resource_id = _uuid(details.get('serial_number', 'alfen'))
        self.default_phases = phases
        self.min_on_s = min_on_s
        self.min_off_s = min_off_s
        self.now = now
        self.timer_finish = {}
        self.ev_phases = phases
        self._phase_candidate = 0
        self._phase_since = 0
        self._model_inputs = (phases, 6, 16)
        self.model = None
        self._charging_amps = 0
        self._reset()

    # ---- state -----------------------------------------------------------------

    def _reset(self):
        self.cem_id = None
        self.keepalive_s = 0
        self.last_seen = 0
        self.established = False
        self.control_type = None
        self.description_sent = False
        self.active_id = None
        self.previous_id = None
        self.transition_at = None
        self.pending = []               # [(execution_ts, target_mode_id, abnormal)], sorted

    @property
    def connected(self):
        return self.cem_id is not None

    @property
    def active(self):
        """True while a CEM controls the charger through OMBC."""
        return self.established and self.control_type == CONTROL_OMBC and self.description_sent

    def requested_current(self):
        """None when S2 is not in control, 0 for Standby, else amps."""
        if not self.active:
            return None
        mode = self.model.find(self.active_id) if self.model else None
        return mode[2] if mode else 0

    def active_label(self):
        mode = self.model.find(self.active_id) if (self.model and self.active_id) else None
        return mode[1] if mode else None

    # ---- transport (called from D-Bus) ---------------------------------------------

    def connect(self, cem_id, keepalive_s):
        cem_id = str(cem_id)
        if self.connected and self.cem_id != cem_id:
            log.warning('S2 connect from %s rejected, %s is connected', cem_id, self.cem_id)
            return False
        was_active = self.active
        self._reset()
        self.cem_id = cem_id
        self.keepalive_s = int(keepalive_s)
        self.last_seen = self.now()
        log.info('S2 connect cem=%s keepalive=%ds', cem_id, self.keepalive_s)
        self._emit({'message_type': 'Handshake', 'message_id': _msg_id(), 'role': 'RM',
                    'supported_protocol_versions': PROTOCOL_VERSIONS})
        if was_active:
            self.on_change()
        return True

    def keepalive(self, cem_id):
        if not self.connected or str(cem_id) != self.cem_id:
            self.send('Disconnect', str(cem_id), 'Not connected')
            return False
        self.last_seen = self.now()
        return True

    def disconnect(self, cem_id):
        if not self.connected or str(cem_id) != self.cem_id:
            return
        log.info('S2 disconnect cem=%s', cem_id)
        self._end_session()

    def message(self, cem_id, payload):
        cem_id = str(cem_id)
        if not self.connected or cem_id != self.cem_id:
            self.send('Disconnect', cem_id, 'Not connected')
            return
        self.last_seen = self.now()
        try:
            msg = json.loads(str(payload))
            mtype, mid = msg.get('message_type'), msg.get('message_id')
        except (ValueError, AttributeError):
            log.warning('S2 invalid JSON from %s', cem_id)
            return
        if mtype == 'ReceptionStatus':
            if msg.get('status') != 'OK':
                log.warning('S2 CEM rejected %s: %s %s', msg.get('subject_message_id'),
                            msg.get('status'), msg.get('diagnostic_label', ''))
            return
        status, label, followups = 'OK', None, []
        try:
            handler = {'HandshakeResponse': self._on_handshake_response,
                       'SelectControlType': self._on_select_control_type,
                       'OMBC.Instruction': self._on_ombc_instruction}.get(mtype)
            if handler:
                followups = handler(msg) or []
        except S2Reject as e:
            status, label = e.status, e.label
            log.info('S2 %s rejected: %s', mtype, label)
        if mid:
            rs = {'message_type': 'ReceptionStatus', 'subject_message_id': mid, 'status': status}
            if label:
                rs['diagnostic_label'] = label
            self._emit(rs)
        for f in followups:
            f()

    # ---- incoming messages -------------------------------------------------------

    def _on_handshake_response(self, msg):
        version = msg.get('selected_protocol_version')
        if version not in PROTOCOL_VERSIONS:
            raise S2Reject('INVALID_CONTENT', 'unsupported protocol version %r' % version)
        self.established = True
        return [self._send_details]

    def _on_select_control_type(self, msg):
        if not self.established:
            raise S2Reject('TEMPORARY_ERROR', 'Connection not yet established.')
        ct = msg.get('control_type')
        if ct not in (CONTROL_NONE, CONTROL_OMBC):
            raise S2Reject('INVALID_CONTENT', 'unsupported control_type %r' % ct)
        was_active = self.active
        log.info('S2 control type %s', ct)
        self.control_type = ct
        self.description_sent = False
        self.active_id = self.previous_id = self.transition_at = None
        self.pending = []
        if ct == CONTROL_OMBC:
            return [self._bootstrap_ombc]
        return [self.on_change] if was_active else []

    def _on_ombc_instruction(self, msg):
        if not self.established:
            raise S2Reject('TEMPORARY_ERROR', 'Connection not yet established.')
        if self.control_type != CONTROL_OMBC:
            raise S2Reject('INVALID_CONTENT', 'OMBC not selected')
        if not self.description_sent:
            raise S2Reject('TEMPORARY_ERROR', 'OMBC.SystemDescription not yet sent')
        target = self.model.find(msg.get('operation_mode_id'))
        if target is None:
            raise S2Reject('INVALID_CONTENT', 'unknown operation_mode_id')
        factor = msg.get('operation_mode_factor')
        if not isinstance(factor, (int, float)) or not 0 <= factor <= 1:
            raise S2Reject('INVALID_CONTENT', 'invalid operation_mode_factor')
        if not self.auto_mode():
            raise S2Reject('TEMPORARY_ERROR', 'EV charger is not in Auto mode')
        abnormal = bool(msg.get('abnormal_condition'))
        now = self.now()
        at = _parse_ts(msg.get('execution_time'))
        if at is not None and at > now + EXECUTION_TOLERANCE_S:
            # Scheduled for later: check the timers against the execution time now, apply in tick().
            self._check_transition(target, at, abnormal)
            log.info('S2 instruction -> %s scheduled for %s', target[1], _ts(at))
            self.pending.append((at, target[0], abnormal))
            self.pending.sort(key=lambda p: p[0])
            if self.schedule:
                return [lambda: self.schedule(at - self.now())]
            return []
        return self._apply(target, now, abnormal)

    def _check_transition(self, target, at, abnormal):
        """Raise S2Reject when a blocking timer forbids moving to target at time at."""
        current = self.model.find(self.active_id) or self.model.standby
        if abnormal or target[0] == current[0]:
            return
        for tid in self.model.timers_for(current, target)[1]:
            if at < self.timer_finish.get(tid, 0):
                raise S2Reject('TEMPORARY_ERROR', '%s -> %s blocked by timer until %s' % (
                    current[1], target[1], _ts(self.timer_finish[tid])))

    def _apply(self, target, now, abnormal):
        """Switch to target now; returns the follow-up calls (status, timers, on_change)."""
        current = self.model.find(self.active_id) or self.model.standby
        log.info('S2 instruction %s -> %s', current[1], target[1])
        if target[0] == current[0]:
            return [self._send_status]
        self._check_transition(target, now, abnormal)
        start = self.model.timers_for(current, target)[0]
        self.previous_id, self.active_id, self.transition_at = current[0], target[0], now
        for tid in start:
            self.timer_finish[tid] = now + (self.min_on_s if tid == self.model.min_on_id else self.min_off_s)
        return [self._send_status] + [lambda t=t: self._send_timer(t) for t in start] + [self.on_change]

    # ---- outgoing ------------------------------------------------------------------

    def _emit(self, msg):
        if self.connected:
            self.send('Message', self.cem_id, json.dumps(msg))

    def _send_details(self):
        d = {'message_type': 'ResourceManagerDetails', 'message_id': _msg_id(),
             'resource_id': self.resource_id,
             'roles': [{'role': 'ENERGY_CONSUMER', 'commodity': 'ELECTRICITY'}],
             'instruction_processing_delay': 2000,
             'available_control_types': [CONTROL_NONE, CONTROL_OMBC],
             'provides_forecast': False,
             'provides_power_measurement_types': ['ELECTRIC.POWER.L1', 'ELECTRIC.POWER.L2',
                                                  'ELECTRIC.POWER.L3']}
        for k in ('name', 'manufacturer', 'model', 'serial_number', 'firmware_version'):
            if self.details.get(k):
                d[k] = self.details[k]
        self._emit(d)

    def _build_model(self):
        phases, lo, hi = self._model_inputs
        return ChargeModel(self.resource_id, phases, lo, hi)

    def _bootstrap_ombc(self, charging_amps=None):
        """Send system description + status. The initial mode follows the real charger, because
        Dynamic ESS only instructs when its target differs from the reported mode."""
        self.model = self._build_model()
        if self.model.find(self.active_id) is None:
            amps = self._charging_amps if charging_amps is None else charging_amps
            self.active_id = (self.model.nearest(amps) if amps else self.model.standby)[0]
            self.previous_id = self.transition_at = None
        self.description_sent = True
        self._emit(self.model.system_description(self.resource_id, self.now(),
                                                 self.min_on_s, self.min_off_s))
        self._send_status()
        for tid in (self.model.min_on_id, self.model.min_off_id):
            if self.now() < self.timer_finish.get(tid, 0):
                self._send_timer(tid)
        self.on_change()

    def _send_status(self):
        st = {'message_type': 'OMBC.Status', 'message_id': _msg_id(),
              'active_operation_mode_id': self.active_id or self.model.standby[0],
              'operation_mode_factor': 1.0}
        if self.previous_id:
            st['previous_operation_mode_id'] = self.previous_id
        if self.transition_at:
            st['transition_timestamp'] = _ts(self.transition_at)
        self._emit(st)

    def _send_timer(self, tid):
        if self.cem_id == DYNAMIC_ESS_CLIENT or tid not in self.timer_finish:
            return
        self._emit({'message_type': 'OMBC.TimerStatus', 'message_id': _msg_id(),
                    'timer_id': tid, 'finished_at': _ts(self.timer_finish[tid])})

    def _end_session(self, reason=None):
        was_active = self.active
        cem = self.cem_id
        self._reset()
        if reason and cem:
            self.send('Disconnect', cem, reason)
        if was_active:
            self.on_change()

    def close(self):
        if self.connected:
            self._end_session('Resource manager shutting down')

    # ---- periodic (called every driver poll) -----------------------------------------

    def tick(self):
        """Keep-alive watchdog and due scheduled instructions. Call every poll, also when the
        charger cannot be read, so a vanished CEM always releases the charger."""
        if not self.connected:
            return
        now = self.now()
        if self.keepalive_s > 0 and now - self.last_seen > self.keepalive_s * WATCHDOG_FACTOR:
            log.warning('S2 cem=%s silent for %ds, dropping session', self.cem_id, now - self.last_seen)
            self._end_session('KeepAlive missed')
            return
        while self.pending and self.pending[0][0] <= now + EXECUTION_TOLERANCE_S:
            _, mode_id, abnormal = self.pending.pop(0)
            target = self.model.find(mode_id) if (self.active and self.model) else None
            if target is None or not self.auto_mode():
                log.info('S2 scheduled instruction dropped (no longer applicable)')
                continue
            try:
                followups = self._apply(target, now, abnormal)
            except S2Reject as e:
                log.warning('S2 scheduled instruction dropped: %s', e.label)
                continue
            for f in followups:
                f()

    def car_state(self, car_connected, plugged_in_now):
        """Call before the driver chooses its setpoint, so a newly plugged-in car is in Standby
        before any charge current is written."""
        if plugged_in_now and self.active:
            if self.pending:
                log.info('S2 new car plugged in, %d scheduled instruction(s) dropped', len(self.pending))
                self.pending = []
            self._standby_on_plug_in(self.now())

    def update(self, phase_power, phase_amps, min_current, max_current, car_connected):
        """EV phase detection, model refresh and power measurement, after a successful read.
        Pass max_current 0 when the charger may not charge at all (e.g. StartStop off): the CEM
        is then only offered Standby."""
        now = self.now()
        charging_amps = max(phase_amps) if phase_amps else 0
        self._charging_amps = charging_amps if charging_amps >= PHASE_ACTIVE_A else 0
        self._detect_phases(now, phase_amps, car_connected)
        self._model_inputs = (self.ev_phases, min_current, max_current)

        if not self.connected or not self.established:
            return
        if self.active:
            new = self._build_model()
            if new.signature != self.model.signature:
                self._refresh_model(new)
        self._emit({'message_type': 'PowerMeasurement', 'message_id': _msg_id(),
                    'measurement_timestamp': _ts(now),
                    'values': [{'commodity_quantity': 'ELECTRIC.POWER.L%d' % (i + 1),
                                'value': float(p)} for i, p in enumerate(phase_power)]})

    def _detect_phases(self, now, phase_amps, car_connected):
        if not car_connected:
            self.ev_phases = self.default_phases
            self._phase_candidate = 0
            return
        count = sum(1 for a in phase_amps if a > PHASE_ACTIVE_A)
        if count == 0:
            self._phase_candidate = 0
            return
        if count != self._phase_candidate:
            self._phase_candidate, self._phase_since = count, now
        elif now - self._phase_since >= PHASE_STABLE_S and count != self.ev_phases:
            log.info('S2 EV charges on %d phase(s)', count)
            self.ev_phases = count

    def _standby_on_plug_in(self, now):
        """A new car starts in Standby so the CEM decides whether this session charges."""
        current = self.model.find(self.active_id)
        if current is None or current[2] == 0:
            return
        standby = self.model.standby
        self.previous_id, self.active_id, self.transition_at = current[0], standby[0], now
        self.timer_finish[self.model.min_off_id] = now + self.min_off_s
        self._send_status()
        self._send_timer(self.model.min_off_id)
        self.on_change()

    def _refresh_model(self, new):
        old = self.model
        log.info('S2 OMBC model changed %s -> %s', old.signature, new.signature)
        self.model = new
        moved = False
        if new.find(self.active_id) is None:
            prev = old.find(self.active_id)
            nxt = new.nearest(prev[2]) if prev and prev[2] else new.standby
            self.previous_id, self.active_id, self.transition_at = self.active_id, nxt[0], self.now()
            moved = True
        self._emit(new.system_description(self.resource_id, self.now(), self.min_on_s, self.min_off_s))
        self._send_status()
        if moved:
            self.on_change()


class S2Reject(Exception):
    def __init__(self, status, label):
        Exception.__init__(self, label)
        self.status = status
        self.label = label


# ---- D-Bus transport -----------------------------------------------------------------

try:
    import dbus
    import dbus.lowlevel
    import dbus.service
except ImportError:  # unit tests without dbus-python
    dbus = None

_INTROSPECT = '''<!DOCTYPE node PUBLIC "-//freedesktop//DTD D-BUS Object Introspection 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/introspect.dtd">
<node name="%s">
  <interface name="org.freedesktop.DBus.Introspectable">
    <method name="Introspect"><arg direction="out" type="s"/></method>
  </interface>
  <interface name="%s">
    <method name="Discover"><arg direction="out" type="b"/></method>
    <method name="Connect"><arg direction="in" type="s" name="cem_id"/><arg direction="in" type="i" name="keep_alive_interval"/><arg direction="out" type="b"/></method>
    <method name="Disconnect"><arg direction="in" type="s" name="cem_id"/></method>
    <method name="Message"><arg direction="in" type="s" name="cem_id"/><arg direction="in" type="s" name="message"/></method>
    <method name="KeepAlive"><arg direction="in" type="s" name="cem_id"/><arg direction="out" type="b"/></method>
    <signal name="Message"><arg type="s" name="cem_id"/><arg type="s" name="message"/></signal>
    <signal name="Disconnect"><arg type="s" name="cem_id"/><arg type="s" name="reason"/></signal>
  </interface>
</node>''' % (S2_PATH, S2_IFACE)


if dbus is not None:
    class S2DbusExport(dbus.service.Object):
        """
        Exports com.victronenergy.S2 on /S2/0/Rm. The interface has a method and a signal both
        named Message (and Disconnect), which dbus-python's decorators cannot express, so the
        signals are sent as raw messages and Introspect is written by hand.
        """

        def __init__(self, bus, rm):
            dbus.service.Object.__init__(self, bus, S2_PATH)
            self._bus = bus
            self.rm = rm

        def emit(self, kind, cem_id, payload):
            msg = dbus.lowlevel.SignalMessage(S2_PATH, S2_IFACE, kind)
            msg.append(cem_id, payload, signature='ss')
            self._bus.send_message(msg)

        @dbus.service.method(dbus.INTROSPECTABLE_IFACE, in_signature='', out_signature='s')
        def Introspect(self):
            return _INTROSPECT

        @dbus.service.method(S2_IFACE, in_signature='', out_signature='b')
        def Discover(self):
            return True

        @dbus.service.method(S2_IFACE, in_signature='si', out_signature='b')
        def Connect(self, cem_id, keepalive):
            return self._safe(self.rm.connect, cem_id, keepalive, default=False)

        @dbus.service.method(S2_IFACE, in_signature='s', out_signature='')
        def Disconnect(self, cem_id):
            self._safe(self.rm.disconnect, cem_id)

        @dbus.service.method(S2_IFACE, in_signature='ss', out_signature='')
        def Message(self, cem_id, message):
            self._safe(self.rm.message, cem_id, message)

        @dbus.service.method(S2_IFACE, in_signature='s', out_signature='b')
        def KeepAlive(self, cem_id):
            return self._safe(self.rm.keepalive, cem_id, default=False)

        @staticmethod
        def _safe(fn, *args, **kw):
            try:
                return fn(*args)
            except Exception:  # never let a protocol bug kill the driver
                log.exception('S2 %s failed', fn.__name__)
                return kw.get('default')
