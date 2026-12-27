import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from restore_point_lab.cli import main
from restore_point_lab.core import PRESETS, analyze, load_manifest
from restore_point_lab.render import to_html, to_json, to_markdown, to_table


def run(data):
    return analyze(load_manifest(data))


def snap(sid, when, stype="full", parent=None, **kw):
    base = {"id": sid, "taken_at": when, "type": stype, "size_gb": 10,
            "checksum_status": "ok", "encrypted": True, "key_available": True,
            "verified_at": when, "restore_tested_at": when,
            "replicas": [{"location": "nas", "media": "disk"},
                         {"location": "s3", "media": "object", "offsite": True,
                          "immutable": True, "credential_domain": "lock"}]}
    base.update(kw)
    if parent:
        base["parent"] = parent
    return base


def manifest(snaps, **kw):
    data = {"system": "db", "as_of": "2026-12-10T02:00:00Z",
            "targets": {"rpo_hours": 24, "rto_hours": 4, "retention_days": 1},
            "snapshots": snaps}
    data.update(kw)
    return data


def test_good_preset_passes():
    r = run(PRESETS["good"]())
    assert r["verdict"] == "PASS" and r["score"] == 100 and not r["findings"]


def test_bad_preset_blocks_with_root_cause():
    r = run(PRESETS["bad"]())
    assert r["verdict"] == "BLOCK" and r["score"] == 0
    assert r["latest_restorable"] == "inc-20261219"
    assert r["data_loss_hours"] == 192
    codes = {f["code"] for f in r["findings"]}
    assert {"RP002", "RP005", "RP006", "RP008", "RP014", "RP018"} <= codes
    broken = [p for p in r["points"] if p["id"] == "inc-20261226"][0]
    assert broken["root_causes"] == ["inc-20261220"]


def test_corrupt_incremental_kills_descendants_only():
    r = run(manifest([
        snap("full", "2026-12-08T02:00:00Z"),
        snap("inc1", "2026-12-09T02:00:00Z", "incremental", "full",
             checksum_status="corrupt"),
        snap("inc2", "2026-12-10T02:00:00Z", "incremental", "inc1"),
    ]))
    by_id = {p["id"]: p for p in r["points"]}
    assert by_id["full"]["restorable"]
    assert not by_id["inc1"]["restorable"] and not by_id["inc2"]["restorable"]
    assert by_id["inc2"]["root_causes"] == ["inc1"]
    assert r["latest_restorable"] == "full"


def test_differential_needs_only_full_plus_itself():
    r = run(manifest([
        snap("full", "2026-12-08T02:00:00Z"),
        snap("diff1", "2026-12-09T02:00:00Z", "differential", "full",
             checksum_status="corrupt"),
        snap("diff2", "2026-12-10T02:00:00Z", "differential", "full", size_gb=18),
    ]))
    by_id = {p["id"]: p for p in r["points"]}
    assert by_id["diff2"]["restorable"] and by_id["diff2"]["chain_length"] == 2
    assert r["latest_restorable"] == "diff2"


def test_synthetic_full_is_standalone():
    r = run(manifest([
        snap("full", "2026-12-08T02:00:00Z", checksum_status="corrupt"),
        snap("synth", "2026-12-10T02:00:00Z", "synthetic", "full"),
    ]))
    assert r["latest_restorable"] == "synth"
    assert [e["id"] for e in r["latest_chain"]] == ["synth"]


def test_missing_parent_and_cycle_are_findings_not_crashes():
    r = run(manifest([
        snap("a", "2026-12-09T02:00:00Z", "incremental", "ghost"),
        snap("b", "2026-12-10T02:00:00Z", "incremental", "c"),
        snap("c", "2026-12-09T12:00:00Z", "incremental", "b"),
    ]))
    assert r["latest_restorable"] is None
    assert any(f["code"] in ("RP001", "RP007") for f in r["findings"])


