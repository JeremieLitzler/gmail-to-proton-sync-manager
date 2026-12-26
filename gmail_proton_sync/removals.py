"""The dry-run and apply commands: move trashed and absent emails to Trash, and add Gmail's labels."""
import json
from datetime import datetime, timedelta, timezone
from email import message_from_bytes, policy
from email.utils import getaddresses

from .config import Stop, load_config
from .imap import (TRASH, all_uids, fetch, fetch_headers, folders_to_scan, gmail_all_mail, gmail_folder, move,
                   open_for_writing, open_gmail, open_proton, require_move)
from .labels import add_labels, create_label, mirrored_labels, proton_labels, readable, uids_by_id
from .messages import ADDRESS_HEADERS, HEADER_FIELDS, message_id, normalise, text
from .report import write_csv


def read_ids(conn, folder, labels=None):
    """Return (Message-IDs, number of emails) of a Gmail folder, or stop if it cannot be read completely.

    Given a dict as "labels", also fill it with {Message-ID: mirrored labels}.
    """
    try:
        uids = all_uids(conn, folder)
        ids, seen = set(), 0
        items = "BODY.PEEK[HEADER.FIELDS (MESSAGE-ID)]" + ("" if labels is None else " X-GM-LABELS")
        for meta, raw in fetch(conn, uids, items):
            seen += 1
            mid = message_id(message_from_bytes(raw, policy=policy.compat32))
            if mid:
                ids.add(mid)
                if labels is not None:
                    labels.setdefault(mid, set()).update(mirrored_labels(meta))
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
        labels = {}
        ids, total = read_ids(conn, gmail_all_mail(conn), labels)
        if not ids:
            raise Stop("Gmail returned no emails")
        trashed, spam = read_trash_and_spam(conn)
        return ids, trashed, spam, total, labels
    finally:
        conn.logout()


def report_row(action, folder, uid, date, headers, mid):
    return {"action": action, "labels": [], "folder": folder, "uid": uid.decode(), "date": date.isoformat() if date else "",
            "from": text(headers.get("From")), "subject": text(headers.get("Subject")), "message_id": mid}


def compare(cfg, proton, gmail_ids, trashed_ids, spam_ids, gmail_labels):
    gmail = normalise(cfg["gmail"])
    own = {normalise(a) for a in cfg["proton_addresses"]}
    cutoff = datetime.now(timezone.utc) - timedelta(days=cfg["grace_days"])
    stats = dict.fromkeys(("scanned", "in_gmail", "trashed", "in_spam", "absent", "not_via_gmail",
                           "also_sent_to_proton", "recent", "no_id"), 0)
    removals, labellable = [], []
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
                removals.append(report_row("remove", folder, uid, date, headers, mid))
            elif mid in gmail_ids:
                stats["in_gmail"] += 1
                if gmail in addresses and not addresses & own and gmail_labels.get(mid):
                    labellable.append(report_row("label", folder, uid, date, headers, mid))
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
                removals.append(report_row("remove", folder, uid, date, headers, mid))
    return stats, removals, labellable


def missing_labels(proton, labellable, gmail_labels):
    """Return (rows of the emails lacking a label, {label folder: its Message-IDs} as read)."""
    existing = proton_labels(proton)
    wanted = set().union(*(gmail_labels[row["message_id"]] for row in labellable))
    members = {label: uids_by_id(proton, label).keys() for label in sorted(wanted & existing)}
    for row in labellable:
        row["labels"] = sorted(label for label in gmail_labels[row["message_id"]]
                               if row["message_id"] not in members.get(label, ()))
    return [row for row in labellable if row["labels"]], members


def analyse(cfg, proton):
    print("Reading Gmail...")
    gmail_ids, trashed_ids, spam_ids, total, gmail_labels = read_gmail(cfg)
    print(f"Gmail has {total} emails. Reading Proton...")
    stats, removals, labellable = compare(cfg, proton, gmail_ids, trashed_ids, spam_ids, gmail_labels)
    labels = {"scanned": "Scanned in Proton", "in_gmail": "Still in Gmail (kept)",
              "trashed": "In Gmail's Trash (removed)",
              "in_spam": "In Gmail's Spam (kept)",
              "not_via_gmail": "Did not come through Gmail (kept)",
              "also_sent_to_proton": "Also sent to a Proton address (kept)",
              "recent": f"Newer than {cfg['grace_days']} days (kept)",
              "no_id": "No Message-ID (kept)", "absent": "Absent from Gmail"}
    for key, label in labels.items():
        print(f"  {label}: {stats[key]}")
    additions, members = missing_labels(proton, labellable, gmail_labels)
    print(f"  Emails to get labels: {len(additions)}")
    return stats, removals, additions, members


def cmd_dry_run(_):
    cfg = load_config()
    proton = open_proton(cfg)
    _, removals, additions, _ = analyse(cfg, proton)
    proton.logout()
    rows = removals + [{**row, "labels": ", ".join(map(readable, row["labels"]))} for row in additions]
    print(f"Nothing was changed. Report: {write_csv('dry-run', rows)}")


def cmd_apply(args):
    cfg = load_config()
    proton = open_proton(cfg)
    require_move(proton)
    stats, removals, additions, members = analyse(cfg, proton)
    if removals and not (stats["in_gmail"] or stats["trashed"] or stats["in_spam"]):
        raise Stop("No Proton email matched Gmail, so the Message-IDs are probably different. Nothing moved.")
    if args.limit is not None:
        removals = removals[:args.limit]
        additions = additions[:args.limit - len(removals)]
    cap = cfg["max_moves"] if args.max_moves is None else args.max_moves
    if len(removals) > cap:
        raise Stop(f"{len(removals)} emails would move, above the limit of {cap}. Nothing moved. "
                   f"If the dry run looks right, add --max-moves {len(removals)}")
    if not (removals or additions):
        print("Nothing to change.")
        return
    if removals:
        # A removed email loses its labels when it leaves Trash, so undo needs all of them.
        for label in sorted(proton_labels(proton)):
            if label not in members:
                members[label] = uids_by_id(proton, label).keys()
        for row in removals:
            row["labels"] = sorted(label for label, mids in members.items() if row["message_id"] in mids)
    # Written first, so undo works after a crash.
    log = write_csv("applied", [{**row, "labels": json.dumps(row["labels"])} for row in removals + additions])
    done = remove(proton, removals)
    labelled = label_emails(proton, additions)
    proton.logout()
    print(f"Moved {done} emails to Trash. Added labels to {labelled} emails. Log: {log}")


def remove(proton, removals):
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
    return done


def label_emails(proton, additions):
    for label in sorted({label for row in additions for label in row["labels"]} - proton_labels(proton)):
        create_label(proton, label)
    done = 0
    for folder in dict.fromkeys(row["folder"] for row in additions):
        rows = [row for row in additions if row["folder"] == folder]
        open_for_writing(proton, folder)
        # Check again that these UIDs are still the same emails.
        now = {uid.decode(): message_id(headers) for uid, _, headers in
               fetch_headers(proton, [row["uid"].encode() for row in rows], "MESSAGE-ID")}
        uids_by_label = {}
        for row in rows:
            if now.get(row["uid"]) != row["message_id"]:
                print(f"  Skipped, changed since the scan: {row['subject']}")
                continue
            done += 1
            for label in row["labels"]:
                uids_by_label.setdefault(label, []).append(row["uid"])
        add_labels(proton, folder, uids_by_label)
    return done
