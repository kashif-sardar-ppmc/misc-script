"""Pure comparison logic: two snapshots in, a synchronisation plan out. No I/O."""
import json
from dataclasses import dataclass, field

from user_sync.snapshot import employee_sort_key

# Fields compared for employees present on both devices.
COMPARE_FIELDS = ("name", "userType", "gender", "Valid", "doorRight", "RightPlan",
                  "belongGroup", "localUIRight", "userVerifyMode")

OP_ORDER = {"create_user": 0, "add_face": 1, "add_fingerprints": 2}


@dataclass(frozen=True)
class Operation:
    employee_no: str
    name: str
    op: str                 # create_user | add_face | add_fingerprints
    source: str             # device label
    destination: str        # device label
    fingerprint_count: int = 0

    @property
    def biometric_type(self):
        return {"add_face": "face", "add_fingerprints": "fingerprint"}.get(self.op)

    def describe(self):
        if self.op == "create_user":
            return "create user profile"
        if self.op == "add_face":
            return "add face"
        return f"add {self.fingerprint_count} fingerprint(s)"


@dataclass(frozen=True)
class Issue:
    employee_no: str
    name: str
    kind: str
    detail: str
    blocking: bool          # True = this employee gets no operations until resolved


@dataclass
class Plan:
    devices: tuple
    totals: dict
    only_on: dict           # label -> [employee_no]  (present only on that device)
    on_both: list
    matching: list
    operations: list
    issues: list
    status: dict = field(default_factory=dict)   # (employee_no, label) -> status string
    names: dict = field(default_factory=dict)    # employee_no -> name

    @property
    def all_ids(self):
        return set(self.names)

    def blocking_issues(self, employee_no):
        return [i for i in self.issues if i.employee_no == employee_no and i.blocking]

    def select(self, employee_ids=None, source=None):
        ops = self.operations
        if employee_ids is not None:
            wanted = {str(e) for e in employee_ids}
            ops = [o for o in ops if o.employee_no in wanted]
        if source is not None:
            ops = [o for o in ops if o.source == source]
        return ops

    def issues_of(self, kind):
        return [i for i in self.issues if i.kind == kind]


def _norm(field_name, value):
    if value in (None, "", [], {}):          # "not set" and "empty" mean the same thing
        return None
    if field_name == "name":
        return " ".join(str(value or "").split()).casefold()
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, default=str)
    return value


def build_plan(a, b, *, include_admins=False, include_non_normal=False, known_employee_ids=None):
    devices = (a.label, b.label)
    ids = sorted(set(a.users) | set(b.users), key=employee_sort_key)
    plan = Plan(devices=devices,
                totals={a.label: len(a.users), b.label: len(b.users)},
                only_on={a.label: [], b.label: []}, on_both=[], matching=[], operations=[], issues=[])

    def name_of(eid):
        u = a.user(eid) or b.user(eid) or {}
        return u.get("name", "")

    duplicates = set(a.duplicates) | set(b.duplicates)

    for eid in ids:
        name = name_of(eid)
        plan.names[eid] = name
        ua, ub = a.user(eid), b.user(eid)

        if known_employee_ids is not None and eid not in known_employee_ids:
            plan.issues.append(Issue(eid, name, "not_in_employee_db",
                                     "ID not found in employee.attendance_id (Synergy)", False))

        if eid in duplicates:
            plan.issues.append(Issue(eid, name, "duplicate_id", "employee ID returned more than once by a device", True))
            for label in devices:
                plan.status[(eid, label)] = "conflict"
            continue

        if ua and not ub:
            plan.only_on[a.label].append(eid)
            _plan_copy(plan, a, b, eid, ua, include_admins, include_non_normal)
        elif ub and not ua:
            plan.only_on[b.label].append(eid)
            _plan_copy(plan, b, a, eid, ub, include_admins, include_non_normal)
        else:
            plan.on_both.append(eid)
            _plan_compare(plan, a, b, eid, ua, ub)

    plan.operations.sort(key=lambda o: (employee_sort_key(o.employee_no), o.destination, OP_ORDER[o.op]))
    return plan


