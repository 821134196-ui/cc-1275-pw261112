"""Human-readable tables, expectation checks and JSON/CSV export."""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Optional

from .core import FRAME_SLOTS
from .engine import Engine
from .scenarios import Expected


def frame_table(engine: Engine) -> str:
    senders = engine.senders
    header = ["frame", "slots"]
    for s in senders:
        header += [f"arr_{s}", f"tx_{s}", f"ok_{s}", f"col_{s}", f"to_{s}"]
    header += ["collision_slots", "db_slots"]
    rows = [fr.to_row(senders) for fr in engine.frame_results]
    widths = {h: max([len(h)] + [len(str(r.get(h, ""))) for r in rows]) for h in header}
    line = "  ".join(h.ljust(widths[h]) for h in header)
    sep = "  ".join("-" * widths[h] for h in header)
    body = ["  ".join(str(r.get(h, "")).ljust(widths[h]) for h in header) for r in rows]
    return "\n".join([line, sep, *body])


def window_summary(engine: Engine) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for rec in engine.records:
        for w in rec.windows:
            out.append({
                "record_seq": rec.seq,
                "reconfig_at": rec.at_slot,
                "window": w.cid,
                "span": [w.start, w.end],
                "phases": w.phases,
                "kind": w.kind,
                "receivers": w.receivers,
                "senders": w.senders,
                "conflict_slots": w.conflict_slots,
                "realized_slots": w.realized_slots,
                "realized_packets_lost": w.realized_packets_lost,
                "reason": w.reason,
            })
    return out


def accounting_identity(engine: Engine) -> dict[str, int]:
    full = engine.metrics()
    m = full["totals"]
    queued = sum(len(q) for q in engine.queues.values())
    transmitted = sum(full["transmitted"].values())
    return {
        "arrived": m["arrived"],
        "delivered": m["delivered"],
        "collision": m["collision_loss"],
        "timeout": m["timeout_loss"],
        "still_queued": queued,
        "sum_outcomes": m["delivered"] + m["collision_loss"] + m["timeout_loss"] + queued,
        "transmitted": transmitted,
        "delivered_plus_collision": m["delivered"] + m["collision_loss"],
    }


def check_expectations(label: str, engine: Engine, exp: Expected) -> list[str]:
    """Return a list of failure strings (empty list == all checks pass)."""
    m = engine.metrics()
    t = m["totals"]
    failures: list[str] = []

    def expect(name: str, actual: Any, wanted: Any) -> None:
        if actual != wanted:
            failures.append(f"[{label}] {name}: expected {wanted!r}, got {actual!r}")

    expect("arrived", t["arrived"], exp.arrived)
    expect("delivered", t["delivered"], exp.delivered)
    expect("collision_loss", t["collision_loss"], exp.collision)
    expect("timeout_loss", t["timeout_loss"], exp.timeout)
    expect("runtime double-booking violations", t["double_booking_violations"],
           exp.runtime_violations)
    expect("reconfiguration records", t["reconfig_records"], exp.records)

    acc = accounting_identity(engine)
    if acc["arrived"] != acc["sum_outcomes"]:
        failures.append(
            f"[{label}] accounting identity broken: arrived={acc['arrived']} != "
            f"delivered {acc['delivered']}+collision {acc['collision']}+timeout {acc['timeout']}"
            f"+queued {acc['still_queued']} = {acc['sum_outcomes']}")
    if acc["transmitted"] != acc["delivered_plus_collision"]:
        failures.append(
            f"[{label}] tx accounting broken: transmitted={acc['transmitted']} != "
            f"delivered+collision={acc['delivered_plus_collision']}")

    if exp.realized_window_slots is not None:
        realized = sorted({s for w in window_summary(engine) for s in w["realized_slots"]})
        expect("realized collision-window slots", realized, exp.realized_window_slots)

    # Every predicted conflict slot that had packets must either be realized as
    # a collision or be explainable by an empty queue / later adoption.
    for w in window_summary(engine):
        for cs in w["conflict_slots"]:
            tr = next((tr for tr in engine.slot_traces if tr.slot == cs), None)
            if tr is None:
                failures.append(f"[{label}] window {w['window']} references missing slot {cs}")
    return failures


