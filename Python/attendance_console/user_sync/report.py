"""Console and Markdown output for plans, sync results and reports."""
from collections import Counter
from datetime import datetime, timezone

from user_sync.snapshot import employee_sort_key

ISSUE_TITLES = {
    "identity_conflict": "Identity conflicts (same ID, different name) - manual review",
    "duplicate_id": "Duplicate IDs on a device - manual review",
    "admin_skipped": "Device administrators not copied (use --include-admins)",
    "non_normal_user_skipped": "Visitor / blacklist users not copied",
    "attribute_difference": "Profile attribute differences (reported only, nothing changed)",
    "fingerprint_count_difference": "Fingerprint count differences (both have fingerprints; not copied)",
    "face_not_in_library": "Face count set but no face model in library",
    "not_in_employee_db": "Device IDs not found in Synergy employee.attendance_id",
}


def _device_drift(snap):
    try:
        device = datetime.fromisoformat(snap.device_time)
        taken = datetime.fromisoformat(snap.taken_at)
        return int((device - taken).total_seconds())
    except Exception:
        return None


def device_lines(snapshots):
    lines = []
    for s in snapshots:
        fp_users = sum(1 for e in s.users if s.fingerprint_count(e) > 0)
        face_users = sum(1 for e in s.users if s.has_face(e))
        drift = _device_drift(s)
        drift_txt = "" if drift is None else f", clock {drift:+d}s vs this PC" + ("  <-- check NTP" if abs(drift) > 120 else "")
        info = s.device_info or {}
        lines.append(f"{s.label:<12} {s.host:<15} {info.get('model')} fw {info.get('firmwareVersion')} "
                     f"{info.get('firmwareReleasedDate')} | users {len(s.users)}, face {face_users}, "
                     f"fingerprint {fp_users}{drift_txt}")
    return lines


def print_plan(plan, snapshots, selected_ops, selected_ids=None, out=print):
    a, b = plan.devices
    out("")
    out("=" * 78)
    out(" DEVICES")
    out("=" * 78)
    for line in device_lines(snapshots):
        out(" " + line)
    out("")
    out(f" On both: {len(plan.on_both)} (fully matching: {len(plan.matching)})")
    out(f" Only on {a}: {len(plan.only_on[a])}   Only on {b}: {len(plan.only_on[b])}")
    counts = Counter(i.kind for i in plan.issues)
    if counts:
        out(" Issues: " + ", ".join(f"{k}={v}" for k, v in sorted(counts.items())))

    _print_ops(plan, selected_ops, out)

    shown_issues = [i for i in plan.issues if selected_ids is None or i.employee_no in selected_ids]
    if shown_issues:
        out("")
        out("=" * 78)
        out(" ISSUES" + ("" if selected_ids is None else " (selected IDs)"))
        out("=" * 78)
        for kind, title in ISSUE_TITLES.items():
            items = [i for i in shown_issues if i.kind == kind]
            if not items:
                continue
            out(f" {title}:")
            for i in items:
                out(f"   {i.employee_no:>7}  {i.name[:30]:<30} {i.detail}")
    out("")


def _print_ops(plan, ops, out):
    out("")
    out("=" * 78)
    out(f" PLANNED OPERATIONS ({len(ops)})")
    out("=" * 78)
    if not ops:
        out(" Nothing to do for the current selection.")
        return
    by_emp = {}
    for op in ops:
        by_emp.setdefault((op.employee_no, op.source, op.destination), []).append(op)
    for (eid, src, dst), items in sorted(by_emp.items(), key=lambda kv: employee_sort_key(kv[0][0])):
        actions = ", ".join(o.describe() for o in items)
        out(f" {eid:>7}  {items[0].name[:28]:<28} {src} -> {dst}: {actions}")
    employees = len({o.employee_no for o in ops})
    out(f" Total: {len(ops)} operation(s) for {employees} employee(s)")


def print_results(results, out=print):
    out("")
    out("=" * 78)
    out(" RESULTS")
    out("=" * 78)
    for r in results:
        op = r.operation
        if r.status == "success":
            state = "VERIFIED" if r.verified else "NOT VERIFIED"
            msg = r.verify_detail or ""
        else:
            state = r.status.upper()
            msg = r.error or ""
        out(f" {op.employee_no:>7} {op.source}->{op.destination} {op.describe():<26} {state:<13} {msg}")
    c = Counter("verified" if r.verified else r.status if r.status != "success" else "unverified" for r in results)
    out(f" Summary: {dict(c)}")


