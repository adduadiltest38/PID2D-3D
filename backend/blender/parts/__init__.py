"""Parametric parts library. Each function takes plain numbers / strings and returns a `Part`."""
from parts.instrument import instrument
from parts.machine import block, compressor, pump
from parts.marker import marker
from parts.pipe import pipe
from parts.valve import valve
from parts.vessel import vessel_h, vessel_v

EQUIPMENT = {"vessel_h": vessel_h, "vessel_v": vessel_v, "pump": pump, "compressor": compressor, "box": block}

__all__ = ["EQUIPMENT", "instrument", "marker", "pipe", "valve"]
