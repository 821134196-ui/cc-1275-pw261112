"""simwire - a local-only wireless TDMA timeslot simulator.

Core concepts
-------------
* Time is discrete slots; ``FRAME_SLOTS`` slots make one frame.
* A :class:`Topology` is an undirected audibility/interference graph.  An edge
  between nodes ``x`` and ``y`` means their radios can hear each other and
  that a transmission from one can interfere at the other.
* Two senders that share one receiver always collide when they transmit in the
  same slot, independently of the sender-to-sender edge (the receiver is
  co-located with itself).
* An :class:`Arrangement` is a recurring per-frame slot plan with a lease
  interval ``[valid_from, expires_at)`` (global slot numbers, end exclusive).
* Every reconfiguration produces a :class:`ReconfigRecord` that lists the
  :class:`CollisionWindow` objects (slots / recurring phases in which a
  collision is *possible* under the topology and arrangement generations).
* :class:`~simwire.engine.SafetyMonitor` checks the hard invariant used by the
  verification story: while an old arrangement has not expired, the same
  receiver must never be booked to two senders in the same phase.
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Any, Iterable, Optional

FRAME_SLOTS = 8


class Mode(str, Enum):
    FIXED = "fixed"
    NEGOTIATE = "negotiate"
    GREEDY = "greedy"  # unsafe control: autonomous slot reuse, no coordination


class DropReason(str, Enum):
    COLLISION = "collision"
    TIMEOUT = "timeout"


class Handover(str, Enum):
    """How a new arrangement replaces the old one."""

    BARRIER = "barrier"
    """All senders switch at the frame-boundary ``at`` slot; old lease ends then.
    The validity intervals are disjoint and contiguous."""

    OVERLAP_COMPATIBLE = "overlap_compatible"
    """New lease starts immediately while the old lease is still live.  The
    new plan must keep cross-generation ``(receiver, phase)`` ownership
    compatible with the old plan so mixed adoption is safe."""

    OVERLAP_UNSAFE = "overlap_unsafe"
    """Deliberately incompatible overlap, used by negative tests/demos."""


def phase_of(slot: int) -> int:
    return slot % FRAME_SLOTS


def frame_of(slot: int) -> int:
    return slot // FRAME_SLOTS


def frame_start(frame: int) -> int:
    return frame * FRAME_SLOTS


def next_frame_boundary(slot: int) -> int:
    """First frame-boundary slot strictly/at after ``slot``."""
    return ((slot + FRAME_SLOTS - 1) // FRAME_SLOTS) * FRAME_SLOTS


@dataclass(frozen=True)
class Packet:
    pid: int
    src: str
    dst: str
    born: int          # arrival slot (processed before transmissions of that slot)
    ttl: int           # lifetime in slots; last transmissible slot is born+ttl-1

    @property
    def deadline(self) -> int:
        """Last slot in which the packet may still be transmitted."""
        return self.born + self.ttl - 1


@dataclass
class Arrival:
    """One deterministic packet arrival injected by a scenario script."""

    at: int
    src: str
    dst: str
    ttl: int = 16


@dataclass(frozen=True)
class Grant:
    """One recurring reservation: ``sender`` may transmit to ``receiver`` in
    phase ``phase`` of every frame covered by the owning arrangement."""

    phase: int
    receiver: str
    sender: str

    def conflict_with(self, other: "Grant", topo: "Topology") -> bool:
        """True if these two same-phase grants cannot coexist safely.

        Conflict exists when they target the same receiver (shared receiver ->
        unavoidable collision) or when either transmitter interferes with the
        other's intended receiver per the topology graph.
        """
        if self.sender == other.sender and self.receiver == other.receiver:
            return False
        if self.receiver == other.receiver:
            return True
        if topo.interferes(self.sender, other.receiver):
            return True
        if topo.interferes(other.sender, self.receiver):
            return True
        return False


@dataclass
class Topology:
    """Undirected neighbor/interference graph.

    Edges are stored as canonical ``(a, b)`` tuples with ``a < b`` (lexicographic).
    """

    edges: set[tuple[str, str]] = field(default_factory=set)
    name: str = "topology"

    @staticmethod
    def canonical(a: str, b: str) -> tuple[str, str]:
        return (a, b) if a < b else (b, a)

    @classmethod
    def from_pairs(cls, pairs: Iterable[tuple[str, str] | list[str] | str],
                   name: str = "topology") -> "Topology":
        topo = cls(name=name)
        for p in pairs:
            if isinstance(p, str):
                # Allow compact "A-R" edge strings.
                a, b = p.split("-", 1)
                topo.edges.add(cls.canonical(a.strip(), b.strip()))
            else:
                a, b = p[0], p[1]
                topo.edges.add(cls.canonical(str(a), str(b)))
        return topo

    def with_edges(self, pairs: Iterable[tuple[str, str]]) -> "Topology":
        return Topology.from_pairs(pairs, name=self.name)

    def has_edge(self, a: str, b: str) -> bool:
        if a == b:
            return True
        return self.canonical(a, b) in self.edges

    def interferes(self, transmitter: str, receiver: str) -> bool:
        """Whether ``transmitter``'s signal is heard/interferes at ``receiver``."""
        return self.has_edge(transmitter, receiver)

    def neighbors(self, node: str) -> list[str]:
        out: list[str] = []
        for a, b in sorted(self.edges):
            if a == node:
                out.append(b)
            elif b == node:
                out.append(a)
        return out

    def edge_strings(self) -> list[str]:
        return [f"{a}-{b}" for a, b in sorted(self.edges)]

    def snapshot(self) -> dict[str, Any]:
        return {"name": self.name, "edges": self.edge_strings()}


