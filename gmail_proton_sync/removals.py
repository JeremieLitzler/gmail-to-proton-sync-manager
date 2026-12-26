"""Which emails are trashed in or absent from Gmail, and moving them to Proton's Trash."""
from datetime import datetime, timedelta, timezone
from email import message_from_bytes, policy
from email.utils import getaddresses
from typing import NamedTuple

from .config import Stop
from .imap import (SENT, TRASH, all_uids, fetch, fetch_headers, folders_to_scan, gmail_all_mail, gmail_folder,
                   kept_folders, move, open_for_writing, open_gmail,
                   read_folder)
from .labels import mirrored_labels, uids_by_id
from .messages import ADDRESS_HEADERS, HEADER_FIELDS, RECIPIENT_HEADERS, message_id, normalise, text
from .report import Action, append_csv


class FolderRead(NamedTuple):
    ids: set  # Message-IDs
    total: int  # emails


class TrashAndSpam(NamedTuple):
    trashed_ids: set
    spam_ids: set


class GmailRead(NamedTuple):
    ids: set  # Message-IDs in All Mail
    trashed_ids: set
    spam_ids: set
    total: int
    labels: dict  # Message-ID: mirrored labels


class Comparison(NamedTuple):
    stats: dict
    removals: list
    labellable: list
    keeps_labels: set  # Message-IDs


def read_ids(conn, folder, labels=None):
    """Return the FolderRead of a Gmail folder, or stop if it cannot be read completely.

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
    return FolderRead(ids, seen)


def read_trash_and_spam(conn):
    return TrashAndSpam(*(read_ids(conn, gmail_folder(conn, flag, label)).ids
                          for flag, label in (("\\trash", "Trash"), ("\\junk", "Spam"))))


def read_gmail(cfg):
    conn = open_gmail(cfg)
    try:
        labels = {}
        ids, total = read_ids(conn, gmail_all_mail(conn), labels)
        if not ids:
            raise Stop("Gmail returned no emails")
        trashed, spam = read_trash_and_spam(conn)
        return GmailRead(ids, trashed, spam, total, labels)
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
        for uid, date, headers in read_folder(proton, folder, HEADER_FIELDS):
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
            removals.append(report_row(Action.REMOVE, folder, uid, date, headers, mid))
        elif mid in gmail_ids:
            stats["in_gmail"] += 1
            if came_through:
                labellable.append(report_row(Action.LABEL, folder, uid, date, headers, mid))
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
            removals.append(report_row(Action.REMOVE, folder, uid, date, headers, mid))
    # A label comes off every email with the Message-ID, the copy in Sent included.
    return Comparison(stats, removals, labellable, stays | spam_ids | uids_by_id(proton, SENT).keys())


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
            append_csv(log, [{**row, "action": Action.SKIPPED, "labels": "[]"}])  # so that undo leaves it
            continue
        move(proton, current, row["uid"], TRASH)
        done += 1
    return done
