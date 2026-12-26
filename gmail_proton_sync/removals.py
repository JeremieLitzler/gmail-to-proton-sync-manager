"""The dry-run and apply commands: move trashed and absent emails to Trash, and mirror Gmail's labels."""
import json
from datetime import datetime, timedelta, timezone
from email import message_from_bytes, policy
from email.utils import getaddresses
from functools import partial

from .config import Stop, load_config
from .imap import (SENT, TRASH, all_uids, fetch, fetch_headers, folders_to_scan, gmail_all_mail, gmail_folder, kept_folders, move,
                   open_for_writing, open_gmail, open_proton, require_move)
from .labels import (MIRRORED, add_labels, create_label, delete_label, mirrored_labels, proton_labels,
                     readable, remove_label, uids_by_id)
from .messages import ADDRESS_HEADERS, HEADER_FIELDS, RECIPIENT_HEADERS, message_id, normalise, text
from .report import append_csv, write_csv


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


def addresses_in(headers, names):
    values = [str(v) for name in names for v in headers.get_all(name, [])]
    return {normalise(a) for _, a in getaddresses(values) if "@" in a}


def compare(cfg, proton, gmail_ids, trashed_ids, spam_ids):
    gmail = normalise(cfg["gmail"])
    own = {normalise(a) for a in cfg["proton_addresses"]}
    cutoff = datetime.now(timezone.utc) - timedelta(days=cfg["grace_days"])
    stats = dict.fromkeys(("scanned", "in_gmail", "trashed", "in_spam", "absent", "not_via_gmail",
                           "also_sent_to_proton", "same_id_stays", "recent", "no_id"), 0)
    removals, labellable = [], []
    # Label folders only tell Message-IDs apart, so one native or kept email holds back all with its Message-ID.
    stays, emails = set(), []
    for folder in kept_folders(proton, cfg):
        stays |= uids_by_id(proton, folder).keys()
    # Read every folder before deciding: the email that stays may be in a later one.
    for folder in folders_to_scan(proton, cfg):
        for uid, date, headers in fetch_headers(proton, all_uids(proton, folder), HEADER_FIELDS):
            mid = message_id(headers)
            addresses = addresses_in(headers, ADDRESS_HEADERS)
            to_proton = bool(addresses_in(headers, RECIPIENT_HEADERS) & own)
            came_through = gmail in addresses and not to_proton
            if mid and not came_through:
                stays.add(mid)
            emails.append((folder, uid, date, headers, mid, addresses, to_proton, came_through))
    for folder, uid, date, headers, mid, addresses, to_proton, came_through in emails:
        stats["scanned"] += 1
        if not mid:
            stats["no_id"] += 1
        elif mid in trashed_ids and came_through and mid not in stays:  # asked for: no grace delay
            stats["trashed"] += 1
            removals.append(report_row("remove", folder, uid, date, headers, mid))
        elif mid in gmail_ids:
            stats["in_gmail"] += 1
            if came_through:
                labellable.append(report_row("label", folder, uid, date, headers, mid))
        elif mid in spam_ids:
            stats["in_spam"] += 1
        elif gmail not in addresses:
            stats["not_via_gmail"] += 1
        elif to_proton:
            stats["also_sent_to_proton"] += 1
        elif mid in stays:
            stats["same_id_stays"] += 1
        elif date is None or date > cutoff:
            stats["recent"] += 1
        else:
            stats["absent"] += 1
            removals.append(report_row("remove", folder, uid, date, headers, mid))
    # A label comes off every email with the Message-ID, the copy in Sent included.
    return stats, removals, labellable, stays | spam_ids | uids_by_id(proton, SENT).keys()


def label_changes(proton, labellable, gmail_labels, keeps_labels):
    """Return (rows of the emails whose labels differ from Gmail's, {label folder: {Message-ID: UIDs}} as read).

    Each row gets the labels to add in "labels" and those to remove in "drop".
    """
    members = {label: uids_by_id(proton, label) for label in sorted(proton_labels(proton))}
    for row in labellable:
        mid = row["message_id"]
        has = {label for label, mids in members.items() if mid in mids}
        row["labels"] = sorted(gmail_labels[mid] - has)
        row["drop"] = [] if mid in keeps_labels else sorted(has - gmail_labels[mid])
    return [row for row in labellable if row["labels"] or row["drop"]], members


def emptied_labels(changes, members, labellable, gmail_labels):
    """Return the mirrored labels no email will carry once "changes" are made."""
    wanted = set().union(*(gmail_labels[row["message_id"]] for row in labellable))
    dropped = {}
    for row in changes:
        for label in row["drop"]:
            dropped.setdefault(label, set()).add(row["message_id"])
    return [label for label, mids in members.items() if label.startswith(MIRRORED)
            and label not in wanted and mids.keys() <= dropped.get(label, set())]


def deletion_rows(labels):
    return [{"action": "delete-label", "labels": [label], "from": "", "subject": ""} for label in labels]


