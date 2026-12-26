#!/usr/bin/env python3
"""Move Proton emails that came through Gmail, but are no longer in Gmail,
to a review folder in Proton. Nothing is ever deleted, and Gmail is opened
read-only.

Commands:
  setup            ask for addresses and passwords (passwords go to the OS keychain)
  check            test both connections and list the folders to be scanned
  dry-run          write a CSV report of what would move, change nothing
  apply            move the emails to the review folder
  undo FILE.csv    move the emails listed in an "applied" CSV back
"""
import argparse
import csv
import getpass
import imaplib
import json
import re
import ssl
import sys
from datetime import datetime, timedelta, timezone
from email import message_from_bytes, policy
from email.header import decode_header, make_header
from email.utils import getaddresses
from pathlib import Path

imaplib._MAXLINE = 50_000_000  # large mailboxes return very long UID lists

BASE = Path(__file__).resolve().parent
CONFIG = BASE / "config.json"
SERVICE = "proton-gmail-cleanup"
BATCH = 200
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
# Only INBOX, Archive and your own folders are scanned.
SCAN_ROOTS = ("INBOX", "Archive")
ADDRESS_HEADERS = ("To", "Cc", "Delivered-To", "X-Original-To", "X-Forwarded-To")
HEADER_FIELDS = "MESSAGE-ID FROM SUBJECT " + " ".join(h.upper() for h in ADDRESS_HEADERS)


class Stop(Exception):
    """A safety check failed: nothing more is moved."""


# ---------- helpers ----------

def ok(response, action):
    status, data = response
    if status != "OK":
        raise Stop(f"{action} failed: {data}")
    return data


def quote(name):
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def normalise(address):
    """Gmail ignores dots and +tags, so compare addresses without them."""
    address = address.strip().lower()
    local, _, domain = address.partition("@")
    if domain in ("gmail.com", "googlemail.com"):
        return local.split("+")[0].replace(".", "") + "@gmail.com"
    return local.split("+")[0] + "@" + domain


def message_id(headers):
    value = "".join(str(headers.get("Message-ID", "")).split())
    # Bridge invents an ID ending in this when the email has none of its own.
    if not value or value.lower().endswith("@protonmail.internalid>"):
        return None
    return value


def text(value):
    try:
        return " ".join(str(make_header(decode_header(str(value or "")))).split())
    except Exception:
        return " ".join(str(value or "").split())


def list_folders(conn):
    folders = []
    for line in ok(conn.list(), "Listing folders"):
        if not isinstance(line, bytes):
            continue
        match = re.match(r'\((.*?)\) (?:"(?:[^"\\]|\\.)*"|NIL) (.+)$', line.decode("utf-8", "replace"))
        if match:
            flags, name = match.groups()
            if name.startswith('"'):
                name = re.sub(r"\\(.)", r"\1", name[1:-1])
            folders.append((flags.lower().split(), name))
    return folders


def all_uids(conn, folder):
    count = int(ok(conn.select(quote(folder), readonly=True), f"Opening {folder}")[0])
    data = ok(conn.uid("SEARCH", None, "ALL"), f"Searching {folder}")
    uids = (data[0] or b"").split()
    if len(uids) < count:
        raise Stop(f"{folder}: the server returned {len(uids)} of {count} emails")
    return uids


def fetch_headers(conn, uids, fields):
    """Yield (uid, internal date, headers)."""
    for start in range(0, len(uids), BATCH):
        chunk = b",".join(uids[start:start + BATCH]).decode()
        data = ok(conn.uid("FETCH", chunk, f"(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS ({fields})])"),
                  "Reading headers")
        for i, item in enumerate(data):
            if not isinstance(item, tuple):
                continue
            meta = item[0]
            if i + 1 < len(data) and isinstance(data[i + 1], bytes):
                meta += b" " + data[i + 1]
            uid = re.search(rb"\bUID (\d+)", meta)
            if not uid:
                raise Stop("The server sent an email without a UID")
            stamp = re.search(rb'INTERNALDATE "([^"]+)"', meta)
            date = datetime.strptime(stamp[1].decode().strip(), "%d-%b-%Y %H:%M:%S %z") if stamp else None
            yield uid[1], date, message_from_bytes(item[1], policy=policy.compat32)


# ---------- connections ----------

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


def open_gmail(cfg):
    conn = imaplib.IMAP4_SSL(cfg["gmail_host"], cfg["gmail_port"],
                             ssl_context=ssl.create_default_context(), timeout=120)
    conn.login(cfg["gmail"], password("gmail", cfg["gmail"]))
    return conn


