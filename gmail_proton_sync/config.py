"""Settings, keychain passwords and the safety stop."""
import json
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent  # the repository folder
CONFIG = BASE / "config.json"
SERVICE = "proton-gmail-cleanup"
DEFAULTS = {
    "gmail_host": "imap.gmail.com",
    "gmail_port": 993,
    "bridge_host": "127.0.0.1",
    "bridge_port": 1143,
    "review_folder": "Folders/Not in Gmail",
    "keep_folder": "Folders/Keep in Proton",
    "grace_days": 7,
    "max_moves": 50,
}


class Stop(Exception):
    """A safety check failed: nothing more is moved."""


def load_config():
    if not CONFIG.exists():
        raise Stop("No config.json yet. Run the setup command first.")
    return {**DEFAULTS, **json.loads(CONFIG.read_text(encoding="utf-8"))}


def password(kind, account):
    import keyring
    value = keyring.get_password(SERVICE, f"{kind}:{account}")
    if not value:
        raise Stop(f"No saved {kind} password. Run the setup command.")
    return value
