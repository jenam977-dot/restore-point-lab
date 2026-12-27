# Restore Point Lab

**Your backup jobs are green. Can you actually restore?**

Backup dashboards report on *jobs*, not on *recovery*. A corrupt Wednesday
incremental silently kills Thursday and Friday. A 23-set chain takes longer
to restore than the business can survive. Every copy sits on one NAS under
one admin account, so ransomware deletes production and backups together.
Nobody finds out until the worst day of the year.

Restore Point Lab reads a JSON manifest describing your snapshots, their
dependency chain, and their replicas — then answers, offline and
deterministically:

- What is the **newest point that can actually restore** (not the newest job)?
- How much **data do we lose** (RPO) and how long does the **restore take**
  (RTO, from chain bytes ÷ per-replica throughput + per-set overhead)?
- What survives **site loss**, **ransomware** deleting every online mutable
  copy, the **worst credential-domain compromise**, losing the **single most
  load-bearing snapshot**, and **every unverified checksum being corrupt**?
- Which snapshot is a **single point of failure**, and how many restore
  points die with it?
- Does the newest restorable point satisfy **3-2-1-1-0**?
- What would each **fix** buy, quantified on the same manifest?

It never touches a backup, a storage system, or the network. Zero
dependencies, Python ≥ 3.10, MIT.

## Install

```bash
pip install restore-point-lab
# PyPI release prepared; until it lands: pip install git+https://github.com/jenam977-dot/restore-point-lab.git
```

## Quick start

```bash
restore-lab preset bad     # a realistic broken setup: BLOCK, 0/100
restore-lab preset good    # weekly synthetic fulls + immutable offsite: PASS
restore-lab init backup-manifest.json   # starter manifest to edit
restore-lab backup-manifest.json        # analyze yours
restore-lab backup-manifest.json --format html --output report.html
restore-lab backup-manifest.json --fail-on high --min-score 80   # CI gate
```

Exit codes: `0` pass, `1` findings at/above `--fail-on` (default `high`) or
score below `--min-score`, `2` usage/input error.

## The bad preset, in one paragraph

Sample output (`restore-lab examples/bad.json`, trimmed):

```text
Restore Point Lab — orders-db (as of 2026-12-27T02:00:00Z)
Verdict: BLOCK   Score: 0/100 (F)
Snapshots: 30   Restorable points: 23
Headline: newest restorable inc-20261219 (2026-12-19T02:00:00Z, 192h data loss, ~5.74h to restore, 23-set chain)
Targets: RPO 24h · RTO 4h · retention 30d · max chain 14

Disaster scenarios (newest restorable after the loss):
  [RPO BREACH] site_loss: — (nothing restorable)
  [RPO BREACH] ransomware: — (nothing restorable)
  [RPO BREACH] unverified_is_corrupt: — (nothing restorable)
  [RPO BREACH] credential:domain-admin: — (nothing restorable)
  [RPO BREACH] lose:full-20261127: — (nothing restorable)
```

A 500 GB full from 27 Nov, then 29 daily incrementals on one local NAS,
unencrypted, never verified, never restore-tested, all deletable with the
domain-admin account. The 20 Dec incremental is corrupt, so the newest
*restorable* point is 19 Dec — **192 hours of data loss** against a 24h RPO —
through a **23-set chain** that takes **~5.7h** to restore against a 4h RTO.
Site loss and ransomware both leave **nothing**. The tool names the corrupt
set as the root cause, flags the base full as a single point of failure for
23 restore points, and shows that a synthetic full would cut the restore to
~1.5h.

## Manifest format

```json
{
  "system": "orders-db",
  "as_of": "2026-12-26T02:00:00Z",
  "primary_location": "nas-local",
  "targets": {"rpo_hours": 24, "rto_hours": 4, "retention_days": 30,
              "max_chain_length": 14, "verify_interval_days": 30,
              "restore_test_interval_days": 90, "throughput_mbps": 100,
              "overhead_minutes_per_set": 2},
  "snapshots": [
    {"id": "full-20261220", "type": "synthetic",
     "taken_at": "2026-12-20T02:00:00Z", "size_gb": 200,
     "status": "ok", "checksum_status": "ok",
     "encrypted": true, "key_available": true, "app_consistent": true,
     "verified_at": "2026-12-20T05:00:00Z",
     "restore_tested_at": "2026-12-15T10:00:00Z",
     "retention_until": "2027-03-20T02:00:00Z",
     "replicas": [
       {"location": "nas-local", "media": "disk",
        "credential_domain": "backup-admin", "restore_mbps": 400},
       {"location": "s3-offsite", "media": "object", "offsite": true,
        "immutable": true, "credential_domain": "cloud-lock",
        "restore_mbps": 150},
       {"location": "tape-vault", "media": "tape", "offsite": true,
        "offline": true, "credential_domain": "tape", "restore_mbps": 80}
     ]},
    {"id": "inc-20261221", "type": "incremental", "parent": "full-20261220",
     "taken_at": "2026-12-21T02:00:00Z", "size_gb": 4, "...": "..."}
  ]
}
```

Snapshot types: `full` and `synthetic` restore standalone; `incremental`
and `log` require their `parent`; `differential` requires its base full.
Extra `dependencies` (e.g. identity/DNS/cert snapshots that must restore
first) are honoured transitively. Unknown manifest fields are ignored and
never echoed into reports, so a stray secret cannot leak.

## What it checks (RP001–RP022)

No restorable point · RPO breach · historical RPO gaps · over-long chains ·
RTO breach · broken chain with root cause · missing parent / cycle ·
no immutable/offline copy · no offsite copy · 3-2-1 not met · stale or
missing verification · corrupt/unverified checksums · missing encryption
keys / unencrypted offsite copies · one credential domain for everything ·
retention shorter than ransomware dwell time · not application-consistent ·
single point of failure · site-loss and ransomware scenario breaches ·
duplicate/future/mis-ordered snapshots · size anomalies (incremental bigger
than the full, shrinking differential) · restore drill never run / overdue.

Every finding carries a plain-English explanation and a fix. Output as
table, JSON, Markdown, or a self-contained HTML report with a restore-point
timeline (bar height = chain length, red = unrestorable).

## Honest limits

- The manifest is only as truthful as whoever generates it; generate it from
  your backup catalogue, don't hand-maintain it.
- Restore time is an estimate (bytes ÷ throughput + per-set overhead), not a
  drill. It exists to catch order-of-magnitude RTO lies before the drill.
- It cannot verify that a checksum is *actually* ok — it reasons about the
  verification evidence you record. That is the point: unrecorded
  verification is treated as no verification.

## Contributing

Issues and pull requests are welcome. Please include a minimal reproduction
(input file or scenario) for bugs, and a failing test for behaviour changes.

```bash
pip install -e . pytest
python -m pytest -q
```

Keep changes small and deterministic: no network calls in tests, no new
runtime dependencies without discussion, and never print secret values in
reports or test output.

## License

MIT. See [RESEARCH.md](RESEARCH.md) for the failure data behind the design.
