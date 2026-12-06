"""Versioned evaluation datasets with lineage and deletion (workbook 7c).

    python -m mlops.dataset build  --name incar-eval --captures data/captures --labels data/labels.jsonl
    python -m mlops.dataset list
    python -m mlops.dataset verify --name incar-eval
    python -m mlops.dataset forget --vehicle <vehicle-hash>      # a driver's deletion request
    python -m mlops.dataset purge-expired --captures data/captures

Audio is stored once, content-addressed (blobs/<sha256>.wav); a version is
an immutable manifest listing its items and a digest over them, like an
image digest. DVC or Azure ML data assets do the same at scale.
"""
from __future__ import annotations

import argparse
import datetime as dt
import glob
import hashlib
import json
import os
import shutil

from mlops.label import captured

ROOT_DIR = "datasets"


def _digest(items: list[dict]) -> str:
    h = hashlib.sha256()
    for it in sorted(items, key=lambda x: x["turn_id"]):
        h.update(f"{it['turn_id']}|{it['audio_sha256']}|{it['transcript']}\n".encode())
    return "sha256:" + h.hexdigest()


def versions(root: str, name: str) -> list[str]:
    d = os.path.join(root, name)
    return sorted((v for v in os.listdir(d) if v.startswith("v")), key=lambda v: int(v[1:])) if os.path.isdir(d) else []


def load(root: str, name: str, version: str | None = None) -> dict:
    version = version or versions(root, name)[-1]
    return json.load(open(os.path.join(root, name, version, "manifest.json")))


def save(root: str, manifest: dict) -> str:
    d = os.path.join(root, manifest["name"], manifest["version"])
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "manifest.json")
    with open(path, "w") as f:
        json.dump(manifest, f, indent=1)
    return path


def build(a) -> None:
    labels = {}
    for line in open(a.labels):
        rec = json.loads(line)
        labels[rec["turn_id"]] = rec
    os.makedirs(os.path.join(a.root, "blobs"), exist_ok=True)
    items = []
    for it in captured(a.captures):
        lab = labels.get(it["turn_id"])
        if not lab:
            continue  # unlabelled audio never enters an evaluation set
        blob = os.path.join(a.root, "blobs", f"{it['audio_sha256']}.wav")
        if not os.path.exists(blob):
            shutil.copyfile(it["wav"], blob)
        items.append({"turn_id": it["turn_id"], "vehicle": it["vehicle"], "region": it["region"],
                      "audio_sha256": it["audio_sha256"], "transcript": lab["transcript"],
                      "labeller": lab.get("labeller", "human"), "frontend": it.get("frontend"),
                      "asr_version_at_capture": it.get("asr_version"), "captured_at": it["captured_at"]})
    prev = versions(a.root, a.name)
    m = {"name": a.name, "version": f"v{len(prev) + 1}", "parent": prev[-1] if prev else None,
         "created": dt.datetime.now(dt.timezone.utc).isoformat(), "items": items,
         "digest": _digest(items), "vehicles": len({i["vehicle"] for i in items})}
    print(f"{a.name} {m['version']}: {len(items)} items from {m['vehicles']} vehicles, "
          f"{m['digest'][:19]}... -> {save(a.root, m)}")


def verify(a) -> None:
    bad = 0
    for v in versions(a.root, a.name):
        m = load(a.root, a.name, v)
        ok_digest = _digest(m["items"]) == m["digest"]
        missing = [i for i in m["items"] if not os.path.exists(os.path.join(a.root, "blobs", f"{i['audio_sha256']}.wav"))]
        bad += (not ok_digest) + len(missing)
        print(f"{a.name} {v}: digest {'ok' if ok_digest else 'MISMATCH'}, {len(m['items'])} items, "
              f"{len(missing)} missing blobs")
    raise SystemExit(1 if bad else 0)


def forget(a) -> None:
    """Deletion request: remove a vehicle's audio everywhere and record what it touched."""
    touched, freed = [], 0
    for name in sorted(n for n in os.listdir(a.root) if n not in ("blobs", "deletion_log.jsonl")):
        for v in versions(a.root, name):
            m = load(a.root, name, v)
            keep = [i for i in m["items"] if i["vehicle"] != a.vehicle]
            if len(keep) != len(m["items"]):
                touched.append({"dataset": name, "version": v, "old_digest": m["digest"],
                                "removed": len(m["items"]) - len(keep)})
                m["items"], m["digest"] = keep, _digest(keep)
                m["vehicles"] = len({i["vehicle"] for i in keep})
                m.setdefault("redactions", []).append({"vehicle": a.vehicle, "at": dt.datetime.now(dt.timezone.utc).isoformat()})
                save(a.root, m)
    used = {i["audio_sha256"] for n in os.listdir(a.root) if n not in ("blobs", "deletion_log.jsonl")
            for v in versions(a.root, n) for i in load(a.root, n, v)["items"]}
    for blob in glob.glob(os.path.join(a.root, "blobs", "*.wav")):
        if os.path.basename(blob)[:-4] not in used:
            os.remove(blob)
            freed += 1
    for it in captured(a.captures):
        if it["vehicle"] == a.vehicle:
            os.remove(it["wav"])
            os.remove(it["wav"][:-4] + ".json")
            freed += 1
    entry = {"vehicle": a.vehicle, "at": dt.datetime.now(dt.timezone.utc).isoformat(),
             "dataset_versions": touched, "files_deleted": freed,
             "note": "models trained on the old digests are listed by: python -m mlops.evaluate --runs-using <digest>"}
    with open(os.path.join(a.root, "deletion_log.jsonl"), "a") as f:
        f.write(json.dumps(entry) + "\n")
    print(json.dumps(entry, indent=1))


def purge_expired(a) -> None:
    today, n = dt.date.today().isoformat(), 0
    for it in captured(a.captures):
        if it.get("retain_until", "9999") < today:
            os.remove(it["wav"])
            os.remove(it["wav"][:-4] + ".json")
            n += 1
    print(f"purged {n} captures past their retention date")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["build", "list", "verify", "forget", "purge-expired"])
    ap.add_argument("--root", default=ROOT_DIR)
    ap.add_argument("--name", default="incar-eval")
    ap.add_argument("--captures", default="data/captures")
    ap.add_argument("--labels", default="data/labels.jsonl")
    ap.add_argument("--vehicle")
    a = ap.parse_args()
    if a.cmd == "list":
        for n in sorted(os.listdir(a.root)) if os.path.isdir(a.root) else []:
            for v in versions(a.root, n):
                m = load(a.root, n, v)
                print(f"{n} {v}  items={len(m['items'])}  vehicles={m['vehicles']}  {m['digest'][:19]}...  parent={m['parent']}")
        return
    if a.cmd == "forget" and not a.vehicle:
        ap.error("forget needs --vehicle")
    {"build": build, "verify": verify, "forget": forget, "purge-expired": purge_expired}[a.cmd](a)


if __name__ == "__main__":
    main()
