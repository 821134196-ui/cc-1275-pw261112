#!/usr/bin/env python3
"""Command line entry point for the local wireless timeslot simulator.

Examples
--------
    python3 run_sim.py verify              # run hand-checked small-topology suite
    python3 run_sim.py demo                # full narrative + write artifacts/
    python3 run_sim.py run --scenario R1   # run one scenario
    python3 -m unittest discover -s tests  # run the unittest suite
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from simwire.report import (  # noqa: E402
    check_expectations,
    engine_report_dict,
    render_act_report,
    write_frame_csv,
    write_json,
    write_slot_csv,
)
from simwire import scenarios  # noqa: E402

SCENARIO_REGISTRY = {
    "V1": scenarios.hidden_fixed_happy,
    "V2": scenarios.hidden_overload_timeouts,
    "V3": scenarios.hidden_greedy_collision,
    "R1": scenarios.reuse_flip,
    "M1": scenarios.mode_switch_narrative,
    "O1": scenarios.overlap_safe,
    "O2": scenarios.overlap_unsafe,
}


def cmd_verify(args: argparse.Namespace) -> int:
    outdir = Path(args.outdir)
    reports = []
    all_failures: list[str] = []
    text_blocks: list[str] = []
    for label, engine, expected in scenarios.verify_suite():
        engine.run()
        failures = check_expectations(label, engine, expected)
        all_failures.extend(failures)
        block = render_act_report(engine, expected)
        text_blocks.append(block)
        reports.append(engine_report_dict(engine, label=label))
        write_frame_csv(outdir / "csv" / f"verify_{label}_frames.csv", engine)
        write_slot_csv(outdir / "csv" / f"verify_{label}_slots.csv", engine)
    header = [
        "SIMWIRE VERIFY — per-frame cross-check of the small hidden-terminal topology",
        "Two senders A,B cannot hear each other and share receiver R; frame=8 slots.",
        f"Suite acts: {len(reports)}; failures: {len(all_failures)}",
        "",
    ]
    output = "\n".join(header) + "\n" + "\n".join(text_blocks)
    print(output)
    write_json(outdir / "verify_report.json", {"acts": reports, "failures": all_failures})
    (outdir / "verify_output.txt").write_text(output, encoding="utf-8")
    print(f"\nArtifacts written under {outdir}/ (verify_report.json, csv/).")
    if all_failures:
        print("VERIFY RESULT: FAIL")
        return 1
    print("VERIFY RESULT: ALL CHECKS PASSED")
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    outdir = Path(args.outdir)
    acts = scenarios.demo_acts()
    payload = []
    blocks = []
    unsafe_seen = 0
    for i, engine in enumerate(acts, 1):
        engine.run()
        payload.append(engine_report_dict(engine, label=f"act{i}"))
        blocks.append(render_act_report(engine))
        write_frame_csv(outdir / "csv" / f"demo_act{i}_{engine.name.split('/')[0].strip()}_frames.csv",
                        engine)
        write_slot_csv(outdir / "csv" / f"demo_act{i}_slots.csv", engine)
        if not engine.monitor.ok:
            unsafe_seen += 1
    output = "\n".join([
        "SIMWIRE DEMO — local wireless TDMA reconfiguration narrative",
        "Acts: mode switch fixed<->negotiate, topology reuse flip, exact load cases,",
        "lease-overlap safe/unsafe handover, greedy hidden-terminal control.",
        "",
        *blocks,
        "=" * 78,
        f"Demo complete: {len(acts)} acts; acts with detected double-booking "
        f"(expected only for the O2/V3 negative controls): {unsafe_seen}",
        f"Artifacts: {outdir / 'demo_report.json'} and {outdir / 'csv'}/",
    ])
    print(output)
    write_json(outdir / "demo_report.json", {"acts": payload})
    (outdir / "demo_output.txt").write_text(output, encoding="utf-8")
    return 0


def cmd_run(args: argparse.Namespace) -> int:
    key = args.scenario.upper()
    if key not in SCENARIO_REGISTRY:
        print(f"unknown scenario {args.scenario!r}; choose from {sorted(SCENARIO_REGISTRY)}")
        return 2
    engine = SCENARIO_REGISTRY[key]()
    if args.mode is not None and key in ("R1",):
        # reuse_flip accepts a mode at construction; rebuild via helper.
        engine = scenarios.reuse_flip(mode=args.mode)
    engine.run()
    outdir = Path(args.outdir)
    print(render_act_report(engine))
    write_json(outdir / f"run_{key.lower()}_report.json", engine_report_dict(engine, label=key))
    write_frame_csv(outdir / "csv" / f"run_{key.lower()}_frames.csv", engine)
    write_slot_csv(outdir / "csv" / f"run_{key.lower()}_slots.csv", engine)
    print(f"\nArtifacts under {outdir}/run_{key.lower()}_report.json and {outdir}/csv/.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local wireless timeslot simulator")
    parser.add_argument("--outdir", default=str(ROOT / "results"),
                        help="directory for JSON/CSV/txt artifacts (default: ./results next to script)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add_outdir(p: argparse.ArgumentParser) -> None:
        p.add_argument("--outdir", default=str(ROOT / "results"),
                       help="directory for artifacts (default: <script>/results)")

    p_verify = sub.add_parser("verify", help="run deterministic per-frame verification suite")
    add_outdir(p_verify)
    p_demo = sub.add_parser("demo", help="run the full narrative demo and write artifacts")
    add_outdir(p_demo)
    p_run = sub.add_parser("run", help="run one named scenario")
    add_outdir(p_run)
    p_run.add_argument("--scenario", required=True, choices=sorted(SCENARIO_REGISTRY.keys()))
    p_run.add_argument("--mode", choices=["fixed", "negotiate", "greedy"], default=None)
    args = parser.parse_args(argv)
    if args.cmd == "verify":
        return cmd_verify(args)
    if args.cmd == "demo":
        return cmd_demo(args)
    if args.cmd == "run":
        return cmd_run(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
