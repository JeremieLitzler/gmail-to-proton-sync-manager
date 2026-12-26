"""The setup command."""
import getpass
import json

from . import config
from .config import DEFAULTS, SERVICE, Stop
from .messages import normalise


def cmd_setup(_):
    import keyring
    cfg = {"gmail": input("Gmail address: ").strip(),
           "bridge_user": input("Username shown in Bridge: ").strip()}
    others = input("All your Proton addresses, separated by commas: ")
    cfg["proton_addresses"] = sorted({a.strip() for a in others.split(",") if a.strip()} | {cfg["bridge_user"]})
    port = input("Bridge IMAP port [1143]: ").strip()
    cfg["bridge_port"] = int(port or 1143)
    if normalise(cfg["gmail"]) in {normalise(a) for a in cfg["proton_addresses"]}:
        raise Stop("Do not list your Gmail address as a Proton address.")
    keyring.set_password(SERVICE, f"gmail:{cfg['gmail']}",
                         getpass.getpass("Gmail app password (hidden): ").replace(" ", ""))
    keyring.set_password(SERVICE, f"bridge:{cfg['bridge_user']}",
                         getpass.getpass("Bridge password (hidden): ").strip())
    config.CONFIG.write_text(json.dumps({**DEFAULTS, **cfg}, indent=2), encoding="utf-8")
    print(f"Saved {config.CONFIG}")
