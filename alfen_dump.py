#!/usr/bin/env python3
"""
Dump of an Alfen charger over Modbus TCP. Read-only unless --set is given.

Usage:  python3 alfen_dump.py 192.168.0.20 [port] [socket_unit]
        python3 alfen_dump.py 192.168.0.20 --set 6     (write max current 6 A, then re-read)
Runs on any PC with Python 3 (no extra packages) or on the GX itself.
"""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from alfen_modbus import AlfenCharger, ModbusError  # noqa: E402


def show(title, fn):
    print('\n== %s ==' % title)
    try:
        for k, v in fn().items():
            if isinstance(v, float):
                v = round(v, 3)
            elif isinstance(v, list):
                v = [round(x, 3) if isinstance(x, float) else x for x in v]
            print('  %-22s %s' % (k, v))
    except (ModbusError, OSError) as e:
        print('  ERROR: %s' % e)


SET_CURRENT = None


def main():
    global SET_CURRENT
    if '--set' in sys.argv:
        i = sys.argv.index('--set')
        SET_CURRENT = float(sys.argv[i + 1])
        del sys.argv[i:i + 2]
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    host = sys.argv[1]
    port = int(sys.argv[2]) if len(sys.argv) > 2 else 502
    unit = int(sys.argv[3]) if len(sys.argv) > 3 else 1
    a = AlfenCharger(host, port, unit)
    print('Alfen at %s:%d, socket unit %d' % (host, port, unit))
    show('Identity (unit 200, reg 100)', a.read_identity)
    show('Station status (unit 200, reg 1100)', a.read_station)
    show('Socket measurements (reg 300)', a.read_measurements)
    show('Socket status (reg 1200)', a.read_status)
    if SET_CURRENT is not None:
        print('\n>> Writing Modbus slave max current = %.1f A (reg 1210)' % SET_CURRENT)
        a.set_max_current(SET_CURRENT)
        time.sleep(3)
        show('Socket status after write', a.read_status)
    a.close()


if __name__ == '__main__':
    main()
