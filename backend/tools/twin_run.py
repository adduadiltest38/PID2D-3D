"""Runs the digital twin of a laid-out job from the command line (no server, no LLM, no DB writes).

Run from backend/ (reads DATA_DIR from backend/.env; safe while the server runs):
  .venv/Scripts/python.exe -m tools.twin_run --job <job id>                          # steady run
  .venv/Scripts/python.exe -m tools.twin_run --job <job id> --scenario pump_trip --minutes 10
  .venv/Scripts/python.exe -m tools.twin_run --job <job id> --scenario sensor_drift --target LT-201

Reads the job's scene.json and its latest graph (reviewed > validated > raw), builds the twin model,
prints the bindings summary (bound / unbound with reasons, loops, trips) and the scenarios that
apply, then simulates: steady until --at seconds, the scenario from then on, and prints the alarm
timeline. Simulated data (physics-lite demo), not plant measurements.
"""
import argparse
import sys
import time
import uuid

from app.core.config import get_settings
from app.pipeline.scene_builder import SCENE_FILE
from app.schemas.graph import PIDGraph
from app.schemas.scene import SceneSpec
from app.services import storage
from app.twin import scenarios
from app.twin.engine import TwinEngine
from app.twin.model import build_model
from tools.render_hero import latest_graph


def summary(model) -> list[str]:
    lines = [f"sheet: {model.meta.sheet_title or '-'} ({model.meta.source or '-'})"]
    lines += [f"  note: {n}" for n in model.meta.notes]
    for v in model.vessels:
        lines.append(f"  vessel {v.tag or v.id}: {v.shape} {v.volume_m3:.1f} m3, {v.pressure_barg} barg, "
                     f"{v.temp_c} degC" + "".join(f"; {n}" for n in v.notes))
    kinds = {k: sum(b.kind == k for b in model.bindings) for k in ("measure", "controller", "switch")}
    lines.append(f"bindings: {len(model.bindings)} bound ({', '.join(f'{n} {k}' for k, n in kinds.items())}), "
                 f"{len(model.unbound)} unbound")
    for b in model.bindings:
        lim = f" {b.limit}" if b.limit else ""
        lines.append(f"  {b.key:<16} {b.kind:<10} {b.variable}{lim:<3} -> {b.target_kind} {b.target_id:<6} "
                     f"{b.lo:g}..{b.hi:g} {b.unit}" + (f"  ({b.note})" if b.note else ""))
    for u in model.unbound:
        lines.append(f"  unbound {u.tag or u.id}: {u.reason}")
    for c in model.controllers:
        lines.append(f"  loop {c.binding_key} -> valve {c.valve_id} action {c.action:+d} kc {c.kc} ti {c.ti_s:g} s")
    for t in model.trips:
        lines.append(f"  trip {t.binding_key}: close {t.close_valves or '-'} stop {t.stop_pumps or '-'}")
    avail = scenarios.available(model)
    lines.append(f"scenarios: {len(avail)} of {len(scenarios.CATALOGUE)} apply")
    for s in avail:
        names = ", ".join(t.label for t in s.targets[:4]) + (" ..." if len(s.targets) > 4 else "")
        lines.append(f"  {s.id:<24} {len(s.targets):>3} target(s): {names}")
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--job", type=uuid.UUID, required=True, help="id of a laid-out (or built) job")
    ap.add_argument("--scenario", choices=sorted(scenarios.BY_ID), help="scenario to inject (default: none)")
    ap.add_argument("--target", help="scenario target id (default: its first target)")
    ap.add_argument("--minutes", type=float, default=10.0, help="sim minutes (default 10)")
    ap.add_argument("--at", type=float, default=60.0, help="sim seconds of steady run before the scenario (default 60)")
    ap.add_argument("--seed", type=int, default=0, help="noise seed (default 0)")
    args = ap.parse_args(argv)

    work = storage.job_work_dir(get_settings().data_dir, args.job)
    if not (work / SCENE_FILE).is_file():
        print(f"no {SCENE_FILE} for job {args.job} (run layout first)", file=sys.stderr)
        return 1
    scene = SceneSpec.model_validate_json((work / SCENE_FILE).read_text(encoding="utf-8"))
    graph = PIDGraph.model_validate_json(latest_graph(work).read_text(encoding="utf-8"))
    model = build_model(scene, graph)
    print("\n".join(summary(model)))

    engine = TwinEngine(model, seed=args.seed)
    total = args.minutes * 60
    started = time.perf_counter()
    if args.scenario:
        engine.run(min(args.at, total))
        try:
            target = scenarios.apply(engine, args.scenario, args.target)
        except scenarios.ScenarioError as exc:
            print(f"scenario: {exc}", file=sys.stderr)
            return 2
        print(f"\n[{engine.t:7.1f} s] scenario {args.scenario} on {target}")
    engine.run(total - engine.t)
    wall = time.perf_counter() - started

    print("alarm timeline:" if engine.alarms.timeline else "alarm timeline: (no alarms)")
    for t, aid, status, msg in engine.alarms.timeline:
        print(f"  [{t:7.1f} s] {aid:<24} {status:<13} {msg}")
    print("end values:")
    for key, b in engine.bindings.items():
        val = engine.value(key)
        print(f"  {key:<16} {'BAD' if val is None else f'{val:.3f}':>10} {b.unit}")
    print(f"simulated {total / 60:g} min in {wall:.2f} s = {total / wall if wall else float('inf'):.0f}x real time")
    return 0


if __name__ == "__main__":
    sys.exit(main())
