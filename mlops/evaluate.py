"""Evaluate the running ASR on a versioned dataset and track it in MLflow (workbook 7c).

    python -m mlops.evaluate --dataset incar-eval                 # latest version
    python -m mlops.evaluate --dataset incar-eval --hotwords "JAZZ"
    python -m mlops.evaluate --runs-using sha256:ab12...          # lineage: which runs used a dataset digest

Every run records: dataset name, version and digest; the model version the
ASR server reported; the settings; WER, entity error rate and latency. So a
number on a dashboard can always be traced to the exact data and model.
Tracking store: MLFLOW_TRACKING_URI (default ./mlruns; Azure ML workspaces
expose an MLflow-compatible URI).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))
os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
# The lab uses MLflow's local file store (no server, no database). MLflow 3 keeps it
# in maintenance mode; a team uses a tracking server or the Azure ML workspace URI.
os.environ.setdefault("MLFLOW_ALLOW_FILE_STORE", "true")

from asr_eval import evaluate  # noqa: E402

from mlops.dataset import load  # noqa: E402

EXPERIMENT = "asr-incar-eval"


def entity_catalog(audio_dir: str) -> list[str]:
    exp = json.load(open(os.path.join(audio_dir, "expected.json")))
    return sorted({e for k, v in exp.items() if not k.startswith("_") for e in v.get("entities", [])})


def items_from(manifest: dict, root: str, catalog: list[str]) -> list[dict]:
    out = []
    for it in manifest["items"]:
        ref = it["transcript"]
        ents = [e for e in catalog if f" {e} " in f" {ref.upper()} "]
        out.append({"name": it["turn_id"], "path": os.path.join(root, "blobs", f"{it['audio_sha256']}.wav"),
                    "ref": ref, "entities": ents})
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", default="incar-eval")
    ap.add_argument("--version")
    ap.add_argument("--root", default="datasets")
    ap.add_argument("--target", default=os.getenv("ASR_TARGET", "127.0.0.1:50051"))
    ap.add_argument("--hotwords", default="")
    ap.add_argument("--audio-dir", default=os.path.join(ROOT, "clients", "audio"))
    ap.add_argument("--json")
    ap.add_argument("--runs-using", help="list MLflow runs that used this dataset digest")
    a = ap.parse_args()
    import mlflow
    mlflow.set_tracking_uri(os.getenv("MLFLOW_TRACKING_URI", "file:./mlruns"))
    mlflow.set_experiment(EXPERIMENT)
    if a.runs_using:
        runs = mlflow.search_runs(filter_string=f"params.dataset_digest = '{a.runs_using}'",
                                  output_format="list")
        for r in runs:
            p, m = r.data.params, r.data.metrics
            print(f"{r.info.run_id[:8]}  {p.get('dataset')} {p.get('dataset_version')}  "
                  f"asr={p.get('asr_version')}  hotwords={p.get('hotwords')}  "
                  f"wer={m.get('wer')}  entity_error_rate={m.get('entity_error_rate')}")
        if not runs:
            print("no runs used this digest")
        return
    m = load(a.root, a.dataset, a.version)
    items = items_from(m, a.root, entity_catalog(a.audio_dir))
    r = asyncio.run(evaluate(a.target, items, realtime=True, hotwords=a.hotwords, quiet=True))
    with mlflow.start_run(run_name=f"{a.dataset}-{m['version']}") as run:
        mlflow.log_params({"dataset": a.dataset, "dataset_version": m["version"],
                           "dataset_digest": m["digest"], "dataset_items": len(items),
                           "asr_version": r["asr_version"], "hotwords": a.hotwords or "-"})
        mlflow.log_metrics({k: r[k] for k in ("wer", "entity_error_rate", "final_ms_median")
                            if r[k] is not None})
    print(f"{a.dataset} {m['version']} ({len(items)} items, {m['digest'][:19]}...) on {r['asr_version']}: "
          f"WER {r['wer']:.1%}, entity errors {r['entity_misses']}/{r['entities']}, "
          f"final median {r['final_ms_median']:.0f} ms  [mlflow run {run.info.run_id[:8]}]")
    if a.json:
        json.dump({**r, "dataset_version": m["version"], "dataset_digest": m["digest"],
                   "mlflow_run": run.info.run_id}, open(a.json, "w"), indent=1)


if __name__ == "__main__":
    main()
