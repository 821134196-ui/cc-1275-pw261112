"""Scripted small-topology scenarios with hand-checkable expected numbers.

The canonical verification topology is the hidden-terminal pair:

    A -- R -- B      (A and B are senders, R is their shared receiver;
                      there is NO A-B edge: the senders cannot hear each other)

Every scenario is a pure builder: it returns an :class:`~simwire.engine.Engine`
that the caller runs.  Expected totals are documented alongside each builder
and asserted by ``run_sim.py verify`` and the unittest suite.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .core import FRAME_SLOTS, Arrival, Topology
from .engine import Engine, Event
from .schedule import LinkDemand

F = FRAME_SLOTS

# Canonical hidden shared-receiver topology.
HIDDEN_EDGES = ["A-R", "B-R"]
# Topology after the two senders move into mutual audibility.
HIDDEN_EDGES_HEARD = ["A-R", "B-R", "A-B"]

# Two independent receiver links with spatial reuse of the same phase.
REUSE_T0_EDGES = ["A-R1", "B-R2"]
# Neighbour topology change: cross interference edges appear (nodes move /
# power changes).  Data destinations are unchanged; the reused phase now
# interferes at both receivers.
REUSE_T2_EDGES = ["A-R1", "B-R2", "A-R2", "B-R1"]


def frame_boundary_arrivals(senders_dsts: list[tuple[str, str]], per_frame: int,
                            frames: int, ttl: int, start_frame: int = 0,
                            phase_offset: int = 0) -> list[Arrival]:
    out: list[Arrival] = []
    for f in range(start_frame, start_frame + frames):
        at = f * F + phase_offset
        for src, dst in senders_dsts:
            for _ in range(per_frame):
                out.append(Arrival(at=at, src=src, dst=dst, ttl=ttl))
    return out


def _hidden_topo(edges: Optional[list[str]] = None) -> Topology:
    return Topology.from_pairs(edges or HIDDEN_EDGES, name="hidden_shared_R")


# ---------------------------------------------------------------------------
# V1: fixed planning, light load -> exact delivery, no loss
# ---------------------------------------------------------------------------
def hidden_fixed_happy() -> Engine:
    """8 frames; A/B each get 1 packet per frame (ttl 16); fixed planner gives
    A two phases and B two phases at shared R (greedy placement yields
    A={0,2}, B={1,3}).  Expected: arrived=16, delivered=16, loss=0."""
    arrivals = frame_boundary_arrivals([("A", "R"), ("B", "R")], 1, 8, ttl=16)
    events = [Event(at=0, kind="reconfig", trigger="initial", mode="fixed",
                    handover="barrier", note="central fixed plan")]
    return Engine(
        name="V1 hidden shared-R / fixed / light load",
        topo=_hidden_topo(), arrivals=arrivals, events=events,
        demands=[LinkDemand("A", "R", 2), LinkDemand("B", "R", 2)],
        horizon=8 * F, mode="fixed",
    )


# ---------------------------------------------------------------------------
# V2: fixed planning under overload -> deterministic timeouts
# ---------------------------------------------------------------------------
def hidden_overload_timeouts() -> Engine:
    """4 frames; each sender bursts 2 packets at every frame boundary but holds
    only ONE phase/frame (A@0, B@1); ttl=8.  The second packet of each batch
    expires at the end of slot boundary+7, before the next grant.

    Expected per sender: delivered=4, timeout=4, collision=0.
    Totals: arrived=16, delivered=8, timeout=8."""
    arrivals = frame_boundary_arrivals([("A", "R"), ("B", "R")], 2, 4, ttl=8)
    events = [Event(at=0, kind="reconfig", trigger="initial", mode="fixed",
                    handover="barrier")]
    return Engine(
        name="V2 hidden shared-R / fixed / overload -> timeouts",
        topo=_hidden_topo(), arrivals=arrivals, events=events,
        demands=[LinkDemand("A", "R", 1), LinkDemand("B", "R", 1)],
        horizon=4 * F, mode="fixed",
    )


# ---------------------------------------------------------------------------
# V3: greedy autonomous reuse -> hidden-terminal collisions + monitor catch
# ---------------------------------------------------------------------------
def hidden_greedy_collision() -> Engine:
    """4 frames; one packet per sender per frame; greedy policy books phase 0
    for BOTH senders at R (they cannot hear each other).  Every phase-0 slot
    collides.  Expected: arrived=8, delivered=0, collision_loss=8,
    runtime double-booking violations=4, predicted window slots=[0,8,16,24]
    all realized."""
    arrivals = frame_boundary_arrivals([("A", "R"), ("B", "R")], 1, 4, ttl=16)
    events = [Event(at=0, kind="reconfig", trigger="initial", mode="greedy",
                    handover="barrier", note="autonomous same-phase reuse")]
    return Engine(
        name="V3 hidden shared-R / greedy reuse -> collisions (negative control)",
        topo=_hidden_topo(), arrivals=arrivals, events=events,
        demands=[LinkDemand("A", "R", 1), LinkDemand("B", "R", 1)],
        horizon=4 * F, mode="greedy", greedy_phase=0,
    )


# ---------------------------------------------------------------------------
# R1: topology flip invalidates formerly safe spatial reuse
# ---------------------------------------------------------------------------
def reuse_flip(mode: str = "negotiate") -> Engine:
    """6 frames.  Frames 0-1 topology T0 has two independent links A->R1 and
    B->R2; phase 0 is safely reused (2 deliveries/frame).  At slot 16 the
    neighbor graph gains cross-interference edges (T2); the old reuse plan
    stays live until the reconfiguration at slot 32.  Slots 16 and 24
    (phase 0) therefore collide (4 packets lost).  At 32 negotiation/fixed
    replans disjoint phases (A@0->R1, B@1->R2); frames 4-5 are clean.

    Expected: arrived=12, delivered=8, collision_loss=4, timeout=0,
    safety violations=0 (no shared-receiver double booking: receivers differ),
    exposure window conflict_slots=[16,24] == realized_slots."""
    arrivals = frame_boundary_arrivals([("A", "R1"), ("B", "R2")], 1, 6, ttl=16)
    events = [
        Event(at=0, kind="reconfig", trigger="initial", mode=mode, handover="barrier"),
        Event(at=16, kind="topo", edges=REUSE_T2_EDGES,
              note="neighbor topology change: cross interference appears"),
        Event(at=32, kind="reconfig", trigger="topology_change", mode=mode,
              handover="barrier", exposure_since=16,
              topo_before=REUSE_T0_EDGES, topo_after=REUSE_T2_EDGES,
              note="replan under new topology: reuse withdrawn, disjoint phases"),
    ]
    return Engine(
        name=f"R1 reuse-flip topology change / {mode}",
        topo=Topology.from_pairs(REUSE_T0_EDGES, name="reuse-T0-independent-links"),
        arrivals=arrivals, events=events,
        demands=[LinkDemand("A", "R1", 1), LinkDemand("B", "R2", 1)],
        horizon=6 * F, mode=mode,
    )


# ---------------------------------------------------------------------------
# M1: one run that switches fixed planning -> neighbor negotiation mid-run,
#     plus a topology change that makes A and B audible.
# ---------------------------------------------------------------------------
def mode_switch_narrative() -> Engine:
    """12 frames on the hidden shared-R topology.
    t=0..31  fixed plan A@0/B@1 (disjoint, clean).
    t=32     topology change: A-B edge added (senders become audible); fixed
             plan recomputed at a barrier (same phases; no conflict window).
    t=48     switch to neighbor negotiation; claim exchange confirms the same
             disjoint assignment; clean through t=95.
    Expected: arrived=24, delivered=24, loss=0, violations=0, 3 records."""
    arrivals = frame_boundary_arrivals([("A", "R"), ("B", "R")], 1, 12, ttl=16)
    events = [
        Event(at=0, kind="reconfig", trigger="initial", mode="fixed", handover="barrier"),
        Event(at=32, kind="reconfig", trigger="topology_change", mode="fixed",
              handover="barrier", edges=HIDDEN_EDGES_HEARD,
              topo_before=HIDDEN_EDGES, topo_after=HIDDEN_EDGES_HEARD,
              note="A and B move into mutual audibility"),
        Event(at=48, kind="reconfig", trigger="mode_switch", mode="negotiate",
              handover="barrier", note="switch fixed planning -> neighbor negotiation"),
    ]
    return Engine(
        name="M1 fixed->negotiate switch with topology change",
        topo=_hidden_topo(), arrivals=arrivals, events=events,
        demands=[LinkDemand("A", "R", 1), LinkDemand("B", "R", 1)],
        horizon=12 * F, mode="fixed",
    )


# ---------------------------------------------------------------------------
# O1: lease-overlap handover, compatible new plan + staggered adoption
# ---------------------------------------------------------------------------
def overlap_safe() -> Engine:
    """48 slots.  G0 (lease [0,32)): A@0, B@2 at R.  At t=16 a reconfiguration
    issues G1 (lease [16,48)) that keeps phase ownership compatible with G0
    (A stays owner of phase 0, B of phase 2) and adds A@1, B@3 capacity.
    A adopts immediately; B adopts 4 slots later (mixed generations in
    [16,20)).  The cross-generation check and the runtime monitor must both
    report zero double bookings; all 12 packets delivered."""
    arrivals = frame_boundary_arrivals([("A", "R"), ("B", "R")], 1, 6, ttl=24)
    g0 = [
        {"phase": 0, "receiver": "R", "sender": "A"},
        {"phase": 2, "receiver": "R", "sender": "B"},
    ]
    g1 = [
        {"phase": 0, "receiver": "R", "sender": "A"},
        {"phase": 1, "receiver": "R", "sender": "A"},
        {"phase": 2, "receiver": "R", "sender": "B"},
        {"phase": 3, "receiver": "R", "sender": "B"},
    ]
    events = [
        Event(at=0, kind="reconfig", trigger="initial", mode="fixed", handover="barrier",
              grants=g0, expires_at=32),
        Event(at=16, kind="reconfig", trigger="refresh", mode="fixed",
              handover="overlap_compatible", grants=g1, expires_at=48,
              adopt_delays={"A": 0, "B": 4},
              note="lease-overlap handover with phase-ownership preserved"),
    ]
    return Engine(
        name="O1 lease overlap / compatible handover (safe)",
        topo=_hidden_topo(), arrivals=arrivals, events=events,
        demands=[LinkDemand("A", "R", 2), LinkDemand("B", "R", 2)],
        horizon=6 * F, mode="fixed",
    )


# ---------------------------------------------------------------------------
# O2: lease-overlap handover with an incompatible reassign -> monitor catches
# ---------------------------------------------------------------------------
def overlap_unsafe() -> Engine:
    """32 slots.  G0: A@0, B@2 (lease [0,32)).  At t=16 G1 swaps ownership:
    B@0, A@2.  B adopts G1 immediately; A keeps G0 for 4 more slots.  At
    t=16 (phase 0) A (old) and B (new) both book R -> realized double booking
    and collision (2 packets lost); the static transition check lists the
    phase-0 conflict over [16,32) with predictable slots [16,24], of which
    only 16 is executed as a mixed-generation collision.

    Expected: arrived=8, delivered=6, collision_loss=2, timeout=0,
    runtime violations=1, static violations=1."""
    arrivals = frame_boundary_arrivals([("A", "R"), ("B", "R")], 1, 4, ttl=16)
    g0 = [
        {"phase": 0, "receiver": "R", "sender": "A"},
        {"phase": 2, "receiver": "R", "sender": "B"},
    ]
    g1 = [
        {"phase": 0, "receiver": "R", "sender": "B"},
        {"phase": 2, "receiver": "R", "sender": "A"},
    ]
    events = [
        Event(at=0, kind="reconfig", trigger="initial", mode="fixed", handover="barrier",
              grants=g0, expires_at=32),
        Event(at=16, kind="reconfig", trigger="refresh", mode="fixed",
              handover="overlap_unsafe", grants=g1, expires_at=48,
              adopt_delays={"A": 4, "B": 0},
              note="incompatible lease overlap: phase 0 reassigned while A still on G0"),
    ]
    return Engine(
        name="O2 lease overlap / incompatible reassignment (detected)",
        topo=_hidden_topo(), arrivals=arrivals, events=events,
        demands=[LinkDemand("A", "R", 1), LinkDemand("B", "R", 1)],
        horizon=4 * F, mode="fixed",
    )


@dataclass
class Expected:
    arrived: int
    delivered: int
    collision: int
    timeout: int
    runtime_violations: int
    records: int
    realized_window_slots: Optional[list[int]] = None


def verify_suite() -> list[tuple[str, Engine, Expected]]:
    """The deterministic cross-check suite used by ``run_sim.py verify``."""
    return [
        ("V1-fixed-happy", hidden_fixed_happy(),
         Expected(16, 16, 0, 0, 0, 1)),
        ("V2-overload-timeout", hidden_overload_timeouts(),
         Expected(16, 8, 0, 8, 0, 1)),
        ("V3-greedy-collision", hidden_greedy_collision(),
         Expected(8, 0, 8, 0, 4, 1, realized_window_slots=[0, 8, 16, 24])),
        ("R1-reuse-flip", reuse_flip("negotiate"),
         Expected(12, 8, 4, 0, 0, 2, realized_window_slots=[16, 24])),
        ("M1-mode-switch", mode_switch_narrative(),
         Expected(24, 24, 0, 0, 0, 3)),
        ("O1-overlap-safe", overlap_safe(),
         Expected(12, 12, 0, 0, 0, 2)),
        ("O2-overlap-unsafe", overlap_unsafe(),
         Expected(8, 6, 2, 0, 1, 2, realized_window_slots=[16])),
    ]


def demo_acts() -> list[Engine]:
    """Rich narrative acts for ``run_sim.py demo``."""
    return [
        mode_switch_narrative(),
        reuse_flip("negotiate"),
        hidden_fixed_happy(),
        hidden_overload_timeouts(),
        overlap_safe(),
        overlap_unsafe(),
        hidden_greedy_collision(),
    ]
