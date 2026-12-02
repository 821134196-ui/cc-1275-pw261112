"""Frame-by-frame simulation engine.

The engine is deliberately discrete and deterministic: one loop iteration is
one slot.  Every decision (arrivals, adopted arrangement, scheduled grants,
collision resolution, timeout aging) is recorded in :class:`SlotTrace` and
rolled up into :class:`~simwire.core.FrameResult` rows.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional

from .core import (
    FRAME_SLOTS,
    Arrival,
    Arrangement,
    CollisionWindow,
    DropReason,
    FrameResult,
    Grant,
    Mode,
    Packet,
    ReconfigRecord,
    SlotTrace,
    Topology,
    frame_of,
    phase_of,
)
from .schedule import (
    LinkDemand,
    NegotiationScheduler,
    FixedPlanner,
    GreedyScheduler,
    PlanContext,
    SafetyMonitor,
    analyze_windows,
    arrangement_grants_over_interval,
    transition_static_violations,
    union_grants_over_interval,
)


def build_scheduler(mode: str, greedy_phase: int = 0):
    if mode == Mode.FIXED.value:
        return FixedPlanner()
    if mode == Mode.NEGOTIATE.value:
        return NegotiationScheduler()
    if mode == Mode.GREEDY.value:
        return GreedyScheduler(preferred_phase=greedy_phase)
    raise ValueError(f"unknown mode: {mode!r}")


@dataclass
class Event:
    """A scripted event at global slot ``at``."""

    at: int
    kind: str = "reconfig"               # "topo" | "reconfig"
    edges: Optional[list[str]] = None   # for kind="topo": full edge set afterwards
    trigger: str = "reconfig"
    mode: Optional[str] = None           # switch scheduler mode at this reconfig
    handover: str = "barrier"
    adopt_delay: int = 0                 # uniform staggered adoption delay (slots)
    adopt_delays: Optional[dict[str, int]] = None
    grants: Optional[list[dict[str, Any]]] = None   # explicit plan grants
    demands: Optional[list[LinkDemand]] = None     # override planner demands
    expires_at: Optional[int] = None
    exposure_since: Optional[int] = None # topo-change slot whose stale window to analyze
    topo_before: Optional[list[str]] = None
    topo_after: Optional[list[str]] = None
    note: str = ""


@dataclass
class Engine:
    name: str
    topo: Topology
    arrivals: list[Arrival]
    events: list[Event]
    demands: list[LinkDemand]
    horizon: int
    mode: str = Mode.FIXED.value
    seed: int = 0
    greedy_phase: int = 0

    def __post_init__(self) -> None:
        self.senders: list[str] = sorted(
            {a.src for a in self.arrivals} | {d.sender for d in self.demands}
        )
        self._arrivals_at: dict[int, list[Arrival]] = {}
        for a in self.arrivals:
            self._arrivals_at.setdefault(a.at, []).append(a)
        self._events = sorted(self.events, key=lambda e: (e.at, 0 if e.kind == "topo" else 1))
        self._ev_idx = 0
        self.scheduler = build_scheduler(self.mode, self.greedy_phase)
        self.generation = 0
        self.pid_seq = 0
        self._pid_born: dict[int, int] = {}
        self.queues: dict[str, list[Packet]] = {s: [] for s in self.senders}
        self.adopted: dict[str, Arrangement] = {}
        self.current: Optional[Arrangement] = None
        self.arrangements: dict[str, Arrangement] = {}
        self.pending_adoptions: list[tuple[int, str, str]] = []
        self.records: list[ReconfigRecord] = []
        self.slot_traces: list[SlotTrace] = []
        self.frame_results: list[FrameResult] = []
        self.topo_history: list[tuple[int, list[str]]] = [(0, self.topo.edge_strings())]
        self.monitor = SafetyMonitor()
        self._frame: Optional[FrameResult] = None
        self._trace: Optional[SlotTrace] = None
        self._ran = False

    # ------------------------------------------------------------------ run
    def run(self) -> "Engine":
        for t in range(self.horizon):
            self._process_events(t)
            self._run_slot(t)
        if self._frame is not None and self._frame.start_slot < self.horizon:
            self.frame_results.append(self._frame)
            self._frame = None
        self._annotate_windows()
        self._ran = True
        return self

    def _process_events(self, t: int) -> None:
        while self._ev_idx < len(self._events) and self._events[self._ev_idx].at <= t:
            ev = self._events[self._ev_idx]
            self._ev_idx += 1
            if ev.at < t:
                # Event scheduled in the past (should not happen with scripts);
                # still process it at the current slot.
                pass
            if ev.kind == "topo":
                if ev.edges is not None:
                    self.topo = Topology.from_pairs(ev.edges, name=f"topo@{t}")
                    self.topo_history.append((t, self.topo.edge_strings()))
            elif ev.kind == "reconfig":
                self._do_reconfig(ev, t)

    def _process_adoptions(self, t: int) -> None:
        due = [p for p in self.pending_adoptions if p[0] <= t]
        self.pending_adoptions = [p for p in self.pending_adoptions if p[0] > t]
        for _at, sender, aid in due:
            arr = self.arrangements[aid]
            self.adopted[sender] = arr
            if self._trace is not None:
                self._trace.adoptions.append(f"{sender}->{aid}@{t}")

    # ------------------------------------------------------------- reconfig
    def _do_reconfig(self, ev: Event, t: int) -> None:
        mode_before = self.current.mode if self.current is not None else None
        if ev.mode is not None:
            self.scheduler = build_scheduler(ev.mode, self.greedy_phase)
        mode_after = ev.mode or (self.current.mode if self.current is not None else self.mode)

        old = self.current
        # Capture the topology as it was BEFORE this event (a reconfig event
        # may itself carry a topology change).
        before_edges = ev.topo_before or self.topo.edge_strings()
        if ev.edges is not None:
            self.topo = Topology.from_pairs(ev.edges, name=f"topo@{t}")
            self.topo_history.append((t, self.topo.edge_strings()))
        after_edges = ev.topo_after or self.topo.edge_strings()

        self.generation += 1
        gen = self.generation
        if ev.grants is not None:
            grants = [Grant(phase=int(g["phase"]), receiver=g["receiver"], sender=g["sender"])
                      for g in ev.grants]
            new = Arrangement(
                aid=f"G{gen}", generation=gen, mode=mode_after, issued_at=t,
                valid_from=t, expires_at=ev.expires_at or self.horizon,
                grants=grants, source="scripted", note=ev.note,
            )
        else:
            ctx = PlanContext(
                at_slot=t, generation=gen, mode=mode_after, topo=self.topo,
                demands=ev.demands or self.demands, old=old, handover=ev.handover,
                valid_from=t, expires_at=ev.expires_at or self.horizon, seed=self.seed,
            )
            new = self.scheduler.plan(ctx)

        # ---- collision-window analysis (before mutating the old lease) ----
        windows: list[CollisionWindow] = []
        seq = len(self.records) + 1
        if ev.exposure_since is not None and ev.exposure_since < t and old is not None:
            grants_by_slot = union_grants_over_interval([old], ev.exposure_since, t)
            windows += analyze_windows(
                f"R{seq}-exposure", ev.exposure_since, t, grants_by_slot, self.topo,
                kind="topology_interference_reuse",
                reason=(f"topology changed at slot {ev.exposure_since}; old arrangement "
                        f"{old.aid} still executed until reconfiguration at {t}"),
            )
        overlap: Optional[tuple[int, int]] = None
        static_violations = []
        if ev.handover in ("overlap_compatible", "overlap_unsafe") and old is not None:
            overlap_end = old.expires_at
            if overlap_end > t:
                overlap = (t, overlap_end)
                grants_by_slot = union_grants_over_interval([old, new], t, overlap_end)
                windows += analyze_windows(
                    f"R{seq}-transition", t, overlap_end, grants_by_slot, self.topo,
                    kind="transition_mixed_generation",
                    reason=(f"old {old.aid} lease live until {overlap_end}; new {new.aid} "
                            f"starts at {t}; mixed adoption may occur"),
                )
                static_violations = transition_static_violations(old, new, t, overlap_end)
        # Conflict windows inherent to the new plan itself.
        plan_end = min(new.expires_at, t + 4 * FRAME_SLOTS)
        windows += analyze_windows(
            f"R{seq}-plan", new.valid_from, plan_end,
            arrangement_grants_over_interval(new, new.valid_from, plan_end),
            self.topo, kind="schedule_conflict",
            reason=f"conflicts admitted by new arrangement {new.aid} under current topology",
        )

        # ---- commit the handover ----
        if ev.handover == "barrier" and old is not None:
            old.expires_at = t  # old arrangement stops exactly at the boundary
        self.arrangements[new.aid] = new
        self.current = new

        delays = ev.adopt_delays or {s: ev.adopt_delay for s in self.senders}
        for s in self.senders:
            d = 0 if ev.handover == "barrier" else int(delays.get(s, ev.adopt_delay))
            if d <= 0:
                self.adopted[s] = new
            else:
                self.pending_adoptions.append((t + d, s, new.aid))

        transcript = None
        if isinstance(self.scheduler, NegotiationScheduler):
            transcript = self.scheduler.last_transcript

        rec = ReconfigRecord(
            seq=seq, at_slot=t, frame=frame_of(t), trigger=ev.trigger,
            mode_before=mode_before, mode_after=mode_after,
            topo_before=list(before_edges), topo_after=list(after_edges),
            old_aid=old.aid if old is not None else None, new_aid=new.aid,
            handover=ev.handover, overlap=overlap, windows=windows,
            static_violations=static_violations,
            negotiation_transcript=transcript, note=ev.note,
        )
        self.records.append(rec)

    # ------------------------------------------------------------- one slot
    def _start_frame_if_needed(self, t: int) -> None:
        if phase_of(t) == 0:
            self._frame = FrameResult(frame=frame_of(t), start_slot=t, end_slot=t + FRAME_SLOTS)

    def _run_slot(self, t: int) -> None:
        self._start_frame_if_needed(t)
        assert self._frame is not None
        k = phase_of(t)
        tr = SlotTrace(slot=t, frame=frame_of(t), phase=k)
        self._trace = tr
        self._process_adoptions(t)

        # 1) arrivals at slot start
        for arr in self._arrivals_at.get(t, []):
            pkt = Packet(pid=self.pid_seq, src=arr.src, dst=arr.dst, born=t, ttl=arr.ttl)
            self.pid_seq += 1
            self._pid_born[pkt.pid] = t
            self.queues[arr.src].append(pkt)
            self._frame.arrivals_by_sender[arr.src] = (
                self._frame.arrivals_by_sender.get(arr.src, 0) + 1
            )

        # 2) safety invariant over the schedules actually adopted
        db_found = self.monitor.check_adopted(t, self.adopted)
        if db_found:
            self._frame.double_booking_slots.append(t)

        # 3) build scheduled transmissions from adopted arrangements
        txs: list[dict[str, Any]] = []
        seen_senders: set[str] = set()
        for s in self.senders:
            arr = self.adopted.get(s)
            if arr is None or not arr.active_at(t):
                continue
            grants_here = [g for g in arr.grants_for_phase(k) if g.sender == s]
            if not grants_here:
                continue
            # One radio -> at most one transmission per sender per slot.
            g = grants_here[0]
            if len(grants_here) > 1:
                g = grants_here[0]
            q = self.queues[s]
            if not q:
                self._frame.idle_grants_by_sender[s] = (
                    self._frame.idle_grants_by_sender.get(s, 0) + 1
                )
                continue
            pkt = q[0]
            txs.append({"slot": t, "src": s, "dst": g.receiver, "pid": pkt.pid,
                        "aid": arr.aid, "phase": k})
            self._frame.transmitted_by_sender[s] = (
                self._frame.transmitted_by_sender.get(s, 0) + 1
            )
        tr.transmissions = txs

        # 4) PHY: interference at each intended receiver
        failed_pids: set[int] = set()
        failed_by_tx: dict[int, list[dict[str, Any]]] = {}  # pid -> interferers
        for tx in txs:
            interferers = [
                o for o in txs
                if o["pid"] != tx["pid"]
                and (o["dst"] == tx["dst"] or self.topo.interferes(o["src"], tx["dst"]))
            ]
            if interferers:
                failed_pids.add(tx["pid"])
                failed_by_tx[tx["pid"]] = interferers

        if failed_pids:
            # One collision event per slot, summarising every conflicting cluster.
            recv_set = sorted({tx["dst"] for tx in txs if tx["pid"] in failed_pids})
            send_set = sorted({tx["src"] for tx in txs if tx["pid"] in failed_pids})
            lost = len(failed_pids)
            tr.collision_events.append({
                "slot": t, "phase": k, "receivers": recv_set, "senders": send_set,
                "packets_lost": lost, "pids": sorted(failed_pids),
                "double_booking": any(
                    o["dst"] == tx["dst"]
                    for tx in txs if tx["pid"] in failed_pids
                    for o in failed_by_tx[tx["pid"]]
                ),
            })
            self._frame.collision_slots.append(t)
            for tx in txs:
                if tx["pid"] in failed_pids:
                    q = self.queues[tx["src"]]
                    if q and q[0].pid == tx["pid"]:
                        q.pop(0)
                    self._frame.collision_loss_by_sender[tx["src"]] = (
                        self._frame.collision_loss_by_sender.get(tx["src"], 0) + 1
                    )
                    tr.drops.append({"pid": tx["pid"], "src": tx["src"], "dst": tx["dst"],
                                     "reason": DropReason.COLLISION.value})

        # 5) successful deliveries
        for tx in txs:
            if tx["pid"] in failed_pids:
                continue
            q = self.queues[tx["src"]]
            if q and q[0].pid == tx["pid"]:
                q.pop(0)
            self._frame.delivered_by_sender[tx["src"]] = (
                self._frame.delivered_by_sender.get(tx["src"], 0) + 1
            )
            lat = t - self._pid_born[tx["pid"]]
            self._frame.delivered_latencies.append(lat)
            tr.delivered_pids.append(tx["pid"])

        # 6) timeout aging at end of slot (last transmissible slot = born+ttl-1)
        for s in self.senders:
            q = self.queues[s]
            if not q:
                continue
            kept: list[Packet] = []
            for pkt in q:
                if pkt.deadline <= t:
                    self._frame.timeout_loss_by_sender[s] = (
                        self._frame.timeout_loss_by_sender.get(s, 0) + 1
                    )
                    tr.drops.append({"pid": pkt.pid, "src": s, "dst": pkt.dst,
                                     "reason": DropReason.TIMEOUT.value})
                else:
                    kept.append(pkt)
            self.queues[s] = kept

        self.slot_traces.append(tr)

        # 7) close frame at last phase
        if k == FRAME_SLOTS - 1:
            self.frame_results.append(self._frame)
            self._frame = None
            self._trace = None

    # ------------------------------------------------------- window linking
    def _annotate_windows(self) -> None:
        trace_by_slot = {tr.slot: tr for tr in self.slot_traces}
        for rec in self.records:
            for w in rec.windows:
                realized: list[int] = []
                events_n = 0
                lost = 0
                for cs in w.conflict_slots:
                    tr = trace_by_slot.get(cs)
                    if tr is None:
                        continue
                    for ev in tr.collision_events:
                        if (set(w.receivers) & set(ev["receivers"])
                                and set(w.senders) & set(ev["senders"])):
                            realized.append(cs)
                            events_n += 1
                            lost += int(ev.get("packets_lost", 0))
                            break
                w.realized_slots = sorted(set(realized))
                w.realized_collision_events = events_n
                w.realized_packets_lost = lost

    # ------------------------------------------------------------- metrics
    def metrics(self) -> dict[str, Any]:
        horizon = self.horizon
        arrived = {s: 0 for s in self.senders}
        delivered = {s: 0 for s in self.senders}
        col = {s: 0 for s in self.senders}
        to = {s: 0 for s in self.senders}
        tx = {s: 0 for s in self.senders}
        idle = {s: 0 for s in self.senders}
        latencies: list[int] = []
        collision_slots: set[int] = set()
        for fr in self.frame_results:
            for s in self.senders:
                arrived[s] += fr.arrivals_by_sender.get(s, 0)
                delivered[s] += fr.delivered_by_sender.get(s, 0)
                col[s] += fr.collision_loss_by_sender.get(s, 0)
                to[s] += fr.timeout_loss_by_sender.get(s, 0)
                tx[s] += fr.transmitted_by_sender.get(s, 0)
                idle[s] += fr.idle_grants_by_sender.get(s, 0)
            latencies.extend(fr.delivered_latencies)
            collision_slots.update(fr.collision_slots)
        total_arr = sum(arrived.values())
        total_ok = sum(delivered.values())
        total_col = sum(col.values())
        total_to = sum(to.values())
        windows_total = sum(len(r.windows) for r in self.records)
        windows_realized = sum(1 for r in self.records for w in r.windows if w.realized_slots)
        realized_slot_hits = sum(len(w.realized_slots) for r in self.records for w in r.windows)
        return {
            "name": self.name,
            "mode": self.mode,
            "horizon_slots": horizon,
            "frames": horizon // FRAME_SLOTS,
            "senders": self.senders,
            "arrived": arrived,
            "delivered": delivered,
            "transmitted": tx,
            "collision_loss": col,
            "timeout_loss": to,
            "idle_grants": idle,
            "totals": {
                "arrived": total_arr,
                "delivered": total_ok,
                "collision_loss": total_col,
                "timeout_loss": total_to,
                "lost": total_col + total_to,
                "collision_slots": len(collision_slots),
                "collision_event_slots": sorted(collision_slots),
                "double_booking_violations": len(self.monitor.violations),
                "safety_ok": self.monitor.ok,
                "reconfig_records": len(self.records),
                "collision_windows": windows_total,
                "windows_with_realized_collisions": windows_realized,
                "realized_window_slot_hits": realized_slot_hits,
                "mean_latency_slots": round(sum(latencies) / len(latencies), 4) if latencies else None,
                "throughput_packets_per_slot": round(total_ok / horizon, 6) if horizon else 0.0,
                "throughput_packets_per_frame": round(total_ok / (horizon // FRAME_SLOTS), 6)
                if horizon else 0.0,
                "delivery_ratio": round(total_ok / total_arr, 6) if total_arr else 1.0,
                "loss_ratio": round((total_col + total_to) / total_arr, 6) if total_arr else 0.0,
                "collision_loss_ratio": round(total_col / total_arr, 6) if total_arr else 0.0,
                "timeout_loss_ratio": round(total_to / total_arr, 6) if total_arr else 0.0,
            },
        }