def open_proton(cfg):
    if cfg["bridge_host"] not in ("127.0.0.1", "localhost", "::1"):
        raise Stop("bridge_host must be this computer")
    # Bridge uses a self-signed certificate. The traffic never leaves this computer.
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    conn = imaplib.IMAP4(cfg["bridge_host"], cfg["bridge_port"], timeout=300)
    conn.starttls(ssl_context=context)
    conn.login(cfg["bridge_user"], password("bridge", cfg["bridge_user"]))
    return conn


def gmail_all_mail(conn):
    for flags, name in list_folders(conn):
        if "\\all" in flags:
            return name
    raise Stop('Gmail "All Mail" is hidden. In Gmail: Settings > Labels > All Mail > Show in IMAP.')


def folders_to_scan(conn, cfg):
    skip = (cfg["review_folder"], cfg["keep_folder"])
    return [name for flags, name in list_folders(conn)
            if "\\noselect" not in flags
            and (name.upper() == "INBOX" or name in SCAN_ROOTS or name.startswith("Folders/"))
            and not any(name == s or name.startswith(s + "/") for s in skip)]


# ---------- comparison ----------

def read_gmail_ids(cfg):
    conn = open_gmail(cfg)
    try:
        folder = gmail_all_mail(conn)
        uids = all_uids(conn, folder)
        ids, seen = set(), 0
        for _, _, headers in fetch_headers(conn, uids, "MESSAGE-ID"):
            seen += 1
            mid = message_id(headers)
            if mid:
                ids.add(mid)
        if seen < len(uids):
            raise Stop(f"Gmail returned only {seen} of {len(uids)} emails")
        if not ids:
            raise Stop("Gmail returned no emails")
        return ids, seen
    finally:
        conn.logout()


def compare(cfg, proton, gmail_ids):
    gmail = normalise(cfg["gmail"])
    own = {normalise(a) for a in cfg["proton_addresses"]}
    cutoff = datetime.now(timezone.utc) - timedelta(days=cfg["grace_days"])
    stats = dict.fromkeys(("scanned", "in_gmail", "missing", "not_via_gmail",
                           "also_sent_to_proton", "recent", "no_id"), 0)
    missing = []
    for folder in folders_to_scan(proton, cfg):
        for uid, date, headers in fetch_headers(proton, all_uids(proton, folder), HEADER_FIELDS):
            stats["scanned"] += 1
            mid = message_id(headers)
            values = [str(v) for h in ADDRESS_HEADERS for v in headers.get_all(h, [])]
            addresses = {normalise(a) for _, a in getaddresses(values) if "@" in a}
            if not mid:
                stats["no_id"] += 1
            elif mid in gmail_ids:
                stats["in_gmail"] += 1
            elif gmail not in addresses:
                stats["not_via_gmail"] += 1
            elif addresses & own:
                stats["also_sent_to_proton"] += 1
            elif date is None or date > cutoff:
                stats["recent"] += 1
            else:
                stats["missing"] += 1
                missing.append({"folder": folder, "uid": uid.decode(), "date": date.isoformat(),
                                "from": text(headers.get("From")), "subject": text(headers.get("Subject")),
                                "message_id": mid})
    return stats, missing


def safe_cell(value):
    """Stop spreadsheets from running text in an email subject as a formula."""
    return "'" + value if value[:1] in ("=", "+", "-", "@") else value


def write_csv(kind, rows):
    path = BASE / f"{kind}-{datetime.now():%Y%m%d-%H%M%S}.csv"
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, ["folder", "uid", "date", "from", "subject", "message_id"])
        writer.writeheader()
        for row in rows:
            writer.writerow({**row, "from": safe_cell(row["from"]), "subject": safe_cell(row["subject"])})
    return path


def move(conn, source, uid, target):
    ok(conn.uid("MOVE", uid, quote(target)), f"Moving an email from {source}")


def require_move(conn):
    ok(conn.noop(), "Checking Bridge")
    capabilities = b" ".join(ok(conn.capability(), "Reading capabilities")).upper().split()
    if b"MOVE" not in capabilities:
        raise Stop("This Bridge version does not support MOVE. Update Bridge.")


# ---------- commands ----------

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
    CONFIG.write_text(json.dumps({**DEFAULTS, **cfg}, indent=2), encoding="utf-8")
    print(f"Saved {CONFIG}")


