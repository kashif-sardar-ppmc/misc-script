"""Shared Hikvision ISAPI client (HTTP Digest authentication).

Used by the device user synchronisation tool (device_sync.py / user_sync/).
The attendance event collector (attendance_sync_service.py) keeps its own
request code and is intentionally left unchanged.

Endpoints used (all verified on DS-K1T671TMFW firmware V3.7.20 build 241022):

  READ
    GET  /ISAPI/System/deviceInfo
    GET  /ISAPI/System/time
    POST /ISAPI/AccessControl/UserInfo/Search?format=json        (search only)
    POST /ISAPI/Intelligent/FDLib/FDSearch?format=json            (search only)
    POST /ISAPI/AccessControl/FingerPrintUpload?format=json       (device -> us, read)
    GET  <faceURL returned by FDSearch>                           (face JPEG)

  WRITE (only called by user_sync.executor, never retried automatically)
    POST /ISAPI/AccessControl/UserInfo/Record?format=json         (add only, fails if ID exists)
    POST /ISAPI/Intelligent/FDLib/FaceDataRecord?format=json      (add only, fails if face exists)
    POST /ISAPI/AccessControl/FingerPrint/SetUp?format=json       (only used when target has 0 fingerprints;
                                                                   PUT returns methodNotAllowed on this firmware)
    GET  /ISAPI/AccessControl/FingerPrintProgress?format=json     (read-only status after a fingerprint write)

No delete or modify endpoint is implemented on purpose.
"""
import json
import logging
import re
import time
import uuid
from urllib.parse import urlparse

import requests
import urllib3
from requests.auth import HTTPDigestAuth

log = logging.getLogger("hikvision")

# Device capability: UserInfoSearchCond.maxResults max = 30, EmployeeNoList maxSize = 30.
PAGE_SIZE = 30

# FingerPrintCfg capability lists cardReaderRecvStatus 0..8.
FINGERPRINT_STATUS = {
    0: "connecting to card reader failed",
    1: "success",
    2: "poor fingerprint quality",
    3: "fingerprint memory full",
    4: "fingerprint already exists",
    5: "fingerprint ID already exists",
    6: "invalid fingerprint ID",
    7: "card reader needs configuration",
    8: "unknown error",
}


class HikvisionError(Exception):
    def __init__(self, message, status_code=None, sub_status=None):
        super().__init__(message)
        self.status_code = status_code
        self.sub_status = sub_status


def _short(url):
    return urlparse(url).path


def _fingerprint_status_items(data):
    items = (data or {}).get("FingerPrintStatus", {}).get("StatusList") or []
    return [items] if isinstance(items, dict) else items


def _xml_value(text, tag):
    match = re.search(rf"<{tag}>(.*?)</{tag}>", text or "", re.S)
    return match.group(1).strip() if match else None


