"""Renderers: table, Markdown, JSON, and a self-contained HTML report."""
from __future__ import annotations

import html
import json


def to_json(result):
    return json.dumps(result, indent=2, sort_keys=True)


def _headline(r):
    if r["latest_restorable"]:
        return (f"newest restorable {r['latest_restorable']} "
                f"({r['latest_restorable_at']}, {r['data_loss_hours']:g}h data loss, "
                f"~{r['latest_restore_hours']:g}h to restore, "
                f"{len(r['latest_chain'])}-set chain)")
    return "NO restorable point"


def to_table(r):
    lines = [
        f"Restore Point Lab — {r['system']} (as of {r['as_of']})",
        f"Verdict: {r['verdict']}   Score: {r['score']}/100 ({r['grade']})",
        f"Snapshots: {r['snapshots']}   Restorable points: {r['restorable_points']}",
        f"Headline: {_headline(r)}",
        f"Targets: RPO {r['targets']['rpo_hours']:g}h · RTO {r['targets']['rto_hours']:g}h · "
        f"retention {r['targets']['retention_days']:g}d · max chain {r['targets']['max_chain_length']:g}",
        "",
        "Disaster scenarios (newest restorable after the loss):",
    ]
    for sc in r["scenarios"]:
        loss = f"{sc['data_loss_hours']:g}h data loss" if sc["data_loss_hours"] is not None else "nothing restorable"
        mark = "OK " if sc["within_rpo"] else "RPO BREACH"
        lines.append(f"  [{mark}] {sc['name']}: {sc['latest_restorable'] or '—'} ({loss})")
    rule = r["rule_3_2_1_1_0"]
    lines += ["",
              f"3-2-1-1-0: {rule['copies']} copies · {rule['media']} media · "
              f"offsite={'yes' if rule['offsite'] else 'NO'} · "
              f"immutable/offline={'yes' if rule['immutable_or_offline'] else 'NO'} · "
              f"verified={'yes' if rule['verified_zero_errors'] else 'NO'}",
              ""]
    if r["findings"]:
        lines.append(f"Findings ({len(r['findings'])}):")
        for f in r["findings"]:
            lines.append(f"  [{f['severity'].upper()}] {f['code']} {f['title']}")
            lines.append(f"      {f['detail']}")
            lines.append(f"      Fix: {f['fix']}")
    else:
        lines.append("Findings: none. This backup can actually restore.")
    if r["what_if"]:
        lines += ["", "What-if fixes:"]
        for w in r["what_if"]:
            lines.append(f"  - {w['fix']}: chain {w['chain_length']}, "
                         f"restore ~{w['restore_hours']:g}h — {w['note']}")
    return "\n".join(lines)


def to_markdown(r):
    lines = [f"# Restore Point Lab — {r['system']}", "",
             f"**Verdict: {r['verdict']} · Score {r['score']}/100 ({r['grade']})** · "
             f"as of {r['as_of']}", "",
             f"Headline: {_headline(r)}", "",
             "## Disaster scenarios", "",
             "| Scenario | Newest restorable | Data loss | Within RPO |",
             "|---|---|---|---|"]
    for sc in r["scenarios"]:
        loss = f"{sc['data_loss_hours']:g}h" if sc["data_loss_hours"] is not None else "everything"
        lines.append(f"| {sc['name']} | {sc['latest_restorable'] or '—'} | {loss} | "
                     f"{'yes' if sc['within_rpo'] else '**NO**'} |")
    lines += ["", "## Findings", ""]
    if not r["findings"]:
        lines.append("None. This backup can actually restore.")
    for f in r["findings"]:
        lines += [f"### [{f['severity'].upper()}] {f['code']} {f['title']}", "",
                  f["detail"], "", f"**Fix:** {f['fix']}", ""]
    if r["what_if"]:
        lines += ["## What-if fixes", ""]
        for w in r["what_if"]:
            lines.append(f"- **{w['fix']}**: chain {w['chain_length']}, "
                         f"restore ~{w['restore_hours']:g}h — {w['note']}")
    return "\n".join(lines) + "\n"


def to_html(r):
    esc = html.escape
    points = r["points"]
    # Timeline: one bar per snapshot, green restorable / red broken.
    width, height = 880, 180
    bars = []
    if points:
        slot = width / max(len(points), 1)
        for i, p in enumerate(points):
            color = "#2e7d32" if p["restorable"] else "#c62828"
            h = 40 + min(p["chain_length"], 30) * 4
            bars.append(
                f'<rect x="{i*slot+1:.1f}" y="{height-h}" width="{max(slot-2,1):.1f}" '
                f'height="{h}" fill="{color}"><title>{esc(p["id"])} '
                f'{"restorable" if p["restorable"] else "UNRESTORABLE"} '
                f'chain={p["chain_length"]}</title></rect>')
    scenario_rows = "".join(
        f"<tr><td>{esc(sc['name'])}</td><td>{esc(sc['description'])}</td>"
        f"<td>{esc(sc['latest_restorable'] or '—')}</td>"
        f"<td>{('%.1fh' % sc['data_loss_hours']) if sc['data_loss_hours'] is not None else 'everything'}</td>"
        f"<td>{'yes' if sc['within_rpo'] else '<b>NO</b>'}</td></tr>"
        for sc in r["scenarios"])
    finding_rows = "".join(
        f"<tr><td>{esc(f['severity'].upper())}</td><td>{esc(f['code'])}</td>"
        f"<td><b>{esc(f['title'])}</b><br>{esc(f['detail'])}<br><i>Fix: {esc(f['fix'])}</i></td></tr>"
        for f in r["findings"]) or '<tr><td colspan="3">None.</td></tr>'
    verdict_color = {"PASS": "#2e7d32", "REVIEW": "#ef6c00", "BLOCK": "#c62828"}[r["verdict"]]
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<title>Restore Point Lab — {esc(r['system'])}</title>
<style>body{{font-family:system-ui,sans-serif;margin:2rem;color:#212121}}
table{{border-collapse:collapse;margin:1rem 0}}td,th{{border:1px solid #bdbdbd;padding:.4rem .6rem;text-align:left;vertical-align:top}}
.verdict{{color:{verdict_color};font-weight:700;font-size:1.4rem}}</style></head>
<body><h1>Restore Point Lab — {esc(r['system'])}</h1>
<p class="verdict">{esc(r['verdict'])} · {r['score']}/100 ({esc(r['grade'])})</p>
<p>As of {esc(r['as_of'])} · {esc(_headline(r))}</p>
<h2>Restore points (bar height = chain length)</h2>
<svg width="{width}" height="{height}" role="img">{''.join(bars)}</svg>
<h2>Disaster scenarios</h2>
<table><tr><th>Scenario</th><th>Loss</th><th>Newest restorable</th><th>Data loss</th><th>Within RPO</th></tr>
{scenario_rows}</table>
<h2>Findings</h2>
<table><tr><th>Severity</th><th>Code</th><th>Finding</th></tr>{finding_rows}</table>
</body></html>
"""
