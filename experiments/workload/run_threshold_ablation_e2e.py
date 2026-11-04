#!/usr/bin/env python3
"""
Threshold (t) ablation for zkRoam, on the real E2E settlement contracts.

For every t in --thresholds it:
  fresh network -> deploy verifier + anchor -> zkroam_workload_e2e.py (aggregate,
  fixed nproofs, fixed num_vmnos) -> collect artifacts -> network down
then merges every leg's *_sweep_summary.csv into
  <results-root>/zkroam-ablation-<network>-<N>vmnos_e2e/ablation_summary.csv
adding a `threshold` column and the derived E2E gas per session.

Only the attestation threshold varies. The committee size M (num_attesters) is held
fixed at max(thresholds) so that M is not a confounder; override with --num-attesters.
A fresh network per t guarantees the anchor is deployed with the right threshold
and that no state leaks between legs.

Examples:
  python3 workload/run_threshold_ablation_e2e.py --network baseline
  python3 workload/run_threshold_ablation_e2e.py --network baseline --num-vmnos 64 \
        --nproofs 8 --thresholds 1 2 3 5 7 10 --runs 10
  python3 workload/run_threshold_ablation_e2e.py --network baseline --thresholds 3 --force
"""
import argparse
import csv
import json
import os
import shutil
import sys

import yaml  # pip install pyyaml

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from run_zkroam_experiment_e2e import (  # noqa: E402
    ROOT, NETWORK_SCRIPTS, DEPLOYED_CONTRACTS,
    run, teardown, start_network, build_contracts, check_all_legs_valid,
)

# Per-session commit gas is NOT part of the aggregate-only workload (the aggregate
# path has no commit leg). The paper's E2E figure adds it back; measure it once
# (individual-mode commit leg) and pass it in, or leave at the paper value.
DEFAULT_COMMIT_GAS = 50400


def build_cfg(tmpl, args, network, t, out_dir_rel):
    cfg = json.loads(json.dumps(tmpl))  # deep copy
    cfg["experiment"]["name"] = f"zkroam_ablation_t{t}_{network}_{args.num_vmnos}vmnos"
    cfg.setdefault("workload", {})
    cfg["workload"]["num_vmnos"] = args.num_vmnos
    cfg["workload"]["num_attesters"] = args.num_attesters or max(args.thresholds)
    cfg["workload"][args.threshold_key] = t
    cfg.setdefault("contracts", {})["forge_out"] = args.forge_out
    cfg["output"]["out_dir"] = out_dir_rel
    cfg.setdefault("sweep", {})
    cfg["sweep"]["nproofs"] = [args.nproofs]
    cfg["sweep"]["mode"] = "aggregate"
    if args.runs:
        cfg["sweep"]["runs"] = args.runs
    return cfg


def run_leg(args, network, t, tmpl, root_rel):
    out_dir_rel = os.path.join(root_rel, f"t{t}")
    out_dir = os.path.join(ROOT, out_dir_rel)
    if os.path.exists(os.path.join(out_dir, "run.log")) and not args.force:
        print(f"SKIP {out_dir_rel} (exists; use --force to rerun)")
        return "skipped"
    os.makedirs(out_dir, exist_ok=True)

    cfg = build_cfg(tmpl, args, network, t, out_dir_rel)
    cfg_path = os.path.join(out_dir, "config.yml")
    with open(cfg_path, "w") as f:
        yaml.safe_dump(cfg, f, sort_keys=False)
    deployed_rel = cfg["contracts"].get("deployed_contracts", DEPLOYED_CONTRACTS)

    status = "ok"
    with open(os.path.join(out_dir, "run.log"), "w") as log:
        try:
            if not args.reuse_network:
                start_network(network, log)
            print(f"Ablation leg t={t} (M={cfg['workload']['num_attesters']}), "
                  f"{args.num_vmnos} vmnos, nproofs={args.nproofs}...", flush=True)
            run([sys.executable, "workload/zkroam_workload_e2e.py",
                 "--config", os.path.relpath(cfg_path, ROOT)], log)
            check_all_legs_valid(out_dir)
            for src in ("networkFiles/topology.json", deployed_rel):
                if os.path.exists(os.path.join(ROOT, src)):
                    shutil.copy(os.path.join(ROOT, src), out_dir)
        except Exception as e:
            status = f"FAILED: {e}"
            log.write(f"\n{status}\n")
            print(f"\n{status}", file=sys.stderr)
        finally:
            if not args.reuse_network and not args.keep_network:
                teardown(log)
    return status


