"""Strict GB202 per-module maximum, keyed by PCI address rather than enumeration."""
import math
import re
import threading
import time


def pci_key(value):
    value = value.lower()
    if not re.fullmatch(r'[0-9a-f]{4,8}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-7]', value):
        raise ValueError('Invalid PCI address')
    return value[-12:]


def validate_sample(rows, inventory):
    if not isinstance(rows, list):
        raise ValueError('Reader result must be an array')
    by_pci = {}
    for row in rows:
        key = pci_key(row['pci'])
        if key in by_pci:
            raise ValueError('Duplicate PCI result')
        by_pci[key] = row
    result = {}
    for gpu in inventory:
        row = by_pci.get(gpu['pci'])
        if not row or row.get('ok') is not True:
            continue
        modules = row.get('modules', [])
        # These GB202 96GB boards have exactly 32 populated module slots.
        if len(modules) != 32 or {m['id'] for m in modules} != set(range(32)):
            continue
        values = [m['temp'] for m in modules]
        if any(isinstance(v, bool) or not isinstance(v, (int, float))
               or not math.isfinite(v) or v < -20 or v > 120 for v in values):
            continue
        result[gpu['id']] = {'maximum': max(values), 'modules': modules}
    return result


class Readings:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.values = {}
        self.updated = None

    def replace(self, values):
        with self.lock:
            self.values = values
            self.updated = self.clock()

    def current(self):
        with self.lock:
            if self.updated is None or self.clock() - self.updated > 12:
                return {}
            return dict(self.values)