def _plan_copy(plan, src, dst, eid, user, include_admins, include_non_normal):
    name = user.get("name", "")
    plan.status[(eid, src.label)] = "present"
    user_type = user.get("userType", "normal")
    if user_type != "normal" and not include_non_normal:
        plan.issues.append(Issue(eid, name, "non_normal_user_skipped",
                                 f"userType={user_type} on {src.label}; not copied by default", True))
        plan.status[(eid, dst.label)] = "skipped"
        return
    if user.get("localUIRight") and not include_admins:
        plan.issues.append(Issue(eid, name, "admin_skipped",
                                 f"device administrator (localUIRight) on {src.label}; use --include-admins", True))
        plan.status[(eid, dst.label)] = "skipped"
        return

    plan.status[(eid, dst.label)] = "missing"
    plan.operations.append(Operation(eid, name, "create_user", src.label, dst.label))
    if src.has_face(eid):
        plan.operations.append(Operation(eid, name, "add_face", src.label, dst.label))
    elif src.face_count(eid) > 0:
        plan.issues.append(Issue(eid, name, "face_not_in_library",
                                 f"numOfFace>0 on {src.label} but the device returned no face picture URL", False))
    fp = src.fingerprint_count(eid)
    if fp > 0:
        plan.operations.append(Operation(eid, name, "add_fingerprints", src.label, dst.label, fp))


def _plan_compare(plan, a, b, eid, ua, ub):
    name = ua.get("name", "")
    diffs = {f: (ua.get(f), ub.get(f)) for f in COMPARE_FIELDS if _norm(f, ua.get(f)) != _norm(f, ub.get(f))}

    if "name" in diffs:
        plan.issues.append(Issue(eid, name, "identity_conflict",
                                 f"same ID, different person? {a.label}='{ua.get('name')}' vs "
                                 f"{b.label}='{ub.get('name')}'. No biometrics will be copied.", True))
        plan.status[(eid, a.label)] = plan.status[(eid, b.label)] = "conflict"
        return

    if diffs:
        detail = "; ".join(f"{f}: {a.label}={va!r} {b.label}={vb!r}" for f, (va, vb) in diffs.items())
        plan.issues.append(Issue(eid, name, "attribute_difference", detail, False))

    ops_before = len(plan.operations)

    # Face: copy only to a device where the user has NO face at all (never replace).
    for src, dst in ((a, b), (b, a)):
        if src.has_face(eid) and dst.face_count(eid) == 0:
            plan.operations.append(Operation(eid, name, "add_face", src.label, dst.label))
            plan.status[(eid, dst.label)] = "needs_biometric"

    # Fingerprints: copy only to a device where the user has ZERO fingerprints.
    fa, fb = a.fingerprint_count(eid), b.fingerprint_count(eid)
    if fa > 0 and fb == 0:
        plan.operations.append(Operation(eid, name, "add_fingerprints", a.label, b.label, fa))
        plan.status[(eid, b.label)] = "needs_biometric"
    elif fb > 0 and fa == 0:
        plan.operations.append(Operation(eid, name, "add_fingerprints", b.label, a.label, fb))
        plan.status[(eid, a.label)] = "needs_biometric"
    fp_diff = fa > 0 and fb > 0 and fa != fb
    if fp_diff:
        plan.issues.append(Issue(eid, name, "fingerprint_count_difference",
                                 f"{a.label} has {fa}, {b.label} has {fb}. Both have fingerprints, so nothing "
                                 f"is copied automatically; enrol missing fingers on the device if needed.", False))

    for label in (a.label, b.label):
        if (eid, label) in plan.status:
            continue
        if fp_diff:
            plan.status[(eid, label)] = "biometric_difference"
        elif diffs:
            plan.status[(eid, label)] = "attribute_difference"
        else:
            plan.status[(eid, label)] = "in_sync"

    if not diffs and not fp_diff and len(plan.operations) == ops_before:
        plan.matching.append(eid)
