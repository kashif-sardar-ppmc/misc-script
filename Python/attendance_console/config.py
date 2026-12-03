# config.py
import os
import sys
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

def get_env_required(key):
    val = os.getenv(key)
    if not val:
        print(f"[ERROR] Required environment variable '{key}' is missing. Please check your .env file.")
        sys.exit(1)
    return val

# --------------------
# Database configuration
# --------------------
DB_CONFIG = {
    "dbname": get_env_required("DB_NAME"),
    "user": get_env_required("DB_USER"),
    "password": get_env_required("DB_PASSWORD"),
    "host": get_env_required("DB_HOST"),
    "port": int(os.getenv("DB_PORT", "5432")),
}

# Hikvision credentials
# --------------------
HIK_USERNAME = get_env_required("HIK_USERNAME")
HIK_PASSWORD = get_env_required("HIK_PASSWORD")

# --------------------
# Device URLs
# --------------------
# Parse comma-separated list of URLs from environment
device_urls_env = os.getenv("DEVICE_URLS")
if device_urls_env:
    DEVICE_URLS = [url.strip() for url in device_urls_env.split(",") if url.strip()]
else:
    print("[ERROR] Required environment variable 'DEVICE_URLS' is missing. Please check your .env file.")
    sys.exit(1)

# --------------------
# Full import start date
# --------------------
FULL_IMPORT_START_DATE = os.getenv("FULL_IMPORT_START_DATE", "2023-01-01")

# --------------------
# Device user synchronisation (device_sync.py) - not used by attendance sync
# --------------------
# SYNC_DEVICES=first_floor=192.168.18.36,third_floor=192.168.18.35
# If unset, devices are derived from DEVICE_URLS and labelled by IP.
def _parse_sync_devices(raw):
    devices = {}
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        if "=" not in item:
            print(f"[ERROR] SYNC_DEVICES entry '{item}' must look like label=ip")
            sys.exit(1)
        label, host = (part.strip() for part in item.split("=", 1))
        devices[label] = host
    return devices


SYNC_DEVICES = _parse_sync_devices(os.getenv("SYNC_DEVICES"))
if not SYNC_DEVICES:
    from urllib.parse import urlparse
    SYNC_DEVICES = {urlparse(u).hostname: urlparse(u).hostname for u in DEVICE_URLS}

SYNC_SCHEME = os.getenv("SYNC_SCHEME", "https").strip().lower()       # both terminals serve HTTPS (self-signed)
SYNC_VERIFY_TLS = os.getenv("SYNC_VERIFY_TLS", "false").strip().lower() == "true"
SYNC_TIMEOUT = int(os.getenv("SYNC_TIMEOUT", "20"))
