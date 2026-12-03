# Hikvision Device Employee Sync

Two-way copy of employee profiles, faces and fingerprints between the two
attendance terminals, so an employee enrolled on one floor can authenticate on
the other.

| Label | IP | Model | Firmware |
|---|---|---|---|
| `first_floor` | 192.168.18.36 | DS-K1T671TMFW | V3.7.20 build 241022 |
| `third_floor` | 192.168.18.35 | DS-K1T671TMFW | V3.7.20 build 241022 |

Attendance collection (`sync_attendance.py`, `attendance_sync_service.py`) is
**not changed** and keeps reading events from both devices independently.

---

## Web UI and dashboard (easiest way)

Double-click **`Device Sync UI.bat`** in the project folder. Your browser opens
`http://127.0.0.1:8765`. Keep the black window open while you use it.

| Tab | What you do there |
|---|---|
| **Dashboard** | Device status and clocks, employee counts, face/fingerprint coverage, sync activity chart, recent runs, one-click "Copy N from ..." buttons |
| **Sync employees** | Search, filter by direction, tick employees, press **Review & sync**, check the list, press **Apply**. Progress and verification appear live. |
| **Needs attention** | Conflicts, admins, fingerprint differences and IDs missing in Synergy, each with what to do |
| **All employees** | Every ID with its face/fingerprint status on each floor |
| **History** | Every operation ever performed, plus **Download report** |

- Viewing the tabs never contacts the devices. Only **Refresh from devices** (about 12 requests) and **Apply** do.
- The UI uses the same engine, safety rules, logs and lock as the commands below, so the UI and the command line can never sync at the same time.
- It only listens on this PC (127.0.0.1). Other computers cannot open it, and every action needs a secret token that only the opened page has.
- If port 8765 is busy: `Device Sync UI.bat --port 8766`

---

## Synergy "Device Config" page (from any browser)

Synergy runs on the VPS and **cannot reach the terminals** (they are on the office
LAN, 192.168.18.x). So the page in Synergy (**Attendance -> Device Config**) only
puts a request in the database, and a small **office agent** on this PC carries it out.

```
Browser -> Synergy (VPS) -> hik_device_sync_job table -> Device Sync Agent (office PC) -> terminals
                         <- progress + snapshot rows  <-
```

**One-time setup**

1. Synergy: deploy the new code and run `python manage.py migrate`
   (adds `hik_device_sync_job`, `hik_device_snapshot`, `hik_device_sync_agent`
   and the `can-manage-device-sync` flag, admin role only).
2. On the **attendance PC** (the one that already runs the attendance sync, `C:\scripts\attendance_console`),
   copy in the updated files, then in an **Administrator** PowerShell:
   ```powershell
   cd C:\scripts\attendance_console
   powershell.exe -ExecutionPolicy Bypass -File .\install_device_sync_agent.ps1
   ```
   This adds the `SYNC_*` lines to `.env` if they are missing, checks the database and both devices,
   and installs the scheduled task **PPMC Device Sync Agent**. The task runs at startup as SYSTEM,
   needs nobody logged on, and restarts itself every minute if it stops.
3. Synergy -> Attendance -> Device Config shows **Office agent online** within a few seconds.

Run the agent on **one PC only**. To test by hand instead, double-click `Device Sync Agent.bat`.
Stop the agent: `schtasks /End /TN "PPMC Device Sync Agent"`. Remove it: `schtasks /Delete /TN "PPMC Device Sync Agent" /F`.

While the agent is installed, do syncs only from Synergy, or only on that same PC. The lock that
prevents two syncs at once works per PC, so a CLI or local-UI sync on another PC is not blocked.

**Behaviour**

- The devices are contacted only when someone presses **Refresh** or **Apply**. While
  idle, the agent runs one small database query every 3 seconds; it never contacts the devices.
- If the agent is offline, Refresh and Apply are refused straight away, with a clear message.
  A request is never kept and run later by surprise: anything not picked up within 2 minutes is cancelled.