def test_ransomware_and_site_loss_scenarios():
    local_only = [{"location": "nas", "media": "disk", "credential_domain": "admin"}]
    r = run(manifest([snap("full", "2026-12-10T02:00:00Z", replicas=local_only)]))
    scenarios = {s["name"]: s for s in r["scenarios"]}
    assert scenarios["ransomware"]["latest_restorable"] is None
    assert scenarios["site_loss"]["latest_restorable"] is None
    assert any(f["code"] == "RP008" for f in r["findings"])


def test_immutable_offsite_survives_scenarios():
    r = run(manifest([snap("full", "2026-12-10T02:00:00Z")]))
    scenarios = {s["name"]: s for s in r["scenarios"]}
    assert scenarios["ransomware"]["within_rpo"]
    assert scenarios["site_loss"]["within_rpo"]
    assert r["rule_3_2_1_1_0"]["immutable_or_offline"]


def test_spof_impact_counts_descendants():
    snaps = [snap("full", "2026-12-07T02:00:00Z")]
    for i in range(1, 4):
        snaps.append(snap(f"inc{i}", f"2026-12-{7+i:02d}T02:00:00Z",
                          "incremental", snaps[-1]["id"]))
    r = run(manifest(snaps))
    by_id = {p["id"]: p for p in r["points"]}
    assert by_id["full"]["spof_impact"] == 4
    assert by_id["inc3"]["spof_impact"] == 1


def test_encrypted_without_key_is_unrestorable():
    r = run(manifest([snap("full", "2026-12-10T02:00:00Z", key_available=False)]))
    assert r["latest_restorable"] is None
    assert any(f["code"] == "RP013" for f in r["findings"])


def test_rpo_gap_and_restore_time_math():
    r = run(manifest([
        snap("full", "2026-12-01T02:00:00Z", size_gb=1024,
             replicas=[{"location": "nas", "media": "disk", "restore_mbps": 100},
                       {"location": "s3", "media": "object", "offsite": True,
                        "immutable": True, "credential_domain": "lock",
                        "restore_mbps": 100}]),
        snap("inc", "2026-12-10T02:00:00Z", "incremental", "full", size_gb=0),
    ]))
    assert any(f["code"] == "RP003" for f in r["findings"])  # 9-day gap
    # 1024 GB at 100 MB/s = 2.91h + 2 sets * 2min overhead = 2.98h
    assert abs(r["latest_restore_hours"] - 2.98) < 0.02


def test_secret_in_manifest_is_never_echoed():
    data = manifest([snap("full", "2026-12-10T02:00:00Z")])
    data["password"] = "hunter2-secret-value"
    data["snapshots"][0]["api_key"] = "hunter2-secret-value"
    r = run(data)
    for text in (to_table(r), to_markdown(r), to_html(r), to_json(r)):
        assert "hunter2-secret-value" not in text


def test_html_escapes_system_name():
    data = manifest([snap("full", "2026-12-10T02:00:00Z")],
                    system="<script>alert(1)</script>")
    page = to_html(run(data))
    assert "<script>alert(1)</script>" not in page
    assert "&lt;script&gt;" in page


def test_deterministic_and_cli_exit_codes(tmp_path, capsys):
    assert run(PRESETS["bad"]()) == run(PRESETS["bad"]())
    assert main(["preset", "good"]) == 0
    assert main(["preset", "bad"]) == 1
    path = tmp_path / "m.json"
    path.write_text(json.dumps(PRESETS["good"]()))
    assert main([str(path), "--format", "json"]) == 0
    assert main(["preset", "good", "--min-score", "101"]) == 1
    assert main(["analyze", str(tmp_path / "missing.json")]) == 2
    capsys.readouterr()


def test_init_writes_manifest(tmp_path):
    path = tmp_path / "backup-manifest.json"
    assert main(["init", str(path)]) == 0
    assert main(["init", str(path)]) == 2  # refuses overwrite
    assert main([str(path)]) == 0
