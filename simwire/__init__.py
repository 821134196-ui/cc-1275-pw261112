"""simwire: local-only wireless TDMA timeslot simulator."""

from .core import FRAME_SLOTS, Mode
from .engine import Engine, Event, build_scheduler
from .schedule import (
    FixedPlanner,
    NegotiationScheduler,
    GreedyScheduler,
    SafetyMonitor,
    LinkDemand,
)

__version__ = "1.0.0"

__all__ = [
    "FRAME_SLOTS",
    "Mode",
    "Engine",
    "Event",
    "build_scheduler",
    "FixedPlanner",
    "NegotiationScheduler",
    "GreedyScheduler",
    "SafetyMonitor",
    "LinkDemand",
]
