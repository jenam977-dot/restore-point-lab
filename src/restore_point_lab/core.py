"""Restore Point Lab core.

Deterministic, offline analysis of a backup manifest.  The tool never touches
a backup, a storage system, or the network: it reads a JSON description of
snapshots (full / incremental / differential / synthetic / log), their
dependency chain, and their replicas, then answers the only question that
matters on the worst day of the year:

    "If production died right now, what is the newest point we can actually
     restore, how long would it take, and what single loss breaks it?"

Key mechanisms
--------------
* Transitive restorability over the dependency graph (a corrupt Wednesday
  incremental silently kills Thursday and Friday).
* Restore-time estimation from chain bytes, per-replica throughput, and a
  per-set handling overhead, checked against the RTO target.
* RPO analysis: age of the newest *restorable* point (not the newest backup
  job), plus every historical gap between restorable points.
* Disaster scenarios re-evaluated on the same graph: site loss, ransomware
  deleting every online mutable copy, worst credential-domain compromise,
  worst single-snapshot loss, and "every unverified checksum is corrupt".
* Single-point-of-failure impact: for every snapshot, how many restore
  points die with it (reverse transitive closure).
* 3-2-1-1-0 evaluation on the newest restorable point's replicas.
* What-if fixes (synthetic full, immutable offsite copy, verify everything,
  double restore throughput) quantified on the same manifest.
"""
from __future__ import annotations

import copy
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

SEVERITIES = ["critical", "high", "medium", "low"]
_PENALTY = {"critical": 30, "high": 14, "medium": 6, "low": 2}
_SNAPSHOT_TYPES = {"full", "incremental", "differential", "synthetic", "log"}
_STANDALONE = {"full", "synthetic"}
_OK_STATUSES = {"ok", "success", "succeeded", "complete", "completed"}
_BAD_CHECKSUMS = {"corrupt", "missing", "failed", "mismatch"}