- One job at a time for all users. The same lock file also blocks the CLI and the local UI while a job runs.
- Every run is logged with `via = synergy:<user name>` in `hik_device_sync_log`.
- Reports are saved on the office PC under `reports\`. **Download report** in Synergy builds one from the database.
- Who can open the page: users with the flag `can-manage-device-sync` (admin role by default; change it in Synergy Flags).

The Synergy page (`attendance/templates/attendance/device_sync.html`) uses the Synergy layout and styling.
It has the same features as `ui/index.html` but is maintained separately.

### Attendance sync from Synergy

The **Attendance sync** tab on the same page runs the normal attendance import through the agent:
Yesterday, Today, Last N days (1-93) or a date range (up to 93 days), for all employees or for chosen IDs.
It calls the same functions as `sync_attendance.py` and the 2-hourly task, so it only UPSERTs
`employee_attendance`, and re-running a period is safe. The full import (TRUNCATE) is not available
there. The scheduled 2-hourly task keeps running as before. This needs agent version 2 (`user_sync/attendance_job.py`).

---

## How it works

1. **Snapshot** - reads both devices once (about 6 requests per device: device
   info, clock, user list in pages of 30). Saved to `sync_snapshots/`.
2. **Plan** - compares by employee ID (never by name) and lists operations:
   - ID only on one device -> `create user profile`, `add face`, `add N fingerprint(s)`
   - ID on both, one side has no face -> `add face`
   - ID on both, one side has 0 fingerprints -> `add fingerprints`
3. **You choose** - `--ids 202,203` or `--all`, optionally `--from first_floor`.
   Nothing is written until you type `YES`.
4. **Apply** - per employee: create profile, then face, then fingerprints.
5. **Verify** - re-reads the touched employees on the destination (batched) and
   checks the face model exists for every uploaded face.
6. **Log + report** - `log/device_sync_operations.jsonl`, the
   `hik_device_sync_log` table, and `reports/sync_report_*.md`.

There is **no background polling**. The tool only talks to the devices when you
run it.

### What is copied

| Item | How | Notes |
|---|---|---|
| Profile | `UserInfo/Record` (add only) | name, user type, gender, validity period, door right, schedule template, open-door times, PIN if set |
| Face | enrolled face picture downloaded from source, uploaded with `FDLib/FaceDataRecord` (add only) | The destination builds its own face template from the picture, the same as a web-UI enrolment. Verified by checking `modelData` on the destination. |
| Fingerprints | template read with `FingerPrintUpload`, written with `FingerPrint/SetUp` | The template is passed through unchanged (same model and firmware). Only written when the destination has **0** fingerprints for that employee, re-checked just before writing. |

Cards: none are enrolled on either device (`bindCardUserNumber = 0`), so cards are not handled.

### What is never done

- No delete or modify endpoint exists in the code.
- An existing profile, face or fingerprint is never replaced.
- Employee IDs are never changed.
- Device administrators (`localUIRight`) are not copied unless you pass `--include-admins`.
- Visitor and blacklist users are not copied unless you pass `--include-non-normal`.
- IDs with a different name on each device (identity conflict) get no operations at all.
- Writes are never retried automatically. The next run re-plans from live data, so a failed step is simply planned again.
- Attendance events and the `employee_attendance` table are never touched.

---

## Commands

Run from the project folder with the venv Python:

```powershell
cd D:\PPMC\Projects\misc-script\Python\attendance_console
.\.venv\Scripts\python.exe device_sync.py <command> [options]
```

| Command | Device writes | What it does |
|---|---|---|
| `dry-run [--ids ..] [--from LABEL]` | none | Shows the plan and all issues |
| `sync --ids 202,203` | yes, after YES | Applies the plan for the given IDs |
| `sync --all [--from LABEL]` | yes, after YES | Applies every planned operation |
| `verify` | none | Status per device; exit code 2 if not in sync |
| `report` | none | Writes `reports/sync_report_*.md` including DB history |
| `snapshot` | none | Saves a snapshot only (backup of profile metadata) |
| `init-db` | none (DB only) | Creates the two tracking tables |

Options:

- `--snapshot latest` (or a file) on `dry-run`, `verify` and `report` works offline from a saved snapshot, with zero device requests.
- `--no-db` (before the command) skips PostgreSQL; logs go to files only.
- `--yes` on `sync` skips the prompt. Only use it for unattended runs.

Every command prints `Device API requests: N`.

---

## First-time procedure (do these in order)

1. **Back up both devices** (see Backup below).
2. Create the tracking tables (additive, two new tables):
   `python device_sync.py init-db`
3. Look at the plan: `python device_sync.py dry-run`
4. **Single-employee test, First -> Third**:
   `python device_sync.py sync --ids 202`
   - The output must show `VERIFIED` for every operation.
   - On the Third Floor web UI (People Management), check that the profile and face are there.
   - Ask employee 202 to authenticate by **face** on the Third Floor terminal.
5. **Single-employee test with fingerprints, First -> Third**:
   `python device_sync.py sync --ids 203` and test fingerprint **and** face on Third Floor.
6. **Reverse direction**: `python device_sync.py sync --ids 70` and test on First Floor.
7. Run `python device_sync.py verify` and check that the other employees are unchanged.
8. Confirm attendance still flows: run the normal attendance sync and check that punches from 202, 203 and 70 appear for both floors.
9. Only then: `python device_sync.py sync --all` (or in groups using `--ids`).

---

## Things that need a human decision (from the 2 Dec 2026 dry-run)

| ID | Issue | Suggested action |
|---|---|---|
| 69 | First Floor = "Col Syed Saleem Ahmed", Third Floor = "Syed Mujtaba HaiderZaidi". Synergy has ID 69 = Mr. Syed Mujtaba Haider Zaidi. | The two devices hold **different people under the same ID**. Give one person a new ID on the device web UI. The tool will not touch ID 69. |
| 62, 204 | Device administrators on First Floor only | Copy with `sync --ids 62,204 --include-admins` only if they should be admins on Third Floor too |
| 64 | Admin on First Floor, normal user on Third Floor | Report only |
| 35, 40, 42, 45 | Different fingerprint counts, but both devices have at least one | Enrol any missing fingers on the device itself if needed |
| 2, 47, 48, 50, 51, 52, 96, 214, 236 | On a device but not in Synergy `employee.attendance_id` | Their punches are not imported into attendance. Add them in Synergy or ignore them (e.g. interns). |
| - | **First Floor clock is ~218 s behind** (Third Floor is within 2 s) | Configure NTP / time sync on 192.168.18.36. This shifts attendance punch times today. |

---

## Database tables (new, additive)

Created by `migrations/001_device_sync_tables.sql`:

- `hik_device_sync_log`: one row per operation (run id, employee ID, source and destination, operation, status `started/success/failed/skipped/verified/verify_failed`, biometric type, error, timestamps). Never contains biometric data.
- `hik_device_employee_state`: one row per employee per device (exists, face enrolled, fingerprint count, last checked, last synced, status). Unique on `(employee_id, device_ip)`.

`employee` and `employee_attendance` are only **read** (to flag IDs missing from Synergy). No foreign key is added, because some device IDs are not in `employee`.

To remove the tables: `DROP TABLE hik_device_sync_log; DROP TABLE hik_device_employee_state;`

---

## Backup and rollback

**Before the first real sync:**

1. On each terminal's web UI, export the person and face data if your firmware menu offers it, or export to USB from the device's local menu (Person Management -> Export). Store the files securely, because they contain biometric data.
2. `python device_sync.py snapshot`: saves every profile and counts (no biometrics) to `sync_snapshots/`.
3. Every `sync` run also saves a fresh snapshot automatically before writing.

**Rollback:** the tool only *adds*. To undo a run:

1. Find the run id in the console output or the report.
2. List what that run created:
   ```sql
   SELECT employee_id, destination_device, operation, synchronization_status
   FROM hik_device_sync_log WHERE run_id = '<run id>' ORDER BY id;
   ```
   (or search `log/device_sync_operations.jsonl` for the run id)
3. Delete only the `create_user` rows' employees on the **destination** device through the web UI (People Management). Deleting a user removes their face and fingerprints on that device only. The source device and stored attendance events are not affected.
4. For `add_face` / `add_fingerprints` on an employee who already existed, remove just that credential in the web UI.

---

## Security notes

- Device credentials come from `.env` (`HIK_USERNAME`, `HIK_PASSWORD`). `.env` is git-ignored.
- `SYNC_SCHEME=https` is the default. Both terminals serve HTTPS with self-signed certificates, so `SYNC_VERIFY_TLS=false`. Fingerprint templates and face pictures are therefore encrypted on the LAN but the certificate is not validated. The attendance collector still uses plain HTTP (unchanged).
- `sync_snapshots/` and `reports/` contain employee names and are git-ignored.

---

## Windows Server deployment

1. Copy the project folder (with `.env`) to the server, e.g. `C:\scripts\attendance_console`.
2. Run `setup_remote_desktop.ps1` once if the venv does not exist yet. No new packages are needed: the tool uses `requests`, `psycopg2` and `python-dotenv` only.
3. Run the unit tests:
   `.\.venv\Scripts\python.exe -m unittest discover -s tests -t . -v`
4. Follow the first-time procedure above.

### Optional scheduling

Sync is **manual by design** (you choose the IDs). If you later want an automatic
*read-only* daily status check:

```powershell
schtasks /Create /TN "PPMC Device Sync Verify" /SC DAILY /ST 08:00 /RU SYSTEM /F `
  /TR "\"C:\scripts\attendance_console\.venv\Scripts\python.exe\" \"C:\scripts\attendance_console\device_sync.py\" report"
```

This costs about 12 device requests per run and only writes a report. An unattended
`sync --all --yes` task is possible, because the lock file prevents overlapping runs,
but it is not recommended until several manual runs have verified cleanly.

---

## Tests

`tests/` (67 tests, standard library `unittest`, no network or DB) covers:
- scenarios A/B/C/D
- identity conflicts, admin, visitor and duplicate handling
- ID and direction selection
- add-only behaviour, no fingerprint overwrite, failure isolation, idempotency
- biometric data never logged
- read retry vs no write retry, device error parsing, paging
- the face-URL host guard
- the lock
- the web UI backend, multi-process job sharing and the office agent queue (`test_ui.py`, `test_agent.py`)