def merge_results(args, root_rel, statuses):
    """Concatenate all legs' sweep summaries, tag with t, add E2E gas/session."""
    root = os.path.join(ROOT, root_rel)
    rows, fields = [], []
    for t in args.thresholds:
        leg = os.path.join(root, f"t{t}")
        if not os.path.isdir(leg):
            continue
        for fn in sorted(os.listdir(leg)):
            if not fn.endswith("_sweep_summary.csv"):
                continue
            with open(os.path.join(leg, fn)) as fh:
                for row in csv.DictReader(fh):
                    row = {"threshold": t, **row}
                    rows.append(row)
                    for k in row:
                        if k not in fields:
                            fields.append(k)
    if not rows:
        print("No sweep summaries found; nothing to merge.")
        return

    # Derived column: needs the per-VMNO aggregate gas column of your summary CSV.
    gas_col = args.gas_column
    if gas_col in fields:
        extra = ["e2e_gas_per_session"]
        for r in rows:
            try:
                relay = float(r[gas_col])
                r["e2e_gas_per_session"] = round(args.commit_gas + relay / args.nproofs, 1)
            except (ValueError, TypeError, KeyError):
                r["e2e_gas_per_session"] = ""
        fields += extra
    else:
        print(f"WARNING: gas column '{gas_col}' not in summary CSV; skipping E2E gas. "
              f"Available: {fields}. Re-run merge with --gas-column <name>.")

    out = os.path.join(root, "ablation_summary.csv")
    with open(out, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields)
        w.writeheader()
        w.writerows(rows)
    print(f"Merged {len(rows)} rows -> {os.path.relpath(out, ROOT)}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--network", required=True, choices=list(NETWORK_SCRIPTS))
    ap.add_argument("--thresholds", nargs="+", type=int, default=[1, 2, 3, 5, 7, 10])
    ap.add_argument("--num-vmnos", type=int, default=64)
    ap.add_argument("--nproofs", type=int, default=8, help="sessions per VMNO (single value)")
    ap.add_argument("--runs", type=int, help="override sweep.runs (paper: 10 per point)")
    ap.add_argument("--num-attesters", type=int,
                    help="committee size M (default: max(thresholds), fixed across t)")
    ap.add_argument("--threshold-key", default="threshold",
                    help="workload.<key> in config.yml holding the attestation threshold "
                         "(check the name your zkroam_workload_e2e.py reads)")
    ap.add_argument("--gas-column", default="aggregate_gas_per_vmno",
                    help="column of *_sweep_summary.csv holding aggregate gas per VMNO "
                         "(anchor + settleBatch)")
    ap.add_argument("--commit-gas", type=float, default=DEFAULT_COMMIT_GAS,
                    help="per-session commit gas added to get E2E gas/session")
    ap.add_argument("--config", default="workload/config.yml", help="template config")
    ap.add_argument("--forge-out", default="out")
    ap.add_argument("--no-build", action="store_true")
    ap.add_argument("--results-root", default="results")
    ap.add_argument("--reuse-network", action="store_true",
                    help="use the running network (NOT recommended: threshold is set at deploy)")
    ap.add_argument("--keep-network", action="store_true")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--merge-only", action="store_true",
                    help="skip running, only re-merge existing legs")
    args = ap.parse_args()

    if args.num_attesters and args.num_attesters < max(args.thresholds):
        sys.exit("--num-attesters must be >= max(thresholds)")

    with open(os.path.join(ROOT, args.config)) as f:
        tmpl = yaml.safe_load(f)

    root_rel = os.path.join(args.results_root,
                            f"zkroam-ablation-{args.network}-{args.num_vmnos}vmnos_e2e")
    statuses = []
    if not args.merge_only:
        build_contracts(args.forge_out, args.no_build)
        for t in args.thresholds:
            print(f"\n{'=' * 70}\n  ablation | {args.network} | t={t}\n{'=' * 70}", flush=True)
            statuses.append((t, run_leg(args, args.network, t, tmpl, root_rel)))

    merge_results(args, root_rel, statuses)

    if statuses:
        print("\n" + "=" * 70 + "\nSUMMARY")
        for t, s in statuses:
            print(f"  t={t:<3d} {s}")
        sys.exit(0 if all(s in ("ok", "skipped") for _, s in statuses) else 1)


if __name__ == "__main__":
    main()