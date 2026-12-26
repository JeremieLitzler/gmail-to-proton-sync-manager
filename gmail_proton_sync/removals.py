"""The dry-run and apply commands: find absent emails and move them out."""
import csv
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses

from . import config
from .config import Stop, load_config
from .imap import (all_uids, fetch_headers, folders_to_scan, gmail_all_mail, list_folders, move, ok,
                   open_gmail, open_proton, quote, require_move)
from .messages import ADDRESS_HEADERS, HEADER_FIELDS, message_id, normalise, text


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
    path = config.BASE / f"{kind}-{datetime.now():%Y%m%d-%H%M%S}.csv"
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, ["folder", "uid", "date", "from", "subject", "message_id"])
        writer.writeheader()
        for row in rows:
            writer.writerow({**row, "from": safe_cell(row["from"]), "subject": safe_cell(row["subject"])})
    return path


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
