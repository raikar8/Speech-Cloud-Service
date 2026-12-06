"""Label captured audio (workbook 7c).

In production, humans transcribe in a labelling tool, often starting from a
pre-label by a large offline model. This lab has two modes:

    python -m mlops.label --captures data/captures --label-studio /tmp/tasks.json   # export tasks
    python -m mlops.label --captures data/captures --oracle --out data/labels.jsonl

--oracle stands in for the human annotators: the lab's cars speak the
reference clips, so a captured turn is matched to its clip by audio hash
and gets that clip's reference transcript. Only for decoded-PCM uploads:
Opus is lossy, so Opus captures don't match byte-for-byte and stay unlabelled.
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import wave

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def pcm_sha(path: str) -> str:
    with wave.open(path) as w:
        return hashlib.sha256(w.readframes(w.getnframes())).hexdigest()


def captured(captures: str) -> list[dict]:
    items = []
    for side in sorted(glob.glob(os.path.join(captures, "**", "*.json"), recursive=True)):
        meta = json.load(open(side))
        meta["wav"] = side[:-5] + ".wav"
        items.append(meta)
    return items


def oracle_index(audio_dir: str) -> dict[str, tuple[str, str]]:
    refs = json.load(open(os.path.join(audio_dir, "transcripts.json")))
    return {pcm_sha(os.path.join(audio_dir, f"{n}.wav")): (n, t) for n, t in refs.items()
            if os.path.exists(os.path.join(audio_dir, f"{n}.wav"))}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--captures", default="data/captures")
    ap.add_argument("--oracle", action="store_true")
    ap.add_argument("--audio-dir", default=os.path.join(ROOT, "clients", "audio"))
    ap.add_argument("--out", default="data/labels.jsonl")
    ap.add_argument("--label-studio", help="write Label Studio import tasks here")
    a = ap.parse_args()
    items = captured(a.captures)
    if a.label_studio:
        tasks = [{"data": {"audio": f"/data/local-files/?d={it['wav']}",
                           "prelabel": it.get("transcript_redacted", ""), "turn_id": it["turn_id"]}}
                 for it in items]
        json.dump(tasks, open(a.label_studio, "w"), indent=1)
        print(f"{len(tasks)} Label Studio tasks -> {a.label_studio}")
    if a.oracle:
        idx, n = oracle_index(a.audio_dir), 0
        os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
        with open(a.out, "w") as f:
            for it in items:
                hit = idx.get(it["audio_sha256"])
                if hit:
                    f.write(json.dumps({"turn_id": it["turn_id"], "transcript": hit[1].upper().rstrip("."),
                                        "clip": hit[0], "labeller": "oracle"}) + "\n")
                    n += 1
        print(f"labelled {n} of {len(items)} captured turns -> {a.out}")


if __name__ == "__main__":
    main()
