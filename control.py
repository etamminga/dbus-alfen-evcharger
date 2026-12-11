"""
PV-surplus controller for Auto mode. Pure logic, no I/O, so it can be unit tested.

available power = charger power - grid power (import positive) + battery power (charge positive)

With ESS the battery absorbs surplus first, so its charge power counts as available
once SOC >= min_soc. If the car pulls more than the surplus, ESS discharges the
battery (battery power goes negative), which lowers 'available' and the setpoint
follows, so the car is not fed from the battery for longer than the stop delay.
"""


class AutoController(object):
    def __init__(self, min_current=6.0, phases=3, voltage=230.0, min_soc=50.0,
                 start_delay=120, stop_delay=300, start_margin=300.0):
        self.min_current = float(min_current)
        self.phases = int(phases)
        self.voltage = float(voltage)
        self.min_soc = float(min_soc)
        self.start_delay = start_delay
        self.stop_delay = stop_delay
        self.start_margin = float(start_margin)
        self.reset()

    def reset(self):
        self.charging = False
        self._above_since = None
        self._below_since = None
        self.reason = 'idle'

    def amps_for(self, watts):
        return watts / (self.phases * self.voltage)

    def update(self, now, charger_power, grid_power, battery_power, soc, max_current):
        """Returns the current (A) to apply; 0 means pause."""
        if grid_power is None:
            self.reset()
            self.reason = 'no_grid_data'
            return 0.0

        if soc is not None and soc < self.min_soc:
            self.reset()
            self.reason = 'low_soc'
            return 0.0

        available = (charger_power or 0.0) - grid_power + (battery_power or 0.0)
        target = min(self.amps_for(available), float(max_current))

        if not self.charging:
            start_needed = self.min_current + self.amps_for(self.start_margin)
            if target >= start_needed:
                if self._above_since is None:
                    self._above_since = now
                if now - self._above_since >= self.start_delay:
                    self.charging = True
                    self._below_since = None
                    self.reason = 'surplus'
                    return float(int(target))
                self.reason = 'start_delay'
            else:
                self._above_since = None
                self.reason = 'waiting_for_sun'
            return 0.0

        if target < self.min_current:
            if self._below_since is None:
                self._below_since = now
            if now - self._below_since >= self.stop_delay:
                self.reset()
                self.reason = 'waiting_for_sun'
                return 0.0
            self.reason = 'stop_delay'
            return self.min_current

        self._below_since = None
        self.reason = 'surplus'
        return float(int(target))