class HikvisionClient:
    """One device. Counts every HTTP request in ``request_count``."""

    def __init__(self, label, host, username, password, *, scheme="https", verify_tls=False,
                 timeout=20, read_retries=2, retry_backoff=2.0, session=None):
        self.label = label
        self.host = host
        self.scheme = scheme
        self.base_url = f"{scheme}://{host}"
        self.timeout = timeout
        self.read_retries = read_retries
        self.retry_backoff = retry_backoff
        self.request_count = 0
        self.session = session or requests.Session()
        self.session.auth = HTTPDigestAuth(username, password)
        self.session.verify = verify_tls
        if not verify_tls:
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    def __repr__(self):
        return f"HikvisionClient({self.label}@{self.host})"

    # ------------------------------------------------------------------
    # Low level
    # ------------------------------------------------------------------
    def _request(self, method, path, *, json_body=None, files=None, read=True):
        url = path if path.startswith(("http://", "https://")) else self.base_url + path
        # Reads are safe to retry on network errors. Writes are never retried:
        # a timed-out write may have been applied, and verification decides.
        attempts = 1 + (self.read_retries if read else 0)
        for attempt in range(1, attempts + 1):
            self.request_count += 1
            try:
                resp = self.session.request(method, url, json=json_body, files=files, timeout=self.timeout)
            except (requests.ConnectionError, requests.Timeout) as exc:
                if attempt < attempts:
                    wait = self.retry_backoff * attempt
                    log.warning("%s: %s %s network error (%s); retry %d/%d in %.0fs",
                                self.label, method, _short(url), type(exc).__name__,
                                attempt, attempts - 1, wait)
                    time.sleep(wait)
                    continue
                suffix = "" if read else " (write result unknown - verification will check)"
                raise HikvisionError(f"{self.label}: {method} {_short(url)} network error: {exc}{suffix}") from exc
            self._raise_for_device_error(resp, method, url)
            return resp
        raise AssertionError("unreachable")

    def _raise_for_device_error(self, resp, method, url):
        text = resp.text or ""
        if resp.status_code == 401 or "<statusValue>401</statusValue>" in text:
            raise HikvisionError(f"{self.label}: authentication failed ({method} {_short(url)})", 401)

        sub_status = message = status_code = None
        content_type = (resp.headers.get("Content-Type") or "").lower()
        if content_type.startswith("image/"):
            data = None
        else:
            try:
                data = resp.json()
            except ValueError:
                data = None
                sub_status = _xml_value(text, "subStatusCode")
                message = _xml_value(text, "statusString")
                code = _xml_value(text, "statusCode")
                status_code = int(code) if code and code.isdigit() else None
        if isinstance(data, dict):
            status_code = data.get("statusCode")
            sub_status = data.get("subStatusCode")
            message = data.get("errorMsg") or data.get("statusString")

        if resp.status_code >= 400 or status_code not in (None, 1):
            raise HikvisionError(
                f"{self.label}: {method} {_short(url)} failed: HTTP {resp.status_code} "
                f"{sub_status or ''} {message or text[:200]}".strip(),
                resp.status_code, sub_status,
            )

    # ------------------------------------------------------------------
    # Read operations
    # ------------------------------------------------------------------
    def get_device_info(self):
        text = self._request("GET", "/ISAPI/System/deviceInfo").text
        keys = ("deviceName", "model", "serialNumber", "firmwareVersion", "firmwareReleasedDate", "macAddress")
        return {k: _xml_value(text, k) for k in keys}

    def get_device_time(self):
        return _xml_value(self._request("GET", "/ISAPI/System/time").text, "localTime")

    def search_users(self, employee_nos=None):
        """All users, or only the given employee numbers (batched 30 per search)."""
        if employee_nos is None:
            return self._search_users_paged({})
        ids = [str(e) for e in employee_nos]
        users = []
        for i in range(0, len(ids), PAGE_SIZE):
            chunk = ids[i:i + PAGE_SIZE]
            users.extend(self._search_users_paged({"EmployeeNoList": [{"employeeNo": e} for e in chunk]}))
        return users

    def _search_users_paged(self, extra):
        search_id = uuid.uuid4().hex[:16]
        users, position = [], 0
        while True:
            cond = {"searchID": search_id, "searchResultPosition": position, "maxResults": PAGE_SIZE, **extra}
            data = self._request("POST", "/ISAPI/AccessControl/UserInfo/Search?format=json",
                                 json_body={"UserInfoSearchCond": cond}).json()
            block = data.get("UserInfoSearch", {})
            batch = block.get("UserInfo") or []
            if isinstance(batch, dict):
                batch = [batch]
            users.extend(batch)
            if block.get("responseStatusStrg") != "MORE" or not batch:
                return users
            position += len(batch)

    def search_faces(self, fpid=None, fdid="1", face_lib_type="blackFD"):
        faces, position = [], 0
        while True:
            body = {"searchResultPosition": position, "maxResults": PAGE_SIZE,
                    "faceLibType": face_lib_type, "FDID": fdid}
            if fpid is not None:
                body["FPID"] = str(fpid)
            data = self._request("POST", "/ISAPI/Intelligent/FDLib/FDSearch?format=json", json_body=body).json()
            batch = data.get("MatchList") or []
            if isinstance(batch, dict):
                batch = [batch]
            faces.extend(batch)
            if data.get("responseStatusStrg") != "MORE" or not batch:
                if fpid is not None:
                    faces = [f for f in faces if str(f.get("FPID")) == str(fpid)]
                return faces
            position += len(batch)

    def download_face_image(self, face_url):
        parsed = urlparse(face_url or "")
        if parsed.hostname != self.host:
            raise HikvisionError(f"{self.label}: refusing to fetch face image from other host: {parsed.hostname}")
        url = f"{self.base_url}{parsed.path}" + (f"?{parsed.query}" if parsed.query else "")
        resp = self._request("GET", url)
        content = resp.content or b""
        if not (content.startswith(b"\xff\xd8") or content.startswith(b"\x89PNG")):
            raise HikvisionError(f"{self.label}: face URL did not return a JPEG/PNG image "
                                 f"({resp.headers.get('Content-Type')}, {len(content)} bytes)")
        return content

    def get_fingerprints(self, employee_no, expected=None):
        """Return fingerprint records (with opaque base64 ``fingerData``).

        The template is passed through unchanged; it is never decoded, modified or logged.
        """
        employee_no = str(employee_no)
        search_id = uuid.uuid4().hex[:16]

        def query(extra):
            for _ in range(5):
                body = {"FingerPrintCond": {"searchID": search_id, "employeeNo": employee_no, **extra}}
                info = self._request("POST", "/ISAPI/AccessControl/FingerPrintUpload?format=json",
                                     json_body=body).json().get("FingerPrintInfo", {})
                status = str(info.get("status", "")).lower()
                if status == "processing":
                    time.sleep(1)
                    continue
                if status == "nofp":
                    return []
                items = info.get("FingerPrintList") or []
                return [items] if isinstance(items, dict) else items
            raise HikvisionError(f"{self.label}: fingerprint read for {employee_no} stayed 'processing'")

        found = {int(fp["fingerPrintID"]): fp for fp in query({}) if fp.get("fingerData")}
        if expected and len(found) < expected:
            for finger_id in range(1, 11):
                if len(found) >= expected:
                    break
                if finger_id in found:
                    continue
                for fp in query({"fingerPrintID": finger_id}):
                    if fp.get("fingerData"):
                        found[int(fp["fingerPrintID"])] = fp
        return [found[k] for k in sorted(found)]

    # ------------------------------------------------------------------
    # Write operations (add-only; never retried automatically)
    # ------------------------------------------------------------------
    def create_user(self, user):
        self._request("POST", "/ISAPI/AccessControl/UserInfo/Record?format=json",
                      json_body={"UserInfo": user}, read=False)

    def add_face(self, employee_no, image_bytes, fdid="1", face_lib_type="blackFD"):
        record = {"faceLibType": face_lib_type, "FDID": fdid, "FPID": str(employee_no)}
        files = {
            "FaceDataRecord": (None, json.dumps(record), "application/json"),
            "img": ("face.jpg", image_bytes, "image/jpeg"),
        }
        self._request("POST", "/ISAPI/Intelligent/FDLib/FaceDataRecord?format=json", files=files, read=False)

    def set_fingerprint(self, employee_no, fingerprint):
        cfg = {
            "employeeNo": str(employee_no),
            "enableCardReader": [int(fingerprint.get("cardReaderNo") or 1)],
            "fingerPrintID": int(fingerprint["fingerPrintID"]),
            "fingerType": fingerprint.get("fingerType") or "normalFP",
            "fingerData": fingerprint["fingerData"],
        }
        if fingerprint.get("leaderFP"):
            cfg["leaderFP"] = fingerprint["leaderFP"]
        resp = self._request("POST", "/ISAPI/AccessControl/FingerPrint/SetUp?format=json",
                             json_body={"FingerPrintCfg": cfg}, read=False)
        try:
            data = resp.json()
        except ValueError:
            data = {}
        items = _fingerprint_status_items(data)
        if not items:
            # No per-reader status in the reply: read the (read-only) progress endpoint briefly.
            for _ in range(5):
                progress = self._request("GET", "/ISAPI/AccessControl/FingerPrintProgress?format=json").json()
                items = _fingerprint_status_items(progress)
                if items or int(progress.get("FingerPrintStatus", {}).get("totalStatus", 0)) == 1:
                    break
                time.sleep(1)
        if not items:
            return   # device accepted the request; the verification step checks numOfFP on the device
        if any(int(s.get("cardReaderRecvStatus", -1)) == 1 for s in items):
            return
        data = {"FingerPrintStatus": {"StatusList": items}}
        detail = ", ".join(
            f"reader {s.get('id')}: "
            f"{FINGERPRINT_STATUS.get(int(s.get('cardReaderRecvStatus', -1)), s.get('cardReaderRecvStatus'))}"
            f"{(' ' + s['errorMsg']) if s.get('errorMsg') else ''}"
            for s in items
        ) or json.dumps(data)[:200]
        raise HikvisionError(f"{self.label}: fingerprint {cfg['fingerPrintID']} for {employee_no} rejected: {detail}")
