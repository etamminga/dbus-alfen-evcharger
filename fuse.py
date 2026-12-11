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
