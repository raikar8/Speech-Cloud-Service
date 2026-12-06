import csv
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", "scripts"))
import quality_gate as qg  # noqa: E402

GATES = {"asr": {"max_wer": 0.05, "max_final_ms_median": 400},
         "load": {"max_p95_ms": 1200, "min_ok_ratio": 0.98}}


def _write(tmp_path, asr, rows):
    g = tmp_path / "gates.json"
    g.write_text(json.dumps(GATES))
    a = tmp_path / "asr.json"
    a.write_text(json.dumps(asr))
    c = tmp_path / "load.csv"
    with open(c, "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        w.writeheader()
        w.writerows(rows)
    return ["--gates", str(g), "--asr", str(a), "--load", str(c)]


GOOD_ASR = {"wer": 0.0, "final_ms_median": 250}
ROW = {"cars": 6, "p95_ms": 600, "status": json.dumps({"ok": 100})}


def test_all_pass(tmp_path):
    assert qg.main(_write(tmp_path, GOOD_ASR, [ROW])) == 0


def test_wer_regression_fails(tmp_path, capsys):
    assert qg.main(_write(tmp_path, {"wer": 0.08, "final_ms_median": 250}, [ROW])) == 1
    assert "FAIL  asr.wer" in capsys.readouterr().out


def test_gates_last_load_step_only(tmp_path):
    slow_first = dict(ROW, cars=2, p95_ms=5000)
    assert qg.main(_write(tmp_path, GOOD_ASR, [slow_first, ROW])) == 0
    assert qg.main(_write(tmp_path, GOOD_ASR, [ROW, dict(ROW, p95_ms=1500)])) == 1


def test_errors_fail_even_when_fast(tmp_path):
    rows = [dict(ROW, status=json.dumps({"ok": 90, "busy_capacity": 10}))]
    assert qg.main(_write(tmp_path, GOOD_ASR, rows)) == 1


def test_no_successful_turns_is_a_failure(tmp_path):
    rows = [dict(ROW, p95_ms="", status=json.dumps({"connection_lost": 5}))]
    assert qg.main(_write(tmp_path, GOOD_ASR, rows)) == 1


def test_repo_gate_file_is_valid():
    gates = json.load(open(os.path.join(qg.ROOT, "ci", "quality_gates.json")))
    assert set(gates) >= {"asr", "load"}
    assert 0 < gates["asr"]["max_wer"] < 1 and 0 < gates["load"]["min_ok_ratio"] <= 1


def test_entity_gate_applies_when_reported(tmp_path):
    gates = {"asr": {**GATES["asr"], "max_entity_error_rate": 0.25}, "load": GATES["load"]}
    args = _write(tmp_path, {"wer": 0.04, "final_ms_median": 50, "entity_error_rate": 0.5}, [ROW])
    (tmp_path / "gates.json").write_text(json.dumps(gates))
    assert qg.main(args) == 1
    args = _write(tmp_path, {"wer": 0.04, "final_ms_median": 50, "entity_error_rate": 0.125}, [ROW])
    (tmp_path / "gates.json").write_text(json.dumps(gates))
    assert qg.main(args) == 0
