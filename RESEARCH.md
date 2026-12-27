# Research — why Restore Point Lab exists

## The real problem

Backup monitoring reports on *jobs*. Recovery fails on *chains, copies,
credentials, keys, and time* — none of which a green job status measures.

- Industry surveys consistently put restore failure around **one in three**:
  roughly 30–40% of attempted restores discover the backup is incomplete,
  corrupt, or missing critical data, usually during the real incident.
  https://www.sequentur.com/how-to-test-your-business-backup-and-why-most-companies-never-do/
  https://www.lionscripts.com/blog/test-backup-restores-before-disaster
- Veeam's Data Protection Trends Report 2024 (via summary): **76%** of
  organisations had a gap between backup policy and actual recovery
  capability; **97%** of ransomware attacks target backup repositories.
  https://britecity.com/articles/why-backups-fail-without-recovery-testing
- Sophos 2026 State of Ransomware (via summary): backups targeted in **96%**
  of attacks, compromised **76%** of the time; even with intact backups,
  recovery of encrypted data succeeds only **66%** of the time.
  https://www.xen.com.tr/en/blog/backup-restore-testing-guide-sme/

## The mechanisms the tool models

1. **Chain fragility.** An incremental restore needs the full plus *every*
   incremental since, in order; one missing/corrupt set breaks every point
   after it. A differential needs only full + latest differential; a
   synthetic full stands alone. Scheme choice is a restore-side dependency
   count, not a backup-side convenience.
   https://itmockexams.com/courses/server-plus/3-3a-backup-types-media
   https://sit-compendium.philix.dev/course/CSC352/09-availability/backup-rpo-rto/
   https://runbook.academy/courses/backup-dr/lessons/backup-dr-iii-03-full-differential-incremental/
2. **RPO is about restorable points, RTO is about chain bytes.** RPO = data
   loss measured back from the incident to the last *good* copy; RTO =
   downtime measured forward. A long chain can satisfy the backup schedule
   while breaching both.
3. **3-2-1-1-0.** Three copies, two media, one offsite, one immutable or
   offline, zero errors on verification. The extra "1" exists because
   ransomware deletes backups first; the "0" exists because an unverified
   backup is a hypothesis. CISA guidance: offline, encrypted, immutable,
   and test restores (including rolling back at least seven days, because
   dwell time poisons recent copies).
   https://beancount.io/blog/2026/09/24/3-2-1-backup-rule-small-business-ransomware-restore-tests-guide
   https://vitisecurity.com/3-2-1-backup-rule-immutable/
   https://redbison.dev/blog/3-2-1-backup-rule-ransomware
4. **One blast radius in practice.** If the backup server mounts the NAS and
   the cloud bucket accepts deletes from the same key, three copies are one
   copy. Separate credential domains are part of the design, not paperwork.
5. **Silent corruption + missing dependencies.** Bit rot, locked files,
   mid-transaction captures, forgotten encryption keys, and version drift
   all produce backups that exist and restores that don't.

## The gap

Backup products verify their own jobs inside their own catalogue. Hosted DR
platforms test real restores but are heavyweight and vendor-bound. Nothing
free/offline takes a vendor-neutral manifest and, in CI, computes transitive
restorability, RPO/RTO against targets, disaster-scenario fallbacks, and
single-point-of-failure impact — before the disaster does it for you.

## Design choices

- Deterministic, zero-dependency, offline; never touches a backup.
- Root-cause attribution: a broken point names the ancestor that killed it.
- Scenarios re-evaluated on the same graph, not hand-waved.
- What-if fixes quantified (synthetic full, immutable offsite, verify,
  throughput) so the cheapest real improvement is obvious.
- Unknown manifest fields ignored and never echoed (secret-leak safety).