def parse_time(value, field_name="time"):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc)
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError(f"invalid ISO-8601 {field_name}: {value!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if dt else None


def _num(value, default, field_name):
    if value is None:
        return float(default)
    try:
        out = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{field_name} must be a number")
    if not math.isfinite(out) or out < 0:
        raise ValueError(f"{field_name} must be a finite non-negative number")
    return out


@dataclass
class Replica:
    location: str = "local"
    media: str = "disk"
    offsite: bool = False
    immutable: bool = False
    offline: bool = False
    status: str = "ok"
    credential_domain: str = "default"
    restore_mbps: float | None = None

    @property
    def ok(self):
        return self.status.lower() in _OK_STATUSES


@dataclass
class Snapshot:
    id: str
    taken_at: datetime
    type: str = "full"
    parent: str | None = None
    dependencies: list = field(default_factory=list)
    size_gb: float = 0.0
    status: str = "ok"
    checksum_status: str = "unknown"
    encrypted: bool = False
    key_available: bool = True
    app_consistent: bool = True
    verified_at: datetime | None = None
    restore_tested_at: datetime | None = None
    retention_until: datetime | None = None
    restore_mbps: float | None = None
    replicas: list = field(default_factory=list)

    @property
    def own_ok(self):
        return self.status.lower() in _OK_STATUSES

    @property
    def checksum_bad(self):
        return self.checksum_status.lower() in _BAD_CHECKSUMS

    def required_ids(self):
        ids = []
        if self.type not in _STANDALONE and self.parent:
            ids.append(self.parent)
        for dep in self.dependencies:
            if dep not in ids:
                ids.append(dep)
        return ids


@dataclass
class Manifest:
    system: str
    as_of: datetime | None
    targets: dict
    snapshots: list
    primary_location: str = "local"


_DEFAULT_TARGETS = {
    "rpo_hours": 24.0,
    "rto_hours": 4.0,
    "retention_days": 30.0,
    "max_chain_length": 14,
    "verify_interval_days": 30.0,
    "restore_test_interval_days": 90.0,
    "throughput_mbps": 100.0,
    "overhead_minutes_per_set": 2.0,
    "critical": True,
}


def load_manifest(data):
    """Validate and normalise a manifest dict. Unknown fields are ignored
    (and therefore never echoed back), so a stray secret in the manifest
    cannot leak into a report."""
    if not isinstance(data, dict):
        raise ValueError("manifest must be a JSON object")
    raw_snaps = data.get("snapshots")
    if not isinstance(raw_snaps, list) or not raw_snaps:
        raise ValueError("manifest needs a non-empty 'snapshots' list")
    targets = dict(_DEFAULT_TARGETS)
    for key, value in (data.get("targets") or {}).items():
        if key in targets:
            targets[key] = value if key == "critical" else _num(value, targets[key], f"targets.{key}")
    snapshots = []
    for i, raw in enumerate(raw_snaps):
        if not isinstance(raw, dict):
            raise ValueError(f"snapshots[{i}] must be an object")
        sid = raw.get("id")
        if not sid or not isinstance(sid, str):
            raise ValueError(f"snapshots[{i}] needs a string 'id'")
        stype = str(raw.get("type", "full")).lower()
        if stype not in _SNAPSHOT_TYPES:
            raise ValueError(f"snapshot {sid}: unknown type {stype!r} "
                             f"(expected one of {sorted(_SNAPSHOT_TYPES)})")
        replicas = []
        for j, rep in enumerate(raw.get("replicas") or []):
            if not isinstance(rep, dict):
                raise ValueError(f"snapshot {sid} replicas[{j}] must be an object")
            replicas.append(Replica(
                location=str(rep.get("location", "local")),
                media=str(rep.get("media", "disk")),
                offsite=bool(rep.get("offsite", False)),
                immutable=bool(rep.get("immutable", False)),
                offline=bool(rep.get("offline", False)),
                status=str(rep.get("status", "ok")),
                credential_domain=str(rep.get("credential_domain", "default")),
                restore_mbps=(_num(rep["restore_mbps"], 0, "restore_mbps")
                              if rep.get("restore_mbps") else None),
            ))
        if not replicas:
            # A snapshot described without replicas is one local disk copy.
            replicas = [Replica(location=str(raw.get("location", "local")),
                                media=str(raw.get("media", "disk")),
                                offsite=bool(raw.get("offsite", False)),
                                immutable=bool(raw.get("immutable", False)),
                                offline=bool(raw.get("offline", False)),
                                credential_domain=str(raw.get("credential_domain", "default")))]
        snapshots.append(Snapshot(
            id=sid,
            taken_at=parse_time(raw.get("taken_at"), f"{sid}.taken_at"),
            type=stype,
            parent=raw.get("parent"),
            dependencies=[str(d) for d in (raw.get("dependencies") or [])],
            size_gb=_num(raw.get("size_gb"), 0, f"{sid}.size_gb"),
            status=str(raw.get("status", "ok")),
            checksum_status=str(raw.get("checksum_status", "unknown")).lower(),
            encrypted=bool(raw.get("encrypted", False)),
            key_available=bool(raw.get("key_available", True)),
            app_consistent=bool(raw.get("app_consistent", True)),
            verified_at=parse_time(raw.get("verified_at"), f"{sid}.verified_at"),
            restore_tested_at=parse_time(raw.get("restore_tested_at"), f"{sid}.restore_tested_at"),
            retention_until=parse_time(raw.get("retention_until"), f"{sid}.retention_until"),
            restore_mbps=(_num(raw["restore_mbps"], 0, "restore_mbps")
                          if raw.get("restore_mbps") else None),
            replicas=replicas,
        ))
        if snapshots[-1].taken_at is None:
            raise ValueError(f"snapshot {sid} needs 'taken_at'")
    return Manifest(
        system=str(data.get("system", "unnamed-system")),
        as_of=parse_time(data.get("as_of"), "as_of"),
        targets=targets,
        snapshots=snapshots,
        primary_location=str(data.get("primary_location", "local")),
    )


# --------------------------------------------------------------------------
# Restorability evaluation over the dependency graph
# --------------------------------------------------------------------------

def _evaluate(manifest, removed_ids=frozenset(), replica_filter=None,
              corrupt_unverified=False):
    """Return {id: verdict} for every snapshot under a loss scenario.

    replica_filter(replica) -> bool decides which replicas survive the
    scenario.  removed_ids are snapshots destroyed outright.
    """
    by_id = {}
    for snap in manifest.snapshots:
        by_id.setdefault(snap.id, snap)  # first wins; duplicates flagged later
    targets = manifest.targets
    memo = {}
    visiting = []

    def verdict(snap):
        if snap.id in memo:
            return memo[snap.id]
        if snap.id in visiting:
            cycle = visiting[visiting.index(snap.id):] + [snap.id]
            return {"restorable": False, "clean": False, "chain": [],
                    "restore_seconds": None, "restore_gb": 0.0,
                    "reasons": [f"dependency cycle: {' -> '.join(cycle)}"],
                    "root_causes": [snap.id], "cycle": True}
        visiting.append(snap.id)
        reasons, roots = [], []
        if snap.id in removed_ids:
            reasons.append("destroyed in this scenario")
            roots.append(snap.id)
        if not snap.own_ok:
            reasons.append(f"backup status is '{snap.status}'")
            roots.append(snap.id)
        if snap.checksum_bad:
            reasons.append(f"checksum is {snap.checksum_status}")
            roots.append(snap.id)
        elif corrupt_unverified and snap.checksum_status != "ok":
            reasons.append("checksum never verified (assumed corrupt in this scenario)")
            roots.append(snap.id)
        if snap.encrypted and not snap.key_available:
            reasons.append("encrypted but the decryption key is not available")
            roots.append(snap.id)
        surviving = [r for r in snap.replicas
                     if r.ok and (replica_filter is None or replica_filter(r))]
        if not surviving:
            reasons.append("no surviving replica")
            roots.append(snap.id)
        chain, chain_ids, restore_gb, seconds = [], set(), 0.0, 0.0
        clean = snap.app_consistent
        for req_id in snap.required_ids():
            parent = by_id.get(req_id)
            if parent is None:
                reasons.append(f"required snapshot '{req_id}' is missing from the manifest")
                roots.append(req_id)
                continue
            pv = verdict(parent)
            if not pv["restorable"]:
                reasons.append(f"depends on unrestorable '{req_id}'")
                roots.extend(pv["root_causes"] or [req_id])
            clean = clean and pv["clean"]
            for entry in pv["chain"]:
                if entry["id"] not in chain_ids:
                    chain_ids.add(entry["id"])
                    chain.append(entry)
        visiting.pop()
        if snap.id not in chain_ids:
            chain.append({"id": snap.id, "type": snap.type,
                          "taken_at": _iso(snap.taken_at), "size_gb": snap.size_gb})
        chain.sort(key=lambda e: e["taken_at"])
        restorable = not reasons
        if restorable:
            for entry in chain:
                member = by_id[entry["id"]]
                member_reps = [r for r in member.replicas
                               if r.ok and (replica_filter is None or replica_filter(r))]
                speeds = [r.restore_mbps for r in member_reps if r.restore_mbps]
                if member.restore_mbps:
                    speeds.append(member.restore_mbps)
                mbps = max(speeds) if speeds else targets["throughput_mbps"]
                restore_gb += member.size_gb
                seconds += member.size_gb * 1024.0 / max(mbps, 0.001)
                seconds += targets["overhead_minutes_per_set"] * 60.0
        result = {"restorable": restorable, "clean": bool(restorable and clean),
                  "chain": chain, "restore_seconds": seconds if restorable else None,
                  "restore_gb": round(restore_gb, 3), "reasons": reasons,
                  "root_causes": sorted(set(roots)), "cycle": False}
        memo[snap.id] = result
        return result

    return {snap.id: verdict(snap) for snap in manifest.snapshots}


def _latest_restorable(manifest, verdicts):
    ok = [s for s in manifest.snapshots if verdicts[s.id]["restorable"]]
    return max(ok, key=lambda s: s.taken_at) if ok else None


def _scenario(manifest, as_of, name, description, **kwargs):
    verdicts = _evaluate(manifest, **kwargs)
    latest = _latest_restorable(manifest, verdicts)
    age_h = (as_of - latest.taken_at).total_seconds() / 3600.0 if latest else None
    return {
        "name": name, "description": description,
        "latest_restorable": latest.id if latest else None,
        "latest_at": _iso(latest.taken_at) if latest else None,
        "data_loss_hours": round(age_h, 2) if age_h is not None else None,
        "within_rpo": bool(latest and age_h <= manifest.targets["rpo_hours"]),
        "restorable_points": sum(1 for v in verdicts.values() if v["restorable"]),
    }


def _spof_impact(manifest, verdicts):
    """For each snapshot, how many currently-restorable points die with it."""
    children = {}
    for snap in manifest.snapshots:
        for req in snap.required_ids():
            children.setdefault(req, set()).add(snap.id)
    impact = {}
    for snap in manifest.snapshots:
        seen, stack = set(), [snap.id]
        while stack:
            cur = stack.pop()
            for child in children.get(cur, ()):  # descendants only
                if child not in seen:
                    seen.add(child)
                    stack.append(child)
        killed = [sid for sid in seen | {snap.id}
                  if sid in verdicts and verdicts[sid]["restorable"]]
        impact[snap.id] = len(killed)
    return impact


# --------------------------------------------------------------------------
# Findings + scoring
# --------------------------------------------------------------------------

def _finding(code, severity, title, detail, fix):
    return {"code": code, "severity": severity, "title": title,
            "detail": detail, "fix": fix}


def analyze(manifest, as_of=None):
    targets = manifest.targets
    as_of = as_of or manifest.as_of or datetime.now(timezone.utc)
    snaps = sorted(manifest.snapshots, key=lambda s: s.taken_at)
    verdicts = _evaluate(manifest)
    findings = []

    # Structural problems -------------------------------------------------
    ids = [s.id for s in snaps]
    for dup in sorted({i for i in ids if ids.count(i) > 1}):
        findings.append(_finding("RP019", "high", f"Duplicate snapshot id '{dup}'",
                                 "Two snapshots share an id; dependency resolution is ambiguous.",
                                 "Give every snapshot a unique, immutable id."))
    by_id = {}
    for s in snaps:
        by_id.setdefault(s.id, s)
    for s in snaps:
        if s.taken_at > as_of:
            findings.append(_finding("RP019", "medium", f"Snapshot '{s.id}' is in the future",
                                     f"taken_at {_iso(s.taken_at)} is after as_of {_iso(as_of)}.",
                                     "Fix clock skew / manifest generation; future points cannot be restored from."))
        for req in s.required_ids():
            parent = by_id.get(req)
            if parent is None:
                findings.append(_finding("RP007", "critical", f"'{s.id}' requires missing '{req}'",
                                         "A link in the restore chain is absent, so this point and everything built on it cannot restore.",
                                         "Locate the missing set or take a fresh full backup to start a new chain."))
            elif parent.taken_at >= s.taken_at:
                findings.append(_finding("RP019", "high", f"'{s.id}' depends on a newer snapshot '{req}'",
                                         "Restore chains must apply oldest-first; a parent taken later indicates a broken manifest or clock skew.",
                                         "Correct the parent links / clocks before trusting this chain."))
        if s.type == "differential" and s.parent and s.parent in by_id \
                and by_id[s.parent].type not in ("full", "synthetic"):
            findings.append(_finding("RP019", "medium", f"Differential '{s.id}' is based on a {by_id[s.parent].type}",
                                     "A differential must be measured against a full backup; basing it on an incremental makes the chain longer than it looks.",
                                     "Re-base differentials on the last full/synthetic."))
        if s.type == "incremental" and not s.parent and not s.dependencies:
            findings.append(_finding("RP007", "critical", f"Incremental '{s.id}' has no parent",
                                     "An incremental without its base is unrestorable by construction.",
                                     "Record the parent for every incremental, or take a full."))
    if any(v["cycle"] for v in verdicts.values()):
        findings.append(_finding("RP007", "critical", "Dependency cycle in the restore chain",
                                 "Snapshots depend on each other in a loop; no restore order exists.",
                                 "Break the cycle and take a fresh full backup."))

    restorable = [s for s in snaps if verdicts[s.id]["restorable"]]
    latest = restorable[-1] if restorable else None
    newest = snaps[-1]

    # Headline restorability --------------------------------------------
    if latest is None:
        findings.append(_finding("RP001", "critical", "No restorable point exists",
                                 f"All {len(snaps)} snapshots are unrestorable. The newest, '{newest.id}', fails because: "
                                 + "; ".join(verdicts[newest.id]["reasons"][:3]),
                                 "Take a fresh full backup now and verify a restore from it before anything else."))
    else:
        age_h = (as_of - latest.taken_at).total_seconds() / 3600.0
        if age_h > targets["rpo_hours"]:
            findings.append(_finding("RP002", "critical", "Newest restorable point breaches the RPO",
                                     f"Latest restorable is '{latest.id}' from {_iso(latest.taken_at)} "
                                     f"({age_h:.1f}h old); RPO target is {targets['rpo_hours']:g}h. "
                                     f"A disaster now loses {age_h:.1f}h of data.",
                                     "Fix whatever broke the newer points, or back up more often."))
        if newest.id != latest.id:
            findings.append(_finding("RP006", "critical", "Newest backups cannot restore (broken chain)",
                                     f"'{newest.id}' ({_iso(newest.taken_at)}) is unrestorable: "
                                     + "; ".join(verdicts[newest.id]["reasons"][:3])
                                     + f". Root cause snapshot(s): {', '.join(verdicts[newest.id]['root_causes'])}.",
                                     "Repair/replace the root-cause set, then take a fresh full to restart the chain."))
        # Historical RPO gaps
        gaps = []
        for prev, cur in zip(restorable, restorable[1:]):
            gap_h = (cur.taken_at - prev.taken_at).total_seconds() / 3600.0
            if gap_h > targets["rpo_hours"]:
                gaps.append((prev.id, cur.id, gap_h))
        if gaps:
            worst = max(gaps, key=lambda g: g[2])
            findings.append(_finding("RP003", "high", f"{len(gaps)} historical gap(s) exceed the RPO",
                                     f"Worst: {worst[2]:.1f}h between restorable '{worst[0]}' and '{worst[1]}' "
                                     f"(RPO {targets['rpo_hours']:g}h). A disaster inside a gap loses that much data.",
                                     "Alert on restorable-point age, not on backup-job success."))
        # Chain length + restore time
        lv = verdicts[latest.id]
        if len(lv["chain"]) > targets["max_chain_length"]:
            findings.append(_finding("RP004", "high", f"Restore chain is {len(lv['chain'])} sets long",
                                     f"Restoring '{latest.id}' needs {len(lv['chain'])} sets applied in order "
                                     f"(limit {targets['max_chain_length']:g}). Every extra set is another chance to fail mid-restore.",
                                     "Take full/synthetic-full backups more often to cap chain length."))
        restore_h = lv["restore_seconds"] / 3600.0
        if restore_h > targets["rto_hours"]:
            findings.append(_finding("RP005", "critical", "Estimated restore time breaches the RTO",
                                     f"Restoring '{latest.id}' moves {lv['restore_gb']:g} GB through a "
                                     f"{len(lv['chain'])}-set chain: ~{restore_h:.1f}h vs RTO {targets['rto_hours']:g}h.",
                                     "Shorten the chain (synthetic fulls), keep a fast local replica, or raise restore throughput."))
        if not lv["clean"]:
            findings.append(_finding("RP016", "high", "Newest restorable point is not application-consistent",
                                     "The chain restores bytes, but at least one set was captured mid-transaction; the application may not start cleanly.",
                                     "Use application-aware snapshots (quiesce / VSS / DB backup mode)."))

    # 3-2-1-1-0 on the newest restorable point ---------------------------
    rule = {"copies": 0, "media": 0, "offsite": False, "immutable_or_offline": False,
            "verified_zero_errors": False}
    if latest is not None:
        reps = [r for r in latest.replicas if r.ok]
        rule = {
            "copies": len(reps) + 1,  # + the live production copy
            "media": len({r.media for r in reps} | {"live"}),
            "offsite": any(r.offsite for r in reps),
            "immutable_or_offline": any(r.immutable or r.offline for r in reps),
            "verified_zero_errors": bool(
                latest.checksum_status == "ok" and latest.verified_at
                and (as_of - latest.verified_at).days <= targets["verify_interval_days"]),
        }
        if rule["copies"] < 3 or rule["media"] < 2:
            findings.append(_finding("RP010", "high", "3-2-1 rule not met",
                                     f"Newest restorable point has {rule['copies']} copies (incl. live) on "
                                     f"{rule['media']} media type(s); the rule wants 3 copies on 2 media.",
                                     "Add a second backup copy on different storage."))
        if not rule["offsite"]:
            findings.append(_finding("RP009", "high", "No offsite copy of the newest restorable point",
                                     "Fire, flood, theft, or a site-level outage takes production and every backup together.",
                                     "Replicate at least one copy offsite (different building/region/account)."))
        if not rule["immutable_or_offline"]:
            findings.append(_finding("RP008", "critical", "No immutable or offline copy",
                                     "Every copy of the newest restorable point is online and mutable, so ransomware or a compromised admin account can delete/encrypt all of them.",
                                     "Add an immutable (object-lock) or air-gapped copy with separate credentials."))

    # Verification / checksum / restore-test freshness -------------------
    unverified = [s for s in restorable if s.checksum_status != "ok"]
    if unverified:
        findings.append(_finding("RP012", "medium", f"{len(unverified)} restorable point(s) have unverified checksums",
                                 "Silent corruption (bit rot) is only discovered at restore time unless checksums are verified on a schedule. "
                                 f"Newest unverified: '{unverified[-1].id}'.",
                                 "Run scheduled checksum verification (scrub) over every chain you rely on."))
    corrupt = [s for s in snaps if s.checksum_bad]
    if corrupt:
        findings.append(_finding("RP012", "critical", f"{len(corrupt)} snapshot(s) are known-corrupt",
                                 "Corrupt sets: " + ", ".join(s.id for s in corrupt[:5])
                                 + ". Everything depending on them is unrestorable.",
                                 "Replace corrupt sets and start a fresh chain; investigate the storage."))
    if latest is not None:
        if latest.verified_at is None:
            findings.append(_finding("RP011", "high", "Newest restorable point was never verified",
                                     "A backup that has never been verified is a hypothesis, not a protection (the '0' in 3-2-1-1-0).",
                                     "Verify checksums and log the result for every backup."))
        elif (as_of - latest.verified_at).days > targets["verify_interval_days"]:
            findings.append(_finding("RP011", "medium", "Verification is stale",
                                     f"Last verified {_iso(latest.verified_at)} "
                                     f"({(as_of - latest.verified_at).days}d ago, interval {targets['verify_interval_days']:g}d).",
                                     "Verify on a schedule shorter than your retention window."))
        tested = [s.restore_tested_at for s in snaps if s.restore_tested_at]
        if not tested:
            findings.append(_finding("RP022", "high", "No restore has ever been tested",
                                     "Backup jobs reporting success says nothing about whether a restore works end-to-end (keys, versions, dependencies, order).",
                                     "Run a timed restore drill into an isolated environment and record it."))
        elif (as_of - max(tested)).days > targets["restore_test_interval_days"]:
            findings.append(_finding("RP022", "medium", "Restore drill is overdue",
                                     f"Last recorded restore test {_iso(max(tested))} "
                                     f"({(as_of - max(tested)).days}d ago, interval {targets['restore_test_interval_days']:g}d).",
                                     "Drill quarterly and after any infrastructure change."))

    # Encryption / keys ---------------------------------------------------
    keyless = [s for s in snaps if s.encrypted and not s.key_available]
    if keyless:
        findings.append(_finding("RP013", "critical", f"{len(keyless)} encrypted snapshot(s) have no available key",
                                 "Encrypted backups without their key are indistinguishable from random bytes: "
                                 + ", ".join(s.id for s in keyless[:5]) + ".",
                                 "Escrow keys separately from the backups and test decryption in drills."))
    plain_offsite = [s for s in snaps if not s.encrypted
                     and any(r.offsite and r.ok for r in s.replicas)]
    if plain_offsite:
        findings.append(_finding("RP013", "high", "Unencrypted backups stored offsite",
                                 f"{len(plain_offsite)} snapshot(s) leave the site unencrypted; a leaked copy is a full data breach.",
                                 "Encrypt before replication; keep keys in a separate domain."))

    # Retention -----------------------------------------------------------
    if restorable:
        oldest_age_d = (as_of - restorable[0].taken_at).total_seconds() / 86400.0
        if oldest_age_d < targets["retention_days"]:
            findings.append(_finding("RP015", "high", "Retention is shorter than the target",
                                     f"Oldest restorable point is {oldest_age_d:.0f}d old; target retention is "
                                     f"{targets['retention_days']:g}d. Ransomware dwell time is often weeks — "
                                     "short retention means every surviving copy may already be poisoned.",
                                     "Keep daily/weekly/monthly tiers; make the immutable copy cover the dwell window."))
        expiring = [s for s in restorable if s.retention_until
                    and as_of <= s.retention_until <= as_of + timedelta(days=7)]
        if expiring and latest is not None and expiring[-1].id == latest.id:
            findings.append(_finding("RP015", "medium", "Newest restorable point expires within 7 days",
                                     f"'{latest.id}' retention ends {_iso(latest.retention_until)} with nothing newer restorable behind it.",
                                     "Fix the backup pipeline before retention deletes your last good point."))

    # Size anomalies --------------------------------------------------------
    fulls = [s for s in snaps if s.type in _STANDALONE]
    if fulls:
        biggest_full = max(s.size_gb for s in fulls)
        fat_inc = [s for s in snaps if s.type == "incremental" and s.size_gb > biggest_full > 0]
        if fat_inc:
            findings.append(_finding("RP020", "medium", "Incremental larger than the full backup",
                                     f"'{fat_inc[-1].id}' is {fat_inc[-1].size_gb:g} GB vs largest full {biggest_full:g} GB — "
                                     "usually a sign the incremental silently became a full, or scope exploded.",
                                     "Check change-rate and backup scope; re-baseline with a fresh full."))
    diffs = [s for s in snaps if s.type == "differential"]
    for prev, cur in zip(diffs, diffs[1:]):
        if prev.parent == cur.parent and cur.size_gb < prev.size_gb * 0.5:
            findings.append(_finding("RP020", "medium", f"Differential '{cur.id}' shrank unexpectedly",
                                     "A differential against the same full should grow through the cycle; a sharp shrink suggests missed scope.",
                                     "Verify backup scope includes everything it did before."))
            break

    # Scenarios -------------------------------------------------------------
    scenarios = [
        _scenario(manifest, as_of, "site_loss",
                  f"Primary site '{manifest.primary_location}' is gone; only offsite replicas survive",
                  replica_filter=lambda r: r.offsite),
        _scenario(manifest, as_of, "ransomware",
                  "Ransomware deletes/encrypts every online mutable copy; only immutable/offline replicas survive",
                  replica_filter=lambda r: r.immutable or r.offline),
        _scenario(manifest, as_of, "unverified_is_corrupt",
                  "Every snapshot whose checksum was never verified turns out corrupt",
                  corrupt_unverified=True),
    ]
    domains = sorted({r.credential_domain for s in snaps for r in s.replicas})
    if domains:
        worst = None
        for domain in domains:
            sc = _scenario(manifest, as_of, f"credential:{domain}",
                           f"Credential domain '{domain}' is compromised and its copies are deleted",
                           replica_filter=lambda r, d=domain: r.credential_domain != d)
            key = (sc["data_loss_hours"] is None, sc["data_loss_hours"] or 0)
            if worst is None or key > worst[0]:
                worst = (key, sc)
        scenarios.append(worst[1])
    impact = _spof_impact(manifest, verdicts)
    if impact:
        worst_id = max(impact, key=lambda k: impact[k])
        scenarios.append(_scenario(
            manifest, as_of, f"lose:{worst_id}",
            f"Single snapshot '{worst_id}' is lost (it anchors {impact[worst_id]} restore point(s))",
            removed_ids=frozenset({worst_id})))
        if latest is not None and impact[worst_id] >= max(7, len(restorable) // 2) \
                and verdicts[latest.id]["chain"] and \
                any(e["id"] == worst_id for e in verdicts[latest.id]["chain"]):
            findings.append(_finding("RP017", "high", f"'{worst_id}' is a single point of failure",
                                     f"Losing this one set destroys {impact[worst_id]} restore point(s), including the newest. "
                                     "Long incremental chains concentrate all risk in their oldest link.",
                                     "Cap chain length with synthetic fulls and replicate the base full immutably."))
    for sc in scenarios:
        if sc["name"] == "site_loss" and not sc["within_rpo"]:
            findings.append(_finding("RP018", "critical", "Site loss breaches the RPO",
                                     f"After losing the primary site, newest restorable is "
                                     f"{sc['latest_restorable'] or 'nothing'}"
                                     + (f" ({sc['data_loss_hours']:g}h of data loss)" if sc["data_loss_hours"] is not None else "")
                                     + f"; RPO is {targets['rpo_hours']:g}h.",
                                     "Replicate offsite at least as often as the RPO."))
        if sc["name"] == "ransomware" and not sc["within_rpo"]:
            findings.append(_finding("RP014", "critical", "Ransomware scenario breaches the RPO",
                                     f"If every online mutable copy is deleted, newest restorable is "
                                     f"{sc['latest_restorable'] or 'nothing'}"
                                     + (f" ({sc['data_loss_hours']:g}h of data loss)" if sc["data_loss_hours"] is not None else "")
                                     + ". Attackers target backups first and dwell for weeks.",
                                     "Immutable/offline copy, separate backup credentials, retention beyond dwell time."))
    if latest is not None:
        rep_domains = {r.credential_domain for r in latest.replicas if r.ok}
        if len(rep_domains) == 1 and len(latest.replicas) > 1:
            findings.append(_finding("RP014", "high", "All copies share one credential domain",
                                     f"Every replica of '{latest.id}' is deletable with the same credentials ('{next(iter(rep_domains))}'); "
                                     "3-2-1 on paper, one blast radius in practice.",
                                     "Separate backup admin accounts (MFA), not domain-joined, not production credentials."))

    # What-if fixes ---------------------------------------------------------
    what_if = []
    if latest is not None:
        lv = verdicts[latest.id]
        full_size = max([s.size_gb for s in fulls], default=lv["restore_gb"])
        best_mbps = max([r.restore_mbps or 0 for r in latest.replicas] +
                        [targets["throughput_mbps"]])
        synth_h = (full_size * 1024.0 / best_mbps
                   + targets["overhead_minutes_per_set"] * 60.0) / 3600.0
        what_if.append({"fix": "Take a synthetic full now",
                        "chain_length": 1,
                        "restore_hours": round(synth_h, 2),
                        "note": f"chain {len(lv['chain'])} -> 1 set, restore "
                                f"{lv['restore_seconds']/3600.0:.1f}h -> {synth_h:.1f}h"})
        what_if.append({"fix": "Double restore throughput",
                        "chain_length": len(lv["chain"]),
                        "restore_hours": round(lv["restore_seconds"] / 7200.0, 2),
                        "note": "faster local replica / parallel restore streams"})
        age_h = (as_of - latest.taken_at).total_seconds() / 3600.0
        what_if.append({"fix": "Add an immutable offsite copy of every backup",
                        "chain_length": len(lv["chain"]),
                        "restore_hours": round(lv["restore_seconds"] / 3600.0, 2),
                        "note": f"ransomware + site-loss scenarios then keep '{latest.id}' "
                                f"({age_h:.1f}h data loss) instead of falling back further"})
        what_if.append({"fix": "Verify checksums + drill a restore",
                        "chain_length": len(lv["chain"]),
                        "restore_hours": round(lv["restore_seconds"] / 3600.0, 2),
                        "note": "turns assumed-restorable into proven-restorable (the 0 in 3-2-1-1-0)"})

    # Score / verdict ---------------------------------------------------------
    findings.sort(key=lambda f: (SEVERITIES.index(f["severity"]), f["code"]))
    score = 100
    for i, f in enumerate(findings):
        score -= _PENALTY[f["severity"]] if i < 6 else _PENALTY[f["severity"]] // 2
    score = max(0, score)
    grade = ("A" if score >= 90 else "B" if score >= 75 else "C" if score >= 60
             else "D" if score >= 40 else "F")
    if any(f["severity"] == "critical" for f in findings) or score < 50:
        verdict = "BLOCK"
    elif findings or score < 85:
        verdict = "REVIEW"
    else:
        verdict = "PASS"

    points = []
    for s in snaps:
        v = verdicts[s.id]
        points.append({
            "id": s.id, "type": s.type, "taken_at": _iso(s.taken_at),
            "size_gb": s.size_gb, "restorable": v["restorable"], "clean": v["clean"],
            "chain_length": len(v["chain"]),
            "restore_hours": round(v["restore_seconds"] / 3600.0, 2) if v["restore_seconds"] else None,
            "reasons": v["reasons"], "root_causes": v["root_causes"],
            "spof_impact": impact.get(s.id, 0),
            "replicas": len(s.replicas),
        })

    return {
        "system": manifest.system,
        "as_of": _iso(as_of),
        "targets": {k: targets[k] for k in
                    ("rpo_hours", "rto_hours", "retention_days", "max_chain_length")},
        "score": score, "grade": grade, "verdict": verdict,
        "snapshots": len(snaps),
        "restorable_points": len(restorable),
        "latest_restorable": latest.id if latest else None,
        "latest_restorable_at": _iso(latest.taken_at) if latest else None,
        "data_loss_hours": (round((as_of - latest.taken_at).total_seconds() / 3600.0, 2)
                            if latest else None),
        "latest_chain": verdicts[latest.id]["chain"] if latest else [],
        "latest_restore_hours": (round(verdicts[latest.id]["restore_seconds"] / 3600.0, 2)
                                 if latest else None),
        "rule_3_2_1_1_0": rule,
        "scenarios": scenarios,
        "what_if": what_if,
        "findings": findings,
        "points": points,
    }


# --------------------------------------------------------------------------
# Presets (also shipped as examples/*.json)
# --------------------------------------------------------------------------

def _preset_good():
    reps = [
        {"location": "nas-local", "media": "disk", "credential_domain": "backup-admin",
         "restore_mbps": 400},
        {"location": "s3-offsite", "media": "object", "offsite": True, "immutable": True,
         "credential_domain": "cloud-lock", "restore_mbps": 150},
        {"location": "tape-vault", "media": "tape", "offsite": True, "offline": True,
         "credential_domain": "tape", "restore_mbps": 80},
    ]
    snaps = []
    base = datetime(2026, 11, 22, 2, 0, tzinfo=timezone.utc)
    for week in range(5):
        day = base + timedelta(days=7 * week)
        snaps.append({"id": f"full-{day:%Y%m%d}", "type": "synthetic" if week else "full",
                      "taken_at": _iso(day), "size_gb": 200, "status": "ok",
                      "checksum_status": "ok", "encrypted": True, "key_available": True,
                      "app_consistent": True, "verified_at": _iso(day + timedelta(hours=3)),
                      "restore_tested_at": "2026-12-15T10:00:00Z",
                      "retention_until": _iso(day + timedelta(days=90)),
                      "replicas": copy.deepcopy(reps)})
        if True:
            for d in range(1, 6 if week == 4 else 7):
                when = day + timedelta(days=d)
                snaps.append({"id": f"inc-{when:%Y%m%d}", "type": "incremental",
                              "parent": snaps[-1]["id"], "taken_at": _iso(when),
                              "size_gb": 4, "status": "ok", "checksum_status": "ok",
                              "encrypted": True, "key_available": True,
                              "app_consistent": True,
                              "verified_at": _iso(when + timedelta(hours=2)),
                              "restore_tested_at": "2026-12-15T10:00:00Z",
                              "retention_until": _iso(when + timedelta(days=90)),
                              "replicas": copy.deepcopy(reps)})
    return {"system": "orders-db", "as_of": "2026-12-26T02:00:00Z",
            "primary_location": "nas-local",
            "targets": {"rpo_hours": 24, "rto_hours": 4, "retention_days": 30,
                        "max_chain_length": 14},
            "snapshots": snaps}


def _preset_bad():
    snaps = [{"id": "full-20261127", "type": "full", "taken_at": "2026-11-27T02:00:00Z",
              "size_gb": 500, "status": "ok", "checksum_status": "unknown",
              "encrypted": False, "app_consistent": False,
              "replicas": [{"location": "nas-local", "media": "disk",
                            "credential_domain": "domain-admin", "restore_mbps": 60}]}]
    day = datetime(2026, 11, 28, 2, 0, tzinfo=timezone.utc)
    for i in range(29):
        when = day + timedelta(days=i)
        snaps.append({"id": f"inc-{when:%Y%m%d}", "type": "incremental",
                      "parent": snaps[-1]["id"], "taken_at": _iso(when),
                      "size_gb": 25, "status": "ok",
                      "checksum_status": "corrupt" if when.day == 20 and when.month == 12 else "unknown",
                      "encrypted": False, "app_consistent": False,
                      "replicas": [{"location": "nas-local", "media": "disk",
                                    "credential_domain": "domain-admin",
                                    "restore_mbps": 60}]})
    return {"system": "orders-db", "as_of": "2026-12-27T02:00:00Z",
            "primary_location": "nas-local",
            "targets": {"rpo_hours": 24, "rto_hours": 4, "retention_days": 30,
                        "max_chain_length": 14},
            "snapshots": snaps}


PRESETS = {"good": _preset_good, "bad": _preset_bad}
