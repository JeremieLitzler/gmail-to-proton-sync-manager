"""The dry-run and apply commands: find trashed and absent emails and move them to Trash."""
from datetime import datetime, timedelta, timezone
from email.utils import getaddresses

from .config import Stop, load_config
from .imap import (TRASH, all_uids, fetch_headers, folders_to_scan, gmail_all_mail, gmail_folder, move, open_for_writing,
                   open_gmail, open_proton, require_move)
from .messages import ADDRESS_HEADERS, HEADER_FIELDS, message_id, normalise, text
from .report import write_csv


def read_ids(conn, folder):
    """Return (Message-IDs, number of emails) of a Gmail folder, or stop if it cannot be read completely."""
    try:
        uids = all_uids(conn, folder)
        ids, seen = set(), 0
        for _, _, headers in fetch_headers(conn, uids, "MESSAGE-ID"):
            seen += 1
            mid = message_id(headers)
            if mid:
                ids.add(mid)
        if seen < len(uids):
            raise Stop(f"{folder}: Gmail returned only {seen} of {len(uids)} emails")
    except Stop as error:
        raise Stop(f"{error}. Run the command again. If it keeps happening, in Gmail: Settings > "
                   "Forwarding and POP/IMAP > do not limit the number of messages in an IMAP folder.")
    return ids, seen


def read_trash_and_spam(conn):
    """Return (trashed Message-IDs, Message-IDs in Spam)."""
    return tuple(read_ids(conn, gmail_folder(conn, flag, label))[0]
                 for flag, label in (("\\trash", "Trash"), ("\\junk", "Spam")))


def read_gmail(cfg):
    conn = open_gmail(cfg)
    try:
        ids, total = read_ids(conn, gmail_all_mail(conn))
        if not ids:
            raise Stop("Gmail returned no emails")
        trashed, spam = read_trash_and_spam(conn)
        return ids, trashed, spam, total
    finally:
        conn.logout()


def report_row(folder, uid, date, headers, mid):
    return {"folder": folder, "uid": uid.decode(), "date": date.isoformat() if date else "",
            "from": text(headers.get("From")), "subject": text(headers.get("Subject")), "message_id": mid}


def compare(cfg, proton, gmail_ids, trashed_ids, spam_ids):
    gmail = normalise(cfg["gmail"])
    own = {normalise(a) for a in cfg["proton_addresses"]}
    cutoff = datetime.now(timezone.utc) - timedelta(days=cfg["grace_days"])
    stats = dict.fromkeys(("scanned", "in_gmail", "trashed", "in_spam", "absent", "not_via_gmail",
                           "also_sent_to_proton", "recent", "no_id"), 0)
    removals = []
    for folder in folders_to_scan(proton, cfg):
        for uid, date, headers in fetch_headers(proton, all_uids(proton, folder), HEADER_FIELDS):
            stats["scanned"] += 1
            mid = message_id(headers)
            values = [str(v) for h in ADDRESS_HEADERS for v in headers.get_all(h, [])]
            addresses = {normalise(a) for _, a in getaddresses(values) if "@" in a}
            if not mid:
                stats["no_id"] += 1
            elif mid in trashed_ids:  # asked for: no grace delay, whoever it was also sent to
                stats["trashed"] += 1
                removals.append(report_row(folder, uid, date, headers, mid))
            elif mid in gmail_ids:
                stats["in_gmail"] += 1
            elif mid in spam_ids:
                stats["in_spam"] += 1
            elif gmail not in addresses:
                stats["not_via_gmail"] += 1
            elif addresses & own:
                stats["also_sent_to_proton"] += 1
            elif date is None or date > cutoff:
                stats["recent"] += 1
            else:
                stats["absent"] += 1
                removals.append(report_row(folder, uid, date, headers, mid))
    return stats, removals


def analyse(cfg, proton):
    print("Reading Gmail...")
    gmail_ids, trashed_ids, spam_ids, total = read_gmail(cfg)
    print(f"Gmail has {total} emails. Reading Proton...")
    stats, removals = compare(cfg, proton, gmail_ids, trashed_ids, spam_ids)
    labels = {"scanned": "Scanned in Proton", "in_gmail": "Still in Gmail (kept)",
              "trashed": "In Gmail's Trash (removed)",
              "in_spam": "In Gmail's Spam (kept)",
              "not_via_gmail": "Did not come through Gmail (kept)",
              "also_sent_to_proton": "Also sent to a Proton address (kept)",
              "recent": f"Newer than {cfg['grace_days']} days (kept)",
              "no_id": "No Message-ID (kept)", "absent": "Absent from Gmail"}
    for key, label in labels.items():
        print(f"  {label}: {stats[key]}")
    return stats, removals


def cmd_dry_run(_):
    cfg = load_config()
    proton = open_proton(cfg)
    _, removals = analyse(cfg, proton)
    proton.logout()
    print(f"Nothing was changed. Report: {write_csv('dry-run', removals)}")


def cmd_apply(args):
    cfg = load_config()
    proton = open_proton(cfg)
    require_move(proton)
    stats, removals = analyse(cfg, proton)
    if removals and not (stats["in_gmail"] or stats["trashed"] or stats["in_spam"]):
        raise Stop("No Proton email matched Gmail, so the Message-IDs are probably different. Nothing moved.")
    if args.limit is not None:
        removals = removals[:args.limit]
    cap = cfg["max_moves"] if args.max_moves is None else args.max_moves
    if len(removals) > cap:
        raise Stop(f"{len(removals)} emails would move, above the limit of {cap}. Nothing moved. "
                   f"If the dry run looks right, add --max-moves {len(removals)}")
    if not removals:
        print("Nothing to move.")
        return
    log = write_csv("applied", removals)  # written first, so undo works after a crash
    current, done = None, 0
    for row in removals:
        if row["folder"] != current:
            current = row["folder"]
            open_for_writing(proton, current)
        # Check again that this UID is still the same email.
        found = list(fetch_headers(proton, [row["uid"].encode()], "MESSAGE-ID"))
        if len(found) != 1 or message_id(found[0][2]) != row["message_id"]:
            print(f"  Skipped, changed since the scan: {row['subject']}")
            continue
        move(proton, current, row["uid"], TRASH)
        done += 1
    proton.logout()
    print(f"Moved {done} emails to Trash. Log: {log}")
