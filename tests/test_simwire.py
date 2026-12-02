"""Tests for simwire.

Run with:  python3 run_tests.py   or   python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import random
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from simwire.core import FRAME_SLOTS, Arrangement, Grant, Topology  # noqa: E402
from simwire.engine import Engine, Event  # noqa: E402
from simwire.report import (  # noqa: E402
    accounting_identity,
    check_expectations,
    engine_report_dict,
    window_summary,
)
from simwire import scenarios  # noqa: E402
from simwire.schedule import (  # noqa: E402
    LinkDemand,
    SafetyMonitor,
    analyze_windows,
    transition_static_violations,
    union_grants_over_interval,
)

F = FRAME_SLOTS


class TestCanonicalVerifySuite(unittest.TestCase):
    """Every scripted verification act must match its hand-computed expectations."""

    def test_all_acts_pass_expectation_checks(self) -> None:
        for label, engine, expected in scenarios.verify_suite():
            with self.subTest(act=label):
                engine.run()
                failures = check_expectations(label, engine, expected)
                self.assertEqual(failures, [], msg="\n".join(failures))

    def test_v1_per_frame_rows(self) -> None:
        eng = scenarios.hidden_fixed_happy().run()
        self.assertEqual(len(eng.frame_results), 8)
        for fr in eng.frame_results:
            self.assertEqual(fr.arrivals_by_sender, {"A": 1, "B": 1})
            self.assertEqual(fr.delivered_by_sender, {"A": 1, "B": 1})
            self.assertEqual(fr.collision_loss_by_sender, {})
            self.assertEqual(fr.timeout_loss_by_sender, {})
        m = eng.metrics()["totals"]
        self.assertEqual((m["arrived"], m["delivered"], m["collision_loss"],
                          m["timeout_loss"], m["double_booking_violations"]),
                         (16, 16, 0, 0, 0))
        # Fixed plan must keep A and B on disjoint phases at R.
        g0 = eng.arrangements["G1"]
        phases: dict[str, dict[str, set[int]]] = {}
        for g in g0.grants:
            phases.setdefault(g.receiver, {}).setdefault(g.sender, set()).add(g.phase)
        self.assertEqual(phases["R"]["A"], {0, 2})
        self.assertEqual(phases["R"]["B"], {1, 3})
        self.assertTrue(phases["R"]["A"].isdisjoint(phases["R"]["B"]))

    def test_v2_overload_timeout_pattern(self) -> None:
        eng = scenarios.hidden_overload_timeouts().run()
        # Each frame: 2 arrivals per sender, 1 delivered, 1 timeout at frame end.
        for f, fr in enumerate(eng.frame_results):
            self.assertEqual(fr.arrivals_by_sender, {"A": 2, "B": 2}, msg=f"frame {f}")
            self.assertEqual(fr.delivered_by_sender, {"A": 1, "B": 1}, msg=f"frame {f}")
            self.assertEqual(fr.timeout_loss_by_sender, {"A": 1, "B": 1}, msg=f"frame {f}")
            self.assertEqual(fr.collision_loss_by_sender, {})
        m = eng.metrics()["totals"]
        self.assertEqual((m["arrived"], m["delivered"], m["timeout_loss"]), (16, 8, 8))
        acc = accounting_identity(eng)
        self.assertEqual(acc["arrived"], acc["sum_outcomes"])
        self.assertEqual(acc["transmitted"], acc["delivered_plus_collision"])
        # Timeouts land at slots 7,15,23,31 for the second packet of each batch.
        timeout_slots = sorted(tr.slot for tr in eng.slot_traces
                               for d in tr.drops if d["reason"] == "timeout")
        self.assertEqual(timeout_slots, [7, 7, 15, 15, 23, 23, 31, 31])

    def test_v3_greedy_hidden_terminal_collisions(self) -> None:
        eng = scenarios.hidden_greedy_collision().run()
        m = eng.metrics()["totals"]
        self.assertEqual((m["arrived"], m["delivered"], m["collision_loss"]), (8, 0, 8))
        self.assertEqual(m["double_booking_violations"], 4)
        self.assertEqual(m["collision_event_slots"], [0, 8, 16, 24])
        # Monitor violations carry the shared receiver and both senders.
        for v in eng.monitor.violations:
            self.assertEqual(v.receiver, "R")
            self.assertEqual(v.senders, ["A", "B"])
        ws = window_summary(eng)
        self.assertEqual(len(ws), 1)
        self.assertEqual(ws[0]["kind"], "same_receiver_double_booking")
        self.assertEqual(ws[0]["conflict_slots"], [0, 8, 16, 24])
        self.assertEqual(ws[0]["realized_slots"], [0, 8, 16, 24])
        self.assertEqual(ws[0]["realized_packets_lost"], 8)
        acc = accounting_identity(eng)
        self.assertEqual(acc["arrived"], acc["sum_outcomes"])

    def test_r1_reuse_flip_frame_by_frame(self) -> None:
        eng = scenarios.reuse_flip("negotiate").run()
        rows = eng.frame_results
        self.assertEqual(len(rows), 6)
        # Frames 0-1: safe spatial reuse of phase 0 across R1/R2.
        for f in (0, 1):
            self.assertEqual(rows[f].delivered_by_sender, {"A": 1, "B": 1}, msg=f"f{f}")
            self.assertEqual(rows[f].collision_loss_by_sender, {}, msg=f"f{f}")
        # Frames 2-3: new cross-interference topology, stale reuse plan.
        self.assertEqual(rows[2].collision_slots, [16])
        self.assertEqual(rows[2].collision_loss_by_sender, {"A": 1, "B": 1})
        self.assertEqual(rows[3].collision_slots, [24])
        self.assertEqual(rows[3].collision_loss_by_sender, {"A": 1, "B": 1})
        self.assertEqual(rows[2].delivered_by_sender, {})
        # Frames 4-5: replanned disjoint phases.
        for f in (4, 5):
            self.assertEqual(rows[f].delivered_by_sender, {"A": 1, "B": 1}, msg=f"f{f}")
        m = eng.metrics()["totals"]
        self.assertEqual((m["arrived"], m["delivered"], m["collision_loss"],
                          m["timeout_loss"], m["double_booking_violations"]),
                         (12, 8, 4, 0, 0))
        rec2 = eng.records[1]
        self.assertEqual(rec2.trigger, "topology_change")
        self.assertEqual(rec2.topo_before, scenarios.REUSE_T0_EDGES)
        self.assertEqual(rec2.topo_after, scenarios.REUSE_T2_EDGES)
        kinds = [w.kind for w in rec2.windows]
        self.assertIn("topology_interference_reuse", kinds)
        w = next(w for w in rec2.windows if w.kind == "topology_interference_reuse")
        self.assertEqual(w.conflict_slots, [16, 24])
        self.assertEqual(w.realized_slots, [16, 24])
        self.assertEqual(w.realized_packets_lost, 4)
        # Negotiation actually ran rounds and withdrew the reused phase.
        nt = rec2.negotiation_transcript
        self.assertIsNotNone(nt)
        self.assertTrue(nt["rounds"])
        committed = {(g["sender"], g["phase"]) for g in nt["committed"]}
        self.assertEqual(committed, {("A", 0), ("B", 1)})

    def test_m1_mode_switch_records_and_clean_run(self) -> None:
        eng = scenarios.mode_switch_narrative().run()
        m = eng.metrics()["totals"]
        self.assertEqual((m["arrived"], m["delivered"], m["lost"],
                          m["double_booking_violations"], m["reconfig_records"]),
                         (24, 24, 0, 0, 3))
        self.assertEqual([r.trigger for r in eng.records],
                         ["initial", "topology_change", "mode_switch"])
        self.assertEqual([r.mode_after for r in eng.records],
                         ["fixed", "fixed", "negotiate"])
        # The topology change adding A-B is reflected in the live topology.
        self.assertIn("A-B", eng.topo.edge_strings())
        # The negotiation record carries a transcript.
        self.assertIsNotNone(eng.records[2].negotiation_transcript)

    def test_o1_overlap_compatible_is_safe_under_staggered_adoption(self) -> None:
        eng = scenarios.overlap_safe().run()
        m = eng.metrics()["totals"]
        self.assertEqual((m["arrived"], m["delivered"], m["collision_loss"],
                          m["timeout_loss"], m["double_booking_violations"]),
                         (12, 12, 0, 0, 0))
        rec = eng.records[1]
        self.assertEqual(rec.handover, "overlap_compatible")
        self.assertEqual(rec.overlap, (16, 32))
        self.assertEqual(rec.static_violations, [])
        # B's delayed adoption is visible in the slot trace at t=20.
        adopt_notes = [a for tr in eng.slot_traces for a in tr.adoptions]
        self.assertTrue(any("B->G2@20" in a for a in adopt_notes), adopt_notes)

    def test_o2_overlap_unsafe_is_caught(self) -> None:
        eng = scenarios.overlap_unsafe().run()
        m = eng.metrics()["totals"]
        self.assertEqual((m["arrived"], m["delivered"], m["collision_loss"],
                          m["double_booking_violations"]),
                         (8, 6, 2, 1))
        v = eng.monitor.violations[0]
        self.assertEqual((v.slot, v.receiver, v.senders), (16, "R", ["A", "B"]))
        rec = eng.records[1]
        self.assertEqual(len(rec.static_violations), 2)
        self.assertEqual({v.phase for v in rec.static_violations}, {0, 2})
        self.assertTrue(all(v.context == "transition_static" for v in rec.static_violations))
        phase0_window = next(w for w in rec.windows
                             if w.kind == "same_receiver_double_booking" and w.phases == [0])
        self.assertEqual(phase0_window.conflict_slots, [16, 24])  # full union overlap exposure
        self.assertEqual(phase0_window.realized_slots, [16])      # mixed adoption only until t=20
        self.assertEqual(phase0_window.realized_packets_lost, 2)
        phase2_window = next(w for w in rec.windows
                             if w.kind == "same_receiver_double_booking" and w.phases == [2])
        self.assertEqual(phase2_window.conflict_slots, [18, 26])
        # At t=18 A is still on G0 (which owns phase 0, not 2); at t=26 both
        # have adopted G1 where phase 2 is owned solely by A -> no collision.
        self.assertEqual(phase2_window.realized_slots, [])


class TestCollisionAnalysisUnits(unittest.TestCase):
    def test_reuse_safe_without_cross_edges(self) -> None:
        topo = Topology.from_pairs(scenarios.REUSE_T0_EDGES)
        grants = [Grant(0, "R1", "A"), Grant(0, "R2", "B")]
        by_slot = [grants] * F
        windows = analyze_windows("U1", 0, F, by_slot, topo,
                                  "topology_interference_reuse", "unit")
        self.assertEqual(windows, [])

    def test_reuse_conflicts_after_topology_flip(self) -> None:
        topo = Topology.from_pairs(scenarios.REUSE_T2_EDGES)
        grants = [Grant(0, "R1", "A"), Grant(0, "R2", "B")]
        by_slot = [grants] * F
        windows = analyze_windows("U2", 0, F, by_slot, topo,
                                  "topology_interference_reuse", "unit")
        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0].conflict_slots, [0])
        self.assertEqual(windows[0].senders, ["A", "B"])

    def test_same_receiver_always_conflicts(self) -> None:
        topo = Topology.from_pairs(["A-R", "B-R"])  # no A-B edge
        grants = [Grant(0, "R", "A"), Grant(0, "R", "B")]
        windows = analyze_windows("U3", 0, F, [grants] * F, topo,
                                  "whatever", "unit")
        self.assertEqual(len(windows), 1)
        self.assertEqual(windows[0].kind, "same_receiver_double_booking")

    def test_transition_static_check(self) -> None:
        old = Arrangement("G0", 1, "fixed", 0, 0, 32,
                          [Grant(0, "R", "A"), Grant(2, "R", "B")])
        compatible = Arrangement("G1", 2, "fixed", 16, 16, 48,
                                 [Grant(0, "R", "A"), Grant(1, "R", "A"),
                                  Grant(2, "R", "B"), Grant(3, "R", "B")])
        self.assertEqual(transition_static_violations(old, compatible, 16, 32), [])
        incompatible = Arrangement("G2", 3, "fixed", 16, 16, 48,
                                  [Grant(0, "R", "B"), Grant(2, "R", "A")])
        vs = transition_static_violations(old, incompatible, 16, 32)
        self.assertEqual({(v.phase, v.receiver, tuple(v.senders)) for v in vs},
                         {(0, "R", ("A", "B")), (2, "R", ("A", "B"))})

    def test_monitor_direct(self) -> None:
        mon = SafetyMonitor()
        g0 = Arrangement("G0", 1, "fixed", 0, 0, 32, [Grant(0, "R", "A")])
        g1 = Arrangement("G1", 2, "fixed", 0, 0, 32, [Grant(0, "R", "B")])
        found = mon.check_adopted(0, {"A": g0, "B": g1})
        self.assertEqual(len(found), 1)
        self.assertFalse(mon.ok)
        mon2 = SafetyMonitor()
        g2 = Arrangement("G2", 3, "fixed", 0, 0, 32, [Grant(0, "R", "A"),
                                                       Grant(1, "R", "B")])
        self.assertEqual(mon2.check_adopted(0, {"A": g2, "B": g2}), [])
        self.assertTrue(mon2.ok)


class TestRandomizedInvariantProperty(unittest.TestCase):
    """Randomized scripts: safe modes/barrier handovers must NEVER double-book;
    greedy/unsafe scripts must ALWAYS be caught."""

    SAFE_TOPO_SETS = [
        ["A-R", "B-R"],
        ["A-R", "B-R", "A-B"],
        ["A-R", "B-R", "A-B", "A-C"],
    ]

    def _random_safe_engine(self, seed: int) -> Engine:
        rnd = random.Random(seed)
        horizon = 8 * rnd.choice([8, 10, 12])
        topo_edges = rnd.choice(self.SAFE_TOPO_SETS)
        arrivals = scenarios.frame_boundary_arrivals(
            [("A", "R"), ("B", "R")], rnd.choice([0, 1, 1, 2]),
            horizon // F, ttl=rnd.choice([8, 12, 16, 24]))
        events = [Event(at=0, kind="reconfig", trigger="initial",
                        mode=rnd.choice(["fixed", "negotiate"]),
                        handover="barrier", expires_at=horizon)]
        t = rnd.randrange(1, horizon // F) * F
        for i in range(rnd.randint(1, 3)):
            t = min(horizon - F, t + rnd.randint(1, 3) * F)
            mode = rnd.choice(["fixed", "negotiate"])
            edges = rnd.choice(self.SAFE_TOPO_SETS) if rnd.random() < 0.5 else None
            events.append(Event(at=t, kind="reconfig",
                                trigger=rnd.choice(["topology_change", "mode_switch", "refresh"]),
                                mode=mode, handover="barrier", edges=edges,
                                expires_at=horizon,
                                note=f"random reconfig {i}"))
        demands = [LinkDemand("A", "R", rnd.choice([1, 2])),
                   LinkDemand("B", "R", rnd.choice([1, 2]))]
        return Engine(name=f"random-safe-{seed}", topo=Topology.from_pairs(topo_edges),
                      arrivals=arrivals, events=events, demands=demands,
                      horizon=horizon, mode="fixed", seed=seed)

    def test_safe_scripts_never_violate(self) -> None:
        for seed in range(40):
            eng = self._random_safe_engine(seed).run()
            self.assertTrue(eng.monitor.ok,
                            msg=f"seed {seed} produced violations: "
                                f"{[v.to_dict() for v in eng.monitor.violations]}")
            acc = accounting_identity(eng)
            self.assertEqual(acc["arrived"], acc["sum_outcomes"], msg=f"seed {seed}")
            self.assertEqual(acc["transmitted"], acc["delivered_plus_collision"],
                             msg=f"seed {seed} tx accounting")
            # Every record has a windows list (possibly empty) and serializes.
            for rec in eng.records:
                payload = rec.to_dict()
                json.dumps(payload, ensure_ascii=False)

    def test_greedy_scripts_are_caught(self) -> None:
        for seed in range(10):
            rnd = random.Random(1000 + seed)
            horizon = 4 * F
            arrivals = scenarios.frame_boundary_arrivals([("A", "R"), ("B", "R")], 1, 4, ttl=16)
            events = [Event(at=0, kind="reconfig", trigger="initial", mode="greedy",
                            handover="barrier", expires_at=horizon)]
            eng = Engine(name=f"random-greedy-{seed}",
                         topo=Topology.from_pairs(["A-R", "B-R"]),
                         arrivals=arrivals, events=events,
                         demands=[LinkDemand("A", "R", 1), LinkDemand("B", "R", 1)],
                         horizon=horizon, mode="greedy", greedy_phase=rnd.choice([0, 1, 2]))
            eng.run()
            self.assertFalse(eng.monitor.ok, msg=f"greedy seed {seed} not caught")
            self.assertGreater(eng.metrics()["totals"]["collision_loss"], 0)


class TestArtifactsAndCLI(unittest.TestCase):
    def test_report_json_roundtrip(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            eng = scenarios.reuse_flip().run()
            payload = engine_report_dict(eng, label="roundtrip")
            path = Path(td) / "report.json"
            path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            loaded = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(loaded["metrics"]["totals"]["delivered"], 8)
            self.assertEqual(len(loaded["records"]), 2)
            self.assertEqual(len(loaded["frames"]), 6)
            self.assertEqual(len(loaded["slot_trace"]), 48)

    def test_cli_verify_passes(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            proc = subprocess.run(
                [sys.executable, str(ROOT / "run_sim.py"), "verify", "--outdir", td],
                capture_output=True, text=True, timeout=180,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            self.assertIn("ALL CHECKS PASSED", proc.stdout)
            self.assertTrue((Path(td) / "verify_report.json").exists())
            self.assertTrue((Path(td) / "verify_output.txt").exists())
            self.assertTrue((Path(td) / "csv" / "verify_R1-reuse-flip_frames.csv").exists())

    def test_cli_demo_writes_all_acts(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            proc = subprocess.run(
                [sys.executable, str(ROOT / "run_sim.py"), "demo", "--outdir", td],
                capture_output=True, text=True, timeout=240,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            data = json.loads((Path(td) / "demo_report.json").read_text(encoding="utf-8"))
            self.assertEqual(len(data["acts"]), 7)
            # Exactly the two negative-control acts carry runtime violations.
            bad = [a["label"] for a in data["acts"]
                   if a["metrics"]["totals"]["double_booking_violations"] > 0]
            self.assertEqual(set(bad), {"act6", "act7"})  # O2 unsafe, V3 greedy


if __name__ == "__main__":
    unittest.main(verbosity=2)