def cmd_check(_):
    cfg = load_config()
    gmail = open_gmail(cfg)
    name = gmail_all_mail(gmail)
    print(f"Gmail OK: {len(all_uids(gmail, name))} emails in {name}")
    gmail.logout()
    proton = open_proton(cfg)
    require_move(proton)
    print("Proton OK. Folders to scan:")
    for folder in folders_to_scan(proton, cfg):
        print(f"  {folder}: {len(all_uids(proton, folder))} emails")
    proton.logout()


def analyse(cfg, proton):
    print("Reading Gmail...")
    gmail_ids, total = read_gmail_ids(cfg)
    print(f"Gmail has {total} emails. Reading Proton...")
    stats, missing = compare(cfg, proton, gmail_ids)
    labels = {"scanned": "Scanned in Proton", "in_gmail": "Still in Gmail (kept)",
              "not_via_gmail": "Did not come through Gmail (kept)",
              "also_sent_to_proton": "Also sent to a Proton address (kept)",
              "recent": f"Newer than {cfg['grace_days']} days (kept)",
              "no_id": "No Message-ID (kept)", "missing": "NOT IN GMAIL"}
    for key, label in labels.items():
        print(f"  {label}: {stats[key]}")
    return stats, missing


def cmd_dry_run(_):
    cfg = load_config()
    proton = open_proton(cfg)
    _, missing = analyse(cfg, proton)
    proton.logout()
    print(f"Nothing was changed. Report: {write_csv('dry-run', missing)}")


def cmd_apply(args):
    cfg = load_config()
    proton = open_proton(cfg)
    require_move(proton)
    stats, missing = analyse(cfg, proton)
    if missing and not stats["in_gmail"]:
        raise Stop("No Proton email matched Gmail, so the Message-IDs are probably different. Nothing moved.")
    if args.limit is not None:
        missing = missing[:args.limit]
    cap = cfg["max_moves"] if args.max_moves is None else args.max_moves
    if len(missing) > cap:
        raise Stop(f"{len(missing)} emails would move, above the limit of {cap}. Nothing moved. "
                   f"If the dry run looks right, add --max-moves {len(missing)}")
    if not missing:
        print("Nothing to move.")
        return
    if cfg["review_folder"] not in [n for _, n in list_folders(proton)]:
        ok(proton.create(quote(cfg["review_folder"])), "Creating the review folder")
    log = write_csv("applied", missing)  # written first, so undo works after a crash
    current, done = None, 0
    for row in missing:
        if row["folder"] != current:
            current = row["folder"]
            ok(proton.select(quote(current)), f"Opening {current}")
        # Check again that this UID is still the same email.
        found = list(fetch_headers(proton, [row["uid"].encode()], "MESSAGE-ID"))
        if len(found) != 1 or message_id(found[0][2]) != row["message_id"]:
            print(f"  Skipped, changed since the scan: {row['subject']}")
            continue
        move(proton, current, row["uid"], cfg["review_folder"])
        done += 1
    proton.logout()
    print(f"Moved {done} emails to {cfg['review_folder']}. Log: {log}")


def cmd_undo(args):
    cfg = load_config()
    with open(args.file, newline="", encoding="utf-8-sig") as handle:
        origin = {row["message_id"]: row["folder"] for row in csv.DictReader(handle)}
    proton = open_proton(cfg)
    require_move(proton)
    review = cfg["review_folder"]
    found = [(uid.decode(), origin[message_id(h)])
             for uid, _, h in fetch_headers(proton, all_uids(proton, review), "MESSAGE-ID")
             if message_id(h) in origin]
    ok(proton.select(quote(review)), f"Opening {review}")
    for uid, folder in found:
        move(proton, review, uid, folder)
    proton.logout()
    print(f"Moved {len(found)} emails back.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("setup").set_defaults(run=cmd_setup)
    sub.add_parser("check").set_defaults(run=cmd_check)
    sub.add_parser("dry-run").set_defaults(run=cmd_dry_run)
    apply = sub.add_parser("apply")
    apply.add_argument("--limit", type=int, help="move at most this many emails, for testing")
    apply.add_argument("--max-moves", type=int, help="stop if more emails than this would move")
    apply.set_defaults(run=cmd_apply)
    undo = sub.add_parser("undo")
    undo.add_argument("file")
    undo.set_defaults(run=cmd_undo)
    args = parser.parse_args()
    try:
        args.run(args)
    except (Stop, imaplib.IMAP4.error, OSError) as error:
        sys.exit(f"STOPPED: {error}")


if __name__ == "__main__":
    main()