@dataclass
class Arrangement:
    aid: str
    generation: int
    mode: str
    issued_at: int
    valid_from: int
    expires_at: int  # exclusive
    grants: list[Grant]
    note: str = ""
    source: str = "scheduler"

    def active_at(self, slot: int) -> bool:
        return self.valid_from <= slot < self.expires_at

    def grants_for_phase(self, phase: int) -> list[Grant]:
        return [g for g in self.grants if g.phase == phase]

    def receivers_booked_at_phase(self, phase: int) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for g in self.grants_for_phase(phase):
            out.setdefault(g.receiver, []).append(g.sender)
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "aid": self.aid,
            "generation": self.generation,
            "mode": self.mode,
            "issued_at": self.issued_at,
            "valid_from": self.valid_from,
            "expires_at": self.expires_at,
            "note": self.note,
            "source": self.source,
            "grants": [
                {"phase": g.phase, "receiver": g.receiver, "sender": g.sender}
                for g in sorted(self.grants, key=lambda g: (g.phase, g.receiver, g.sender))
            ],
        }


@dataclass
class CollisionWindow:
    """A span of global slots in which collisions are possible.

    The span covers ``[start, end)``; ``phases`` lists the frame phases that
    carry the conflicting reservations and ``conflict_slots`` the concrete
    global slots (one per matching phase occurrence) at which the conflict is
    schedulable.  ``realized_slots`` is filled after the run from the frame
    trace.
    """

    cid: str
    start: int
    end: int
    phases: list[int]
    kind: str
    reason: str
    receivers: list[str]
    senders: list[str]
    conflict_slots: list[int] = field(default_factory=list)
    realized_slots: list[int] = field(default_factory=list)
    realized_collision_events: int = 0
    realized_packets_lost: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DoubleBooking:
    slot: int
    frame: int
    phase: int
    receiver: str
    senders: list[str]
    arrangement_ids: list[str]
    context: str = "runtime"  # "runtime" (adopted schedules) or "transition_static"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ReconfigRecord:
    seq: int
    at_slot: int
    frame: int
    trigger: str
    mode_before: Optional[str]
    mode_after: str
    topo_before: list[str]
    topo_after: list[str]
    old_aid: Optional[str]
    new_aid: str
    handover: str
    overlap: Optional[tuple[int, int]]
    windows: list[CollisionWindow] = field(default_factory=list)
    static_violations: list[DoubleBooking] = field(default_factory=list)
    negotiation_transcript: Optional[dict[str, Any]] = None
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "at_slot": self.at_slot,
            "frame": self.frame,
            "trigger": self.trigger,
            "mode_before": self.mode_before,
            "mode_after": self.mode_after,
            "topology_before": self.topo_before,
            "topology_after": self.topo_after,
            "old_arrangement": self.old_aid,
            "new_arrangement": self.new_aid,
            "handover": self.handover,
            "overlap": list(self.overlap) if self.overlap else None,
            "note": self.note,
            "collision_windows": [w.to_dict() for w in self.windows],
            "static_violations": [v.to_dict() for v in self.static_violations],
            "negotiation": self.negotiation_transcript,
        }


@dataclass
class SlotTrace:
    slot: int
    frame: int
    phase: int
    transmissions: list[dict[str, Any]] = field(default_factory=list)
    delivered_pids: list[int] = field(default_factory=list)
    collision_events: list[dict[str, Any]] = field(default_factory=list)
    drops: list[dict[str, Any]] = field(default_factory=list)
    adoptions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FrameResult:
    frame: int
    start_slot: int
    end_slot: int
    arrivals_by_sender: dict[str, int] = field(default_factory=dict)
    transmitted_by_sender: dict[str, int] = field(default_factory=dict)
    delivered_by_sender: dict[str, int] = field(default_factory=dict)
    collision_loss_by_sender: dict[str, int] = field(default_factory=dict)
    timeout_loss_by_sender: dict[str, int] = field(default_factory=dict)
    idle_grants_by_sender: dict[str, int] = field(default_factory=dict)
    collision_slots: list[int] = field(default_factory=list)
    double_booking_slots: list[int] = field(default_factory=list)
    delivered_latencies: list[int] = field(default_factory=list)

    def total(self, key: str) -> int:
        return sum(getattr(self, key).values())

    def to_row(self, senders: list[str]) -> dict[str, Any]:
        row: dict[str, Any] = {"frame": self.frame, "slots": f"{self.start_slot}-{self.end_slot - 1}"}
        for s in senders:
            row[f"arr_{s}"] = self.arrivals_by_sender.get(s, 0)
            row[f"tx_{s}"] = self.transmitted_by_sender.get(s, 0)
            row[f"ok_{s}"] = self.delivered_by_sender.get(s, 0)
            row[f"col_{s}"] = self.collision_loss_by_sender.get(s, 0)
            row[f"to_{s}"] = self.timeout_loss_by_sender.get(s, 0)
        row["collision_slots"] = ",".join(str(t) for t in self.collision_slots) or "-"
        row["db_slots"] = ",".join(str(t) for t in self.double_booking_slots) or "-"
        return row
