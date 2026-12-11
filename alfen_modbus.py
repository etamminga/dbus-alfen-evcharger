"""
Minimal, dependency-free Modbus TCP client plus Alfen NG9xx register map.

Based on Alfen's "Implementation of Modbus Slave TCP/IP for Alfen NG9xx platform".
Unit 200 = station, unit 1 = socket 1. All values big-endian, high word first.
Requires the Alfen "Active Load Balancing" license and Modbus TCP/IP enabled in ACE.
"""
import math
import socket
import struct
import threading

STATION_UNIT = 200


class ModbusError(Exception):
    pass


class ModbusTcpClient(object):
    def __init__(self, host, port=502, timeout=3.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self._sock = None
        self._tid = 0
        self._lock = threading.Lock()

    def connect(self):
        self.close()
        s = socket.create_connection((self.host, self.port), timeout=self.timeout)
        s.settimeout(self.timeout)
        self._sock = s

    def close(self):
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
        self._sock = None

    def _recv_exact(self, n):
        buf = b''
        while len(buf) < n:
            chunk = self._sock.recv(n - len(buf))
            if not chunk:
                raise ModbusError('connection closed by peer')
            buf += chunk
        return buf

    def _request(self, unit, pdu):
        with self._lock:
            if self._sock is None:
                self.connect()
            self._tid = (self._tid + 1) & 0xFFFF
            mbap = struct.pack('>HHHB', self._tid, 0, len(pdu) + 1, unit)
            try:
                self._sock.sendall(mbap + pdu)
                tid, _pid, length, _unit = struct.unpack('>HHHB', self._recv_exact(7))
                body = self._recv_exact(length - 1)
            except (OSError, ModbusError):
                self.close()
                raise
            if tid != self._tid:
                self.close()
                raise ModbusError('transaction id mismatch')
            if body[0] & 0x80:
                raise ModbusError('modbus exception %d (unit %d, fc %d)' % (body[1], unit, body[0] & 0x7F))
            return body

    def read_holding(self, unit, address, count):
        body = self._request(unit, struct.pack('>BHH', 3, address, count))
        data = body[2:2 + body[1]]
        if len(data) != count * 2:
            raise ModbusError('short response')
        return list(struct.unpack('>%dH' % count, data))

    def write_registers(self, unit, address, values):
        pdu = struct.pack('>BHHB', 16, address, len(values), len(values) * 2)
        pdu += struct.pack('>%dH' % len(values), *values)
        self._request(unit, pdu)


# --- decoders -------------------------------------------------------------

def _num(v):
    return None if v is None or math.isnan(v) or math.isinf(v) else v


def f32(regs, i):
    return _num(struct.unpack('>f', struct.pack('>HH', regs[i], regs[i + 1]))[0])


def f64(regs, i):
    return _num(struct.unpack('>d', struct.pack('>HHHH', *regs[i:i + 4]))[0])


def u32(regs, i):
    return (regs[i] << 16) | regs[i + 1]


def u64(regs, i):
    return (regs[i] << 48) | (regs[i + 1] << 32) | (regs[i + 2] << 16) | regs[i + 3]


def s16(v):
    return v - 0x10000 if v & 0x8000 else v


def string(regs, i, n):
    raw = b''.join(struct.pack('>H', r) for r in regs[i:i + n])
    return raw.split(b'\x00')[0].decode('ascii', 'replace').strip()


def float32_regs(value):
    return list(struct.unpack('>HH', struct.pack('>f', float(value))))


# --- Alfen ------------------------------------------------------------------

class AlfenCharger(object):
    def __init__(self, host, port=502, socket_unit=1, timeout=3.0):
        self.client = ModbusTcpClient(host, port, timeout)
        self.unit = socket_unit

    def close(self):
        self.client.close()

    def read_identity(self):
        r = self.client.read_holding(STATION_UNIT, 100, 79)  # 100..178
        return {
            'name': string(r, 0, 17),
            'manufacturer': string(r, 17, 5),
            'table_version': r[22],
            'firmware': string(r, 23, 17),
            'platform': string(r, 40, 17),
            'serial': string(r, 57, 11),
            'datetime': '%04d-%02d-%02d %02d:%02d:%02d' % tuple(r[68:74]),
            'uptime_s': u64(r, 74) // 1000,
            'tz_offset_min': s16(r[78]),
        }

    def read_station(self):
        r = self.client.read_holding(STATION_UNIT, 1100, 6)  # 1100..1105
        return {
            'active_max_current': f32(r, 0),
            'temperature': f32(r, 2),
            'ocpp_state': r[4],
            'sockets': r[5],
        }

    def read_measurements(self):
        r = self.client.read_holding(self.unit, 300, 78)  # 300..377
        return {
            'meter_state': r[0],
            'meter_type': r[5],
            'voltage': [f32(r, 6), f32(r, 8), f32(r, 10)],        # 306/308/310 L-N
            'current': [f32(r, 20), f32(r, 22), f32(r, 24)],      # 320/322/324
            'current_sum': f32(r, 26),                            # 326
            'frequency': f32(r, 36),                              # 336
            'power': [f32(r, 38), f32(r, 40), f32(r, 42)],        # 338/340/342
            'power_sum': f32(r, 44),                              # 344
            'energy_delivered_wh': f64(r, 74),                    # 374..377
        }

    def read_status(self):
        r = self.client.read_holding(self.unit, 1200, 16)  # 1200..1215
        return {
            'available': r[0],
            'mode3': string(r, 1, 5),               # A, B1, B2, C1, C2, D1, D2, E, F
            'applied_max_current': f32(r, 6),       # 1206
            'setpoint_valid_s': u32(r, 8),          # 1208
            'modbus_max_current': f32(r, 10),       # 1210
            'safe_current': f32(r, 12),             # 1212
            'setpoint_accounted': r[14],            # 1214
            'phases': r[15],                        # 1215
        }

    def set_max_current(self, amps):
        self.client.write_registers(self.unit, 1210, float32_regs(amps))

    def set_phases(self, phases):
        self.client.write_registers(self.unit, 1215, [int(phases)])
