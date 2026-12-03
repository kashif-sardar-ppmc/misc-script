"""Turn two device snapshots into the data the dashboard / sync pages show.

Pure functions, no device or database access. Used by the local UI
(user_sync.service) and by the Synergy "Device Config" page, which reads the
snapshot from the database instead of from the devices.
"""
from user_sync.planner import build_plan
from user_sync.report import ISSUE_TITLES, _device_drift
from user_sync.snapshot import employee_sort_key

ISSUE_HELP = {
    "identity_conflict": "The two devices have different people under the same ID. Give one of them a new ID "
                         "in the device web page. Nothing is copied for this ID until then.",
    "duplicate_id": "A device returned the same ID twice. Check the device's people list.",
    "admin_skipped": "Device administrators are not copied automatically. Turn on 'Include device "
                     "administrators' on the Sync tab if they should be admins on the other floor too.",
    "non_normal_user_skipped": "Visitor / blacklist users are never copied by default.",
    "attribute_difference": "Same person on both devices but a setting differs. Shown for information; "
                            "nothing is changed.",
    "fingerprint_count_difference": "Both devices have fingerprints but a different number. Existing "
                                    "fingerprints are never replaced; enrol extra fingers on the device if needed.",
    "face_not_in_library": "The device reports a face but did not return the picture.",
    "not_in_employee_db": "This ID is on a device but not in Synergy (employee.attendance_id), so its punches "
                          "are not imported into attendance. Add the ID in Synergy or ignore it (e.g. interns).",
}

BLOCKING_STATUS = {"identity_conflict": "conflict", "duplicate_id": "conflict",
                   "admin_skipped": "skipped", "non_normal_user_skipped": "skipped"}


def display_name(label):
    return label.replace("_", " ").title()


def friendly(text, labels):
    """Turn CLI wording into UI wording: device labels -> names, drop command-line hints."""
    text = text.replace(" (use --include-admins)", "").replace("; use --include-admins", "")
    for label in labels:
        text = text.replace(label, display_name(label))
    return text


def plan_for(snapshots, include_admins=False, known_ids=None):
    a, b = snapshots
    return build_plan(a, b, include_admins=include_admins, known_employee_ids=known_ids)


def build_state(snapshots, *, include_admins=False, known_ids=None, snapshot_name=None, job=None, db=False):
    if not snapshots:
        return {"has_data": False, "job": job, "include_admins": include_admins}

    plan = plan_for(snapshots, include_admins, known_ids)
    labels = plan.devices
    devices = []
    for s in snapshots:
        drift = _device_drift(s)
        info = s.device_info or {}
        devices.append({
            "label": s.label, "name": display_name(s.label), "host": s.host,
            "model": info.get("model"),
            "firmware": f"{info.get('firmwareVersion') or ''} {info.get('firmwareReleasedDate') or ''}".strip(),
            "serial": info.get("serialNumber"),
            "users": len(s.users),
            "faces": sum(1 for e in s.users if s.has_face(e)),
            "fingerprints": sum(1 for e in s.users if s.fingerprint_count(e) > 0),
            "clock_drift": drift, "clock_ok": drift is None or abs(drift) <= 120,
            "taken_at": s.taken_at,
        })

    ops_by_emp = {}
    for op in plan.operations:
        ops_by_emp.setdefault(op.employee_no, []).append(op)
    issues_by_emp = {}
    for issue in plan.issues:
        issues_by_emp.setdefault(issue.employee_no, []).append(issue)
    snap_by_label = {s.label: s for s in snapshots}

    employees = []
    for eid in sorted(plan.all_ids, key=employee_sort_key):
        ops = ops_by_emp.get(eid, [])
        issues = issues_by_emp.get(eid, [])
        status = "in_sync"
        for issue in issues:
            if issue.kind in BLOCKING_STATUS:
                status = BLOCKING_STATUS[issue.kind]
                break
        else:
            if ops:
                status = "needs_sync"
            elif any(i.kind in ("attribute_difference", "fingerprint_count_difference", "face_not_in_library")
                     for i in issues):
                status = "attention"
        per_device = {}
        for label in labels:
            s = snap_by_label[label]
            u = s.user(eid)
            per_device[label] = {"exists": bool(u), "face": s.has_face(eid), "fp": s.fingerprint_count(eid),
                                 "admin": bool(u and u.get("localUIRight"))}
        employees.append({
            "id": eid, "name": plan.names.get(eid, ""), "status": status,
            "in_db": known_ids is None or eid in known_ids,
            "devices": per_device,
            "ops": [{"op": o.op, "text": o.describe(), "source": o.source, "destination": o.destination,
                     "fingerprints": o.fingerprint_count} for o in ops],
            "issues": [{"kind": i.kind, "detail": friendly(i.detail, labels), "blocking": i.blocking}
                       for i in issues],
        })

    issue_groups = []
    for kind, title in ISSUE_TITLES.items():
        items = plan.issues_of(kind)
        if items:
            issue_groups.append({"kind": kind, "title": friendly(title, labels), "help": ISSUE_HELP.get(kind, ""),
                                 "blocking": items[0].blocking,
                                 "items": [{"id": i.employee_no, "name": i.name, "detail": friendly(i.detail, labels)}
                                           for i in items]})

    a, b = labels
    attention_ids = {i.employee_no for i in plan.issues if i.kind != "not_in_employee_db"}
    return {
        "has_data": True,
        "include_admins": include_admins,
        "snapshot": {"file": snapshot_name, "taken_at": snapshots[0].taken_at},
        "devices": devices,
        "labels": list(labels),
        "names": {label: display_name(label) for label in labels},
        "summary": {
            "total_unique": len(plan.all_ids),
            "on_both": len(plan.on_both),
            "matching": len(plan.matching),
            "only": {a: len(plan.only_on[a]), b: len(plan.only_on[b])},
            "pending_ops": len(plan.operations),
            "pending_employees": len(ops_by_emp),
            "pending_by_source": {lab: len({o.employee_no for o in plan.operations if o.source == lab})
                                  for lab in labels},
            "attention": len(attention_ids),
            "conflicts": len(plan.issues_of("identity_conflict")) + len(plan.issues_of("duplicate_id")),
            "not_in_db": len(plan.issues_of("not_in_employee_db")),
        },
        "employees": employees,
        "issue_groups": issue_groups,
        "job": job,
        "db": db,
    }
