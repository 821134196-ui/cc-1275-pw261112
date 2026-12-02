"""Schedule construction, collision-window analysis and the safety monitor."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional, Sequence

from .core import (
    FRAME_SLOTS,
    Arrangement,
    CollisionWindow,
    DoubleBooking,
    Grant,
    Topology,
    phase_of,
)


@dataclass
class LinkDemand:
    """A sender->receiver link that needs ``slots_per_frame`` phases."""

    sender: str
    receiver: str
    slots_per_frame: int = 1
    preferred_phases: tuple[int, ...] = ()


@dataclass
class PlanContext:
    at_slot: int
    generation: int
    mode: str
    topo: Topology
    demands: list[LinkDemand]
    old: Optional[Arrangement] = None
    handover: str = "barrier"
    valid_from: Optional[int] = None
    expires_at: Optional[int] = None
    seed: int = 0


def place_grants(topo: Topology, demands: list[LinkDemand],
                 preferred: Optional[dict[str, tuple[int, ...]]] = None) -> list[Grant]:
    """Conflict-aware greedy phase placement (graph colouring of the conflict
    graph induced by the topology).  Phases are reused across non-conflicting
    links (spatial reuse).  Deterministic ordering."""
    preferred = preferred or {}
    # Deterministic demand order: receiver then sender.
    demands = sorted(demands, key=lambda d: (d.receiver, d.sender))
    placed: list[Grant] = []
    remaining = {id(d): d.slots_per_frame for d in demands}
    max_need = max((d.slots_per_frame for d in demands), default=1)
    # Candidate phase order per demand: preferred first, then 0..F-1.
    for _round in range(FRAME_SLOTS * max(1, max_need) + 1):
        progressed = False
        for d in demands:
            if remaining[id(d)] <= 0:
                continue
            pref = list(preferred.get(d.sender, ())) + list(d.preferred_phases)
            candidates = list(dict.fromkeys([p % FRAME_SLOTS for p in pref] + list(range(FRAME_SLOTS))))
            for k in candidates:
                candidate = Grant(phase=k, receiver=d.receiver, sender=d.sender)
                same_phase = [g for g in placed if g.phase == k]
                # One radio cannot transmit twice in one slot.
                if any(g.sender == d.sender for g in same_phase):
                    continue
                if all(not g.conflict_with(candidate, topo) for g in same_phase):
                    placed.append(candidate)
                    remaining[id(d)] -= 1
                    progressed = True
                    break
        if all(v <= 0 for v in remaining.values()):
            break
        if not progressed:
            break
    return sorted(placed, key=lambda g: (g.phase, g.receiver, g.sender))


class Scheduler:
    name = "base"

    def plan(self, ctx: PlanContext) -> Arrangement:
        raise NotImplementedError

    def _make_arrangement(self, ctx: PlanContext, grants: list[Grant],
                         valid_from: int, expires_at: int,
                         source: str = "scheduler", note: str = "") -> Arrangement:
        return Arrangement(
            aid=f"G{ctx.generation}",
            generation=ctx.generation,
            mode=ctx.mode,
            issued_at=ctx.at_slot,
            valid_from=valid_from,
            expires_at=expires_at,
            grants=grants,
            note=note,
            source=source,
        )


class FixedPlanner(Scheduler):
    """Central fixed planning: a complete topology-aware TDMA plan computed
    from the current neighbor graph.  Always produces a conflict-free plan."""

    name = "fixed"

    def plan(self, ctx: PlanContext) -> Arrangement:
        vf = ctx.valid_from if ctx.valid_from is not None else ctx.at_slot
        exp = ctx.expires_at if ctx.expires_at is not None else ctx.at_slot + 4 * FRAME_SLOTS
        grants = place_grants(ctx.topo, ctx.demands)
        return self._make_arrangement(
            ctx, grants, vf, exp, source="fixed_planner",
            note="central topology-aware disjoint/reuse plan",
        )


class NegotiationScheduler(Scheduler):
    """Distributed neighbor negotiation (a deterministic round-based model of
    claim/grant exchange over the topology graph).

    Each sender claims phases and broadcasts them to its neighbors; claims are
    committed in deterministic order whenever no conflicting claim (same
    receiver or topology interference) has been committed; rejected claimants
    retry at the next phase.  The transcript is returned on ``last_transcript``
    so reports can show the negotiation rounds.
    """

    name = "negotiate"

    def __init__(self, max_rounds: int = FRAME_SLOTS):
        self.max_rounds = max_rounds
        self.last_transcript: dict[str, Any] = {"rounds": []}

    def plan(self, ctx: PlanContext) -> Arrangement:
        vf = ctx.valid_from if ctx.valid_from is not None else ctx.at_slot
        exp = ctx.expires_at if ctx.expires_at is not None else ctx.at_slot + 4 * FRAME_SLOTS
        demands = sorted(ctx.demands, key=lambda d: (d.receiver, d.sender))

        def key_of(d: LinkDemand) -> str:
            return d.sender + "->" + d.receiver

        need = {key_of(d): d.slots_per_frame for d in demands}
        committed: list[Grant] = []
        rounds: list[dict] = []
        # Per-link next phase to try.  Seed from the same link's old grant so
        # a stable schedule is reused across reconfigurations; every rejection
        # or commit advances the candidate so a losing claim never repeats.
        cand: dict[str, int] = {key_of(d): 0 for d in demands}
        if ctx.old is not None:
            old_phase: dict[tuple[str, str], int] = {}
            for g in ctx.old.grants:
                old_phase.setdefault((g.sender, g.receiver), g.phase)
            for d in demands:
                cand[key_of(d)] = old_phase.get((d.sender, d.receiver), 0)

        for rnd in range(1, self.max_rounds + 1):
            claims: list[Grant] = []
            for d in demands:
                key = key_of(d)
                if need[key] <= 0:
                    continue
                k = cand[key] % FRAME_SLOTS
                # Never re-claim a phase this exact link already owns.
                while any(g.phase == k and g.sender == d.sender and g.receiver == d.receiver
                          for g in committed):
                    cand[key] = (cand[key] + 1) % FRAME_SLOTS
                    k = cand[key]
                claims.append(Grant(phase=k, receiver=d.receiver, sender=d.sender))
            if not claims:
                break
            # Claims are exchanged over neighbor links; the deterministic commit
            # order resolves conflicts using the current topology conflict graph.
            round_info = {"round": rnd, "claims": [_grant_dict(g) for g in claims],
                          "messages": _neighbor_messages(ctx.topo, claims),
                          "committed": [], "rejected": []}
            for cand_g in sorted(claims, key=lambda g: (g.phase, g.receiver, g.sender)):
                key = cand_g.sender + "->" + cand_g.receiver
                if any(c.sender == cand_g.sender and c.receiver == cand_g.receiver
                       and c.phase == cand_g.phase for c in committed):
                    continue
                if all(not c.conflict_with(cand_g, ctx.topo)
                       for c in committed if c.phase == cand_g.phase):
                    committed.append(cand_g)
                    need[key] -= 1
                    round_info["committed"].append(_grant_dict(cand_g))
                else:
                    round_info["rejected"].append(_grant_dict(cand_g))
                # Advance this link's candidate after every outcome so the next
                # round tries a fresh phase (retry-after-rejection semantics).
                cand[key] = (cand[key] + 1) % FRAME_SLOTS
            rounds.append(round_info)
            if all(v <= 0 for v in need.values()):
                break
        self.last_transcript = {
            "protocol": "claim-exchange-over-neighbor-links",
            "topology_edges": ctx.topo.edge_strings(),
            "rounds": rounds,
            "committed": [_grant_dict(g) for g in sorted(
                committed, key=lambda g: (g.phase, g.receiver, g.sender))],
            "unmet_demands": {k: v for k, v in need.items() if v > 0},
        }
        return self._make_arrangement(
            ctx, sorted(committed, key=lambda g: (g.phase, g.receiver, g.sender)),
            vf, exp, source="neighbor_negotiation",
            note="conflict-free reservations agreed over neighbor messages",
        )


class GreedyScheduler(Scheduler):
    """Unsafe control policy: each sender autonomously reuses its preferred
    phase without consulting neighbors.  This reproduces the hidden-terminal
    collision and is used to prove the monitor/window analysis catches it."""

    name = "greedy"

    def __init__(self, preferred_phase: int = 0):
        self.preferred_phase = preferred_phase

    def plan(self, ctx: PlanContext) -> Arrangement:
        vf = ctx.valid_from if ctx.valid_from is not None else ctx.at_slot
        exp = ctx.expires_at if ctx.expires_at is not None else ctx.at_slot + 4 * FRAME_SLOTS
        grants = [
            Grant(phase=self.preferred_phase % FRAME_SLOTS, receiver=d.receiver, sender=d.sender)
            for d in sorted(ctx.demands, key=lambda d: (d.receiver, d.sender))
            if d.slots_per_frame > 0
        ]
        return self._make_arrangement(
            ctx, grants, vf, exp, source="autonomous_greedy_reuse",
            note="no neighbor coordination; same phase reused by all senders",
        )


def _grant_dict(g: Grant) -> dict[str, int | str]:
    return {"phase": g.phase, "receiver": g.receiver, "sender": g.sender}


def _neighbor_messages(topo: Topology, claims: list[Grant]) -> list[dict[str, str]]:
    msgs: list[dict[str, str]] = []
    for c in claims:
        recipients = set(topo.neighbors(c.sender)) | {c.receiver}
        for r in sorted(recipients):
            msgs.append({"from": c.sender, "to": r,
                         "type": "CLAIM", "phase": str(c.phase), "receiver": c.receiver})
    return msgs


# ---------------------------------------------------------------------------
# Collision-window analysis
# ---------------------------------------------------------------------------

def find_conflicts_at_slot(slot: int, grants: Sequence[Grant], topo: Topology
                           ) -> list[tuple[Grant, Grant]]:
    """Return conflicting grant pairs at the phase of ``slot``."""
    k = phase_of(slot)
    here = [g for g in grants if g.phase == k]
    pairs: list[tuple[Grant, Grant]] = []
    for i in range(len(here)):
        for j in range(i + 1, len(here)):
            if here[i].conflict_with(here[j], topo):
                pairs.append((here[i], here[j]))
    return pairs


def analyze_windows(window_id_prefix: str, start: int, end: int,
                   grants_by_slot: Sequence[Sequence[Grant]],
                   topo: Topology, kind: str, reason: str) -> list[CollisionWindow]:
    """Scan ``[start, end)``; ``grants_by_slot[t-start]`` are the grants that
    are schedulable at slot ``t``.  Merge consecutive conflict occurrences by
    their recurring phase signature into :class:`CollisionWindow` objects."""
    # Group concrete conflict slots by signature (kind-independent key).
    groups: dict[tuple, dict] = {}
    order: list[tuple] = []
    for t in range(start, end):
        pairs = find_conflicts_at_slot(t, grants_by_slot[t - start], topo)
        if not pairs:
            continue
        recv = sorted({p[0].receiver for p in pairs} | {p[1].receiver for p in pairs})
        send = sorted({p[0].sender for p in pairs} | {p[1].sender for p in pairs})
        phases = sorted({phase_of(t)})
        same_recv = any(a.receiver == b.receiver for a, b in pairs)
        sig = (tuple(recv), tuple(send), tuple(phases),
               "same_receiver" if same_recv else "cross_receiver")
        if sig not in groups:
            groups[sig] = {"start": t, "end": t + 1, "slots": [], "phases": set(),
                           "receivers": recv, "senders": send, "same_recv": same_recv}
            order.append(sig)
        g = groups[sig]
        g["end"] = t + 1
        g["slots"].append(t)
        g["phases"].update(phases)
    windows: list[CollisionWindow] = []
    for i, sig in enumerate(order, 1):
        g = groups[sig]
        wkind = "same_receiver_double_booking" if g["same_recv"] else kind
        windows.append(CollisionWindow(
            cid=f"{window_id_prefix}-CW{i}",
            start=g["start"], end=g["end"],
            phases=sorted(g["phases"]),
            kind=wkind,
            reason=reason,
            receivers=list(g["receivers"]),
            senders=list(g["senders"]),
            conflict_slots=list(g["slots"]),
        ))
    return windows


def arrangement_grants_over_interval(arr: Arrangement, start: int, end: int) -> list[list[Grant]]:
    """Grants schedulable at each slot of ``[start, end)`` for one arrangement
    (only slots inside the arrangement lease are covered)."""
    out: list[list[Grant]] = []
    for t in range(start, end):
        if arr.active_at(t):
            out.append(list(arr.grants))
        else:
            out.append([])
    return out


def union_grants_over_interval(arrangements: Sequence[Arrangement], start: int, end: int
                               ) -> list[list[Grant]]:
    out: list[list[Grant]] = []
    for t in range(start, end):
        grants: list[Grant] = []
        for a in arrangements:
            if a.active_at(t):
                grants.extend(a.grants)
        out.append(grants)
    return out


def transition_static_violations(old: Optional[Arrangement], new: Arrangement,
                                 overlap_start: int, overlap_end: int) -> list[DoubleBooking]:
    """Cross-generation check for a lease overlap.

    For every frame phase, if the old and new arrangements book the same
    receiver to *different* senders, mixed adoption could double-book the
    receiver while the old lease is still live.
    """
    violations: list[DoubleBooking] = []
    if old is None or overlap_end <= overlap_start:
        return violations
    for k in range(FRAME_SLOTS):
        old_map = old.receivers_booked_at_phase(k)
        new_map = new.receivers_booked_at_phase(k)
        for r in sorted(set(old_map) & set(new_map)):
            old_senders = set(old_map[r])
            new_senders = set(new_map[r])
            # A violation exists if the two generations do not agree on the
            # sole owner (each safe plan has <=1 sender per receiver/phase).
            union = old_senders | new_senders
            if len(union) > 1:
                t = overlap_start + k  # representative slot in overlap
                violations.append(DoubleBooking(
                    slot=t, frame=t // FRAME_SLOTS, phase=k, receiver=r,
                    senders=sorted(union),
                    arrangement_ids=[old.aid, new.aid],
                    context="transition_static",
                ))
    return violations


# ---------------------------------------------------------------------------
# Runtime safety monitor
# ---------------------------------------------------------------------------

class SafetyMonitor:
    """Checks the no-double-booking invariant on the executed schedules."""

    def __init__(self) -> None:
        self.violations: list[DoubleBooking] = []
        self.checked_slots = 0

    def check_adopted(self, slot: int, adopted: dict[str, Arrangement]) -> list[DoubleBooking]:
        """Inspect the arrangements each sender is actually executing at
        ``slot``.  Returns (and records) any receiver booked to >=2 senders."""
        self.checked_slots += 1
        phase = phase_of(slot)
        # receiver -> {sender: aid}
        bookings: dict[str, dict[str, str]] = {}
        for sender, arr in adopted.items():
            if not arr.active_at(slot):
                continue
            for g in arr.grants_for_phase(phase):
                if g.sender != sender:
                    # Arrangement belongs to another sender's plan; the engine
                    # adopts whole arrangements per sender, so ignore mismatches.
                    continue
                bookings.setdefault(g.receiver, {})[sender] = arr.aid
        found: list[DoubleBooking] = []
        for r, owners in bookings.items():
            if len(owners) > 1:
                db = DoubleBooking(
                    slot=slot, frame=slot // FRAME_SLOTS, phase=phase, receiver=r,
                    senders=sorted(owners), arrangement_ids=sorted(set(owners.values())),
                    context="runtime",
                )
                found.append(db)
                self.violations.append(db)
        return found

    @property
    def ok(self) -> bool:
        return not self.violations