def log_rows(changes):
    """Split each changed email into a "label" row and an "unlabel" row."""
    rows = []
    for change in changes:
        row = {key: value for key, value in change.items() if key != "drop"}
        if change["labels"]:
            rows.append(row)
        if change["drop"]:
            rows.append({**row, "action": "unlabel", "labels": change["drop"]})
    return rows


def analyse(cfg, proton):
    print("Reading Gmail...")
    gmail_ids, trashed_ids, spam_ids, total, gmail_labels = read_gmail(cfg)
    print(f"Gmail has {total} emails. Reading Proton...")
    stats, removals, labellable, keeps_labels = compare(cfg, proton, gmail_ids, trashed_ids, spam_ids)
    captions = {"scanned": "Scanned in Proton", "in_gmail": "Still in Gmail (kept)",
              "trashed": "In Gmail's Trash (removed)",
              "in_spam": "In Gmail's Spam (kept)",
              "not_via_gmail": "Did not come through Gmail (kept)",
              "also_sent_to_proton": "Also sent to a Proton address (kept)",
              "same_id_stays": "Same Message-ID as an email that stays (kept)",
              "recent": f"Newer than {cfg['grace_days']} days (kept)",
              "no_id": "No Message-ID (kept)", "absent": "Absent from Gmail"}
    for key, caption in captions.items():
        print(f"  {caption}: {stats[key]}")
    changes, members = label_changes(proton, labellable, gmail_labels, keeps_labels)
    print(f"  Emails to get labels: {sum(bool(row['labels']) for row in changes)}")
    print(f"  Emails to lose labels: {sum(bool(row['drop']) for row in changes)}")
    find_emptied_labels = partial(emptied_labels, members=members, labellable=labellable, gmail_labels=gmail_labels)
    print(f"  Labels to delete: {len(find_emptied_labels(changes))}")
    return stats, removals, changes, members, find_emptied_labels


def cmd_dry_run(_):
    cfg = load_config()
    proton = open_proton(cfg)
    _, removals, changes, _, find_emptied_labels = analyse(cfg, proton)
    proton.logout()
    rows = removals + [{**row, "labels": ", ".join(map(readable, row["labels"]))}
                       for row in log_rows(changes) + deletion_rows(find_emptied_labels(changes))]
    print(f"Nothing was changed. Report: {write_csv('dry-run', rows)}")


def cmd_apply(args):
    cfg = load_config()
    proton = open_proton(cfg)
    require_move(proton)
    stats, removals, changes, members, find_emptied_labels = analyse(cfg, proton)
    if removals and not (stats["in_gmail"] or stats["trashed"] or stats["in_spam"]):
        raise Stop("No Proton email matched Gmail, so the Message-IDs are probably different. Nothing moved.")
    if args.limit is not None:
        removals = removals[:args.limit]
        changes = changes[:args.limit - len(removals)]
    cap = cfg["max_moves"] if args.max_moves is None else args.max_moves
    if len(removals) > cap:
        raise Stop(f"{len(removals)} emails would move, above the limit of {cap}. Nothing moved. "
                   f"If the dry run looks right, add --max-moves {len(removals)}")
    deletions = find_emptied_labels(changes)  # after --limit: a label stays while an email left out still has it
    if not (removals or changes or deletions):
        print("Nothing to change.")
        return
    if removals:
        # A removed email loses its labels when it leaves Trash, so undo needs all of them.
        for row in removals:
            row["labels"] = sorted(label for label, mids in members.items() if row["message_id"] in mids)
    # Written first, so undo works after a crash.
    rows = log_rows(changes)
    additions = [row for row in rows if row["action"] == "label"]
    log = write_csv("applied", [{**row, "labels": json.dumps(row["labels"])} for row in removals + rows + deletion_rows(deletions)])
    done = remove(proton, removals, log)
    unlabelled = unlabel_emails(proton, [row for row in rows if row["action"] == "unlabel"])
    deleted = sum(delete_label(proton, label) for label in deletions)
    labelled = label_emails(proton, additions)
    proton.logout()
    print(f"Moved {done} emails to Trash. Added labels to {labelled} emails. "
          f"Removed labels from {unlabelled} emails. Deleted {deleted} labels. Log: {log}")


def remove(proton, removals, log):
    current, done = None, 0
    for row in removals:
        if row["folder"] != current:
            current = row["folder"]
            open_for_writing(proton, current)
        # Check again that this UID is still the same email.
        found = list(fetch_headers(proton, [row["uid"].encode()], "MESSAGE-ID"))
        if len(found) != 1 or message_id(found[0][2]) != row["message_id"]:
            print(f"  Skipped, changed since the scan: {row['subject']}")
            append_csv(log, [{**row, "action": "skipped", "labels": "[]"}])  # so that undo leaves it
            continue
        move(proton, current, row["uid"], TRASH)
        done += 1
    return done


def unlabel_emails(proton, rows):
    by_label = {}
    for row in rows:
        for label in row["labels"]:
            by_label.setdefault(label, set()).add(row["message_id"])
    done = set()
    for label, mids in by_label.items():
        done |= remove_label(proton, label, mids)
    return len(done)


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