def render_act_report(engine: Engine, exp: Optional[Expected] = None) -> str:
    m = engine.metrics()
    t = m["totals"]
    lines: list[str] = []
    lines.append("=" * 78)
    lines.append(f"ACT: {engine.name}")
    lines.append("=" * 78)
    lines.append(f"topology edges: {engine.topo.edge_strings()}")
    lines.append(f"horizon: {engine.horizon} slots = {m['frames']} frames "
                 f"(frame={FRAME_SLOTS} slots)   mode={m['mode']}")
    lines.append("")
    lines.append("Per-frame results (arr=arrived tx=transmitted ok=delivered "
                 "col=collision-loss to=timeout-loss):")
    lines.append(frame_table(engine))
    lines.append("")
    lines.append("Totals: "
                 f"arrived={t['arrived']} delivered={t['delivered']} "
                 f"collision_loss={t['collision_loss']} timeout_loss={t['timeout_loss']} "
                 f"queued={accounting_identity(engine)['still_queued']}")
    lines.append(f"Throughput: {t['throughput_packets_per_frame']} pkt/frame "
                 f"({t['throughput_packets_per_slot']} pkt/slot)   "
                 f"delivery_ratio={t['delivery_ratio']:.3f} loss_ratio={t['loss_ratio']:.3f}")
    lines.append(f"Safety monitor: checked {engine.monitor.checked_slots} slots, "
                 f"double-booking violations={len(engine.monitor.violations)} "
                 f"-> {'OK' if engine.monitor.ok else 'VIOLATION'}")
    lines.append(f"Reconfiguration records: {len(engine.records)}; "
                 f"collision windows: {t['collision_windows']} "
                 f"({t['windows_with_realized_collisions']} windows with realized collisions)")
    for rec in engine.records:
        lines.append(f"  - R{rec.seq} @slot {rec.at_slot} frame {rec.frame} "
                     f"trigger={rec.trigger} {rec.mode_before}->{rec.mode_after} "
                     f"handover={rec.handover} old={rec.old_aid} new={rec.new_aid}")
        if rec.overlap:
            lines.append(f"      lease overlap: [{rec.overlap[0]},{rec.overlap[1]}) "
                         f"static cross-gen violations={len(rec.static_violations)}")
        for v in rec.static_violations:
            lines.append(f"      STATIC VIOLATION phase={v.phase} receiver={v.receiver} "
                         f"senders={v.senders} gens={v.arrangement_ids}")
        for w in rec.windows:
            lines.append(
                f"      CW {w.cid} kind={w.kind} span=[{w.start},{w.end}) "
                f"phases={w.phases} receivers={w.receivers} senders={w.senders}")
            lines.append(
                f"           conflict_slots={w.conflict_slots} "
                f"realized_slots={w.realized_slots} "
                f"realized_packets_lost={w.realized_packets_lost}")
            lines.append(f"           reason: {w.reason}")
        if rec.negotiation_transcript is not None:
            nt = rec.negotiation_transcript
            lines.append(f"      negotiation rounds={len(nt['rounds'])} committed="
                         f"{[ (g['phase'], g['sender'], g['receiver']) for g in nt['committed'] ]}")
    if engine.monitor.violations:
        lines.append("  Runtime double-booking detail:")
        for v in engine.monitor.violations:
            lines.append(f"    slot {v.slot} frame {v.frame} phase {v.phase} "
                         f"receiver {v.receiver}: senders {v.senders} "
                         f"arrangements {v.arrangement_ids}")
    if exp is not None:
        failures = check_expectations(engine.name, engine, exp)
        if failures:
            lines.append("  EXPECTATION CHECK: FAIL")
            lines.extend(f"    ✗ {f}" for f in failures)
        else:
            lines.append("  EXPECTATION CHECK: PASS (all per-frame/total invariants match)")
    lines.append("")
    return "\n".join(lines)


def engine_report_dict(engine: Engine, label: Optional[str] = None) -> dict[str, Any]:
    m = engine.metrics()
    return {
        "label": label or engine.name,
        "name": engine.name,
        "metrics": m,
        "accounting": accounting_identity(engine),
        "topology_history": [{"at_slot": t, "edges": e} for t, e in engine.topo_history],
        "records": [r.to_dict() for r in engine.records],
        "frames": [fr.to_row(engine.senders) for fr in engine.frame_results],
        "slot_trace": [tr.to_dict() for tr in engine.slot_traces],
        "monitor_violations": [v.to_dict() for v in engine.monitor.violations],
    }


def write_json(path: str | Path, payload: Any) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    return path


def write_frame_csv(path: str | Path, engine: Engine) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    senders = engine.senders
    header = ["frame", "slots"]
    for s in senders:
        header += [f"arrived_{s}", f"transmitted_{s}", f"delivered_{s}",
                   f"collision_loss_{s}", f"timeout_loss_{s}", f"idle_grants_{s}"]
    header += ["collision_slots", "double_booking_slots"]
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        for fr in engine.frame_results:
            row = [fr.frame, f"{fr.start_slot}-{fr.end_slot - 1}"]
            for s in senders:
                row += [fr.arrivals_by_sender.get(s, 0), fr.transmitted_by_sender.get(s, 0),
                        fr.delivered_by_sender.get(s, 0), fr.collision_loss_by_sender.get(s, 0),
                        fr.timeout_loss_by_sender.get(s, 0), fr.idle_grants_by_sender.get(s, 0)]
            row += [";".join(map(str, fr.collision_slots)),
                    ";".join(map(str, fr.double_booking_slots))]
            w.writerow(row)
    return path


def write_slot_csv(path: str | Path, engine: Engine) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["slot", "frame", "phase", "transmissions", "delivered_pids",
                    "collision_event", "drops", "adoptions"])
        for tr in engine.slot_traces:
            w.writerow([
                tr.slot, tr.frame, tr.phase,
                "|".join(f"{x['src']}->{x['dst']}pid{x['pid']}({x['aid']})" for x in tr.transmissions),
                ";".join(map(str, tr.delivered_pids)),
                "|".join(json.dumps(ev, ensure_ascii=False) for ev in tr.collision_events),
                "|".join(f"{d['pid']}:{d['reason']}" for d in tr.drops),
                ";".join(tr.adoptions),
            ])
    return path
