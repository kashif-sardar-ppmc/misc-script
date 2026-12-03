"""Read-only snapshot of one device.

One snapshot costs ~6 requests per device: deviceInfo, time and the user list in
pages of 30. UserInfo/Search already returns numOfFace, numOfFP and the enrolled
face picture URL, so the face library (whose search returns only ~3 records per
page) is NOT paged here; it is only queried per employee to verify an upload.
Fingerprint templates are NOT read here either.
"""
import json
import os
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from pathlib import Path

SNAPSHOT_VERSION = 1


def employee_sort_key(employee_no):
    s = str(employee_no)
    return (0, int(s), s) if s.isdigit() else (1, 0, s)


@dataclass
class DeviceSnapshot:
    label: str
    host: str
    taken_at: str
    device_info: dict
    device_time: str | None
    users: dict                    # employeeNo -> UserInfo dict as returned by the device
    faces: dict                    # employeeNo -> {"faceURL": str} for users with an enrolled face
    duplicates: list = field(default_factory=list)

    # -------- convenience accessors used by the planner
    def user(self, employee_no):
        return self.users.get(employee_no)

    def face_count(self, employee_no):
        u = self.users.get(employee_no) or {}
        return int(u.get("numOfFace") or 0)

    def fingerprint_count(self, employee_no):
        u = self.users.get(employee_no) or {}
        return int(u.get("numOfFP") or 0)

    def has_face(self, employee_no):
        """Face enrolled (numOfFace > 0) and the device exposes its enrolled picture."""
        face = self.faces.get(employee_no)
        return self.face_count(employee_no) > 0 and bool(face and face.get("faceURL"))

    def to_dict(self):
        return asdict(self)

    @classmethod
    def from_dict(cls, data):
        return cls(**data)


def take_snapshot(client):
    taken_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    device_info = client.get_device_info()
    device_time = client.get_device_time()
    users, duplicates, faces = {}, [], {}
    for u in client.search_users():
        key = str(u.get("employeeNo", "")).strip()
        if not key:
            continue
        if key in users:
            duplicates.append(key)
        users[key] = u
        if int(u.get("numOfFace") or 0) > 0 and u.get("faceURL"):
            faces[key] = {"faceURL": u["faceURL"]}
    return DeviceSnapshot(client.label, client.host, taken_at, device_info, device_time,
                          users, faces, sorted(set(duplicates), key=employee_sort_key))


def save_snapshots(snapshots, directory):
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    path = directory / f"snapshot_{stamp}.json"
    payload = {"version": SNAPSHOT_VERSION, "saved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "devices": [s.to_dict() for s in snapshots]}
    # write to a temp name first so another process never reads a half-written snapshot
    tmp = directory / f".{path.name}.tmp"
    tmp.write_text(json.dumps(payload, indent=1, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return path


def load_snapshots(path_or_latest, directory):
    if path_or_latest == "latest":
        files = sorted(Path(directory).glob("snapshot_*.json"))
        if not files:
            raise FileNotFoundError(f"No snapshots in {directory}. Run without --snapshot first.")
        path = files[-1]
    else:
        path = Path(path_or_latest)
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("version") != SNAPSHOT_VERSION:
        raise ValueError(f"Unsupported snapshot version in {path}")
    return [DeviceSnapshot.from_dict(d) for d in data["devices"]], path
