"""
Main fuse protection. Pure logic, unit tested.

For each phase: headroom = (main_fuse - margin) - grid_current + charger_current.
grid_current is signed (negative when exporting), so export on a phase gives extra room.
The charger's own current is added back because it already flows through the grid meter.
"""


def fuse_limit(grid_currents, charger_currents, main_fuse, margin, fallback):
    """Returns the max charge current (A, per phase) the fuse allows."""
    if not grid_currents or any(c is None for c in grid_currents):
        return float(fallback)
    limit = float(main_fuse) - float(margin)
    allowed = []
    for i, g in enumerate(grid_currents):
        own = charger_currents[i] if i < len(charger_currents) and charger_currents[i] else 0.0
        allowed.append(limit - g + own)
    return max(0.0, min(allowed))


def signed_current(current, power):
    """Grid meters may report current unsigned; take the sign from power."""
    if current is None:
        return None
    if power is not None and power < 0:
        return -abs(current)
    return abs(current)


class GridWatch(object):
    """
    Detects a grid meter whose values froze while its D-Bus service stayed online.
    update() returns the currents, or None when they are missing or have not changed at all
    for stale_s seconds (a live meter always shows some change in its per-phase readings).
    """

    def __init__(self, stale_s=30):
        self.stale_s = float(stale_s)
        self._sample = None
        self._changed_at = None
        self.stale = False

    def update(self, now, currents, powers=()):
        if not currents or any(c is None for c in currents):
            self._sample, self._changed_at, self.stale = None, None, False
            return None
        sample = tuple(currents) + tuple(powers)
        if sample != self._sample:
            self._sample, self._changed_at = sample, now
        self.stale = self.stale_s > 0 and now - self._changed_at >= self.stale_s
        return None if self.stale else list(currents)


class FuseHold(object):
    """
    After the fuse limit forced a pause (limit below min_current), keep pausing until the limit
    has stayed at or above min_current for resume_s seconds, so a limit that hovers around the
    minimum does not start and stop the charger every poll.
    """

    def __init__(self, resume_s=60):
        self.resume_s = float(resume_s)
        self.paused = False
        self._ok_since = None

    def apply(self, now, limit, min_current):
        """Returns the limit to use: 0.0 while holding a pause, else limit unchanged."""
        if limit < min_current:
            self.paused, self._ok_since = True, None
            return limit
        if not self.paused:
            return limit
        if self._ok_since is None:
            self._ok_since = now
        if now - self._ok_since >= self.resume_s:
            self.paused, self._ok_since = False, None
            return limit
        return 0.0

    @property
    def holding(self):
        return self.paused and self._ok_since is not None