def markdown_report(plan, snapshots, *, results=None, history=None, history_note=None, api_requests=None,
                    snapshot_path=None):
    a, b = plan.devices
    now = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    L = [f"# Hikvision device synchronisation report", "", f"Generated: {now}  ",
         f"Snapshot: `{snapshot_path}`  " if snapshot_path else "",
         f"Device API requests this run: {api_requests}" if api_requests is not None else "", "",
         "## Devices", "", "```"] + device_lines(snapshots) + ["```", "", "## Summary", "",
         "| Item | Count |", "|---|---|",
         f"| Employees on {a} | {plan.totals[a]} |",
         f"| Employees on {b} | {plan.totals[b]} |",
         f"| Missing from {b} (only on {a}) | {len(plan.only_on[a])} |",
         f"| Missing from {a} (only on {b}) | {len(plan.only_on[b])} |",
         f"| On both devices | {len(plan.on_both)} |",
         f"| Fully matching records | {len(plan.matching)} |",
         f"| Identity conflicts | {len(plan.issues_of('identity_conflict'))} |",
         f"| Attribute differences | {len(plan.issues_of('attribute_difference'))} |",
         f"| Face enrolment differences (copyable) | {sum(1 for o in plan.operations if o.op == 'add_face' and o.employee_no in plan.on_both)} |",
         f"| Fingerprint differences (copyable) | {sum(1 for o in plan.operations if o.op == 'add_fingerprints' and o.employee_no in plan.on_both)} |",
         f"| Fingerprint count differences (manual) | {len(plan.issues_of('fingerprint_count_difference'))} |",
         f"| Pending operations | {len(plan.operations)} |", ""]

    for label, other in ((a, b), (b, a)):
        ids = plan.only_on[label]
        L += [f"## Missing from {other} ({len(ids)})", ""]
        if ids:
            snap = next(s for s in snapshots if s.label == label)
            L += ["| ID | Name | Face | Fingerprints | Note |", "|---|---|---|---|---|"]
            for eid in ids:
                note = "; ".join(i.kind for i in plan.issues if i.employee_no == eid)
                L.append(f"| {eid} | {plan.names.get(eid, '')} | {'yes' if snap.has_face(eid) else 'no'} | "
                         f"{snap.fingerprint_count(eid)} | {note} |")
        L.append("")

    bio = [o for o in plan.operations if o.employee_no in plan.on_both]
    L += [f"## Biometric differences on shared employees ({len(bio)} copyable)", ""]
    if bio:
        L += ["| ID | Name | Action |", "|---|---|---|"]
        L += [f"| {o.employee_no} | {o.name} | {o.describe()} {o.source} -> {o.destination} |" for o in bio]
    L.append("")

    for kind, title in ISSUE_TITLES.items():
        items = plan.issues_of(kind)
        if items:
            L += [f"## {title} ({len(items)})", "", "| ID | Name | Detail |", "|---|---|---|"]
            L += [f"| {i.employee_no} | {i.name} | {i.detail.replace('|', '/')} |" for i in items]
            L.append("")

    if results is not None:
        L += ["## Results of this run", "", "| ID | Direction | Operation | Status | Verification / error |",
              "|---|---|---|---|---|"]
        for r in results:
            op = r.operation
            status = ("verified" if r.verified else "not verified") if r.status == "success" else r.status
            L.append(f"| {op.employee_no} | {op.source} -> {op.destination} | {op.describe()} | {status} | "
                     f"{(r.verify_detail if r.status == 'success' else r.error) or ''} |")
        L.append("")

    L += ["## Synchronisation history (database)", ""]
    if history:
        ok = sum(1 for h in history if h["synchronization_status"] == "verified")
        bad = sum(1 for h in history if h["synchronization_status"] in ("failed", "verify_failed"))
        L += [f"Last {len(history)} logged operations: {ok} verified, {bad} failed.", "",
              "| When | Run | ID | Direction | Operation | Status | Error |", "|---|---|---|---|---|---|---|"]
        for h in history:
            L.append(f"| {h['created_at']:%Y-%m-%d %H:%M} | {h['run_id']} | {h['employee_id']} | "
                     f"{h['source_device']} -> {h['destination_device']} | {h['operation']} | "
                     f"{h['synchronization_status']} | {(h['error_message'] or '').replace('|', '/')[:120]} |")
    else:
        L.append(history_note or "No synchronisation history recorded yet.")
    L.append("")

    manual = [i for i in plan.issues if i.blocking or i.kind == "fingerprint_count_difference"]
    L += ["## Pending manual actions", ""]
    L += [f"- **{i.employee_no} {i.name}**: {i.detail}" for i in manual] or ["- None"]
    if results:
        L += [f"- **{r.operation.employee_no}** {r.operation.describe()} -> {r.operation.destination}: "
              f"{r.error or r.verify_detail}" for r in results if not r.verified]
    L += ["- After any transfer, confirm face/fingerprint authentication physically on the destination device.", ""]
    return "\n".join(x for x in L if x is not None)
