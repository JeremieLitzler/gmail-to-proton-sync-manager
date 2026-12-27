"""Which emails are trashed in or absent from Gmail, and moving them to Proton's Trash."""
from datetime import datetime, timedelta, timezone
from email import message_from_bytes, policy
from email.message import Message
from email.utils import getaddresses
from typing import NamedTuple

from .config import Stop
from .imap import (SENT, TRASH, all_uids, fetch, fetch_headers, folders_to_scan, gmail_all_mail, gmail_folder,
                   kept_folders, move, open_for_writing, open_gmail,
                   read_folder)
from .labels import mirrored_labels, uids_by_id
from .messages import ADDRESS_HEADERS, HEADER_FIELDS, RECIPIENT_HEADERS, message_id, normalise, text
from .progress import progress, say
from .report import Action, append_csv

# The counts of the report, in print order. Captions are formatted with the config.
CAPTIONS = {"scanned": "Scanned in Proton", "in_gmail": "Still in Gmail (kept)",
            "trashed": "In Gmail's Trash (removed)",
            "in_spam": "In Gmail's Spam (kept)",
            "not_via_gmail": "Did not come through Gmail (kept)",
            "also_sent_to_proton": "Also sent to a Proton address (kept)",
            "same_id_stays": "Same Message-ID as an email that stays (kept)",
            "recent": "Newer than {grace_days} days (kept)",
            "no_id": "No Message-ID (kept)", "absent": "Absent from Gmail"}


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


class ProtonEmail(NamedTuple):
    folder: str
    uid: bytes
    date: datetime  # or None
    headers: Message
    mid: str  # or None
    via_gmail: bool  # the Gmail address is on it
    to_proton: bool  # a Proton address is in To or Cc

    @property
    def came_through(self):
        return self.via_gmail and not self.to_proton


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


def report_row(action, email):
    return {"action": action, "labels": [], "folder": email.folder, "uid": email.uid.decode(),
            "date": email.date.isoformat() if email.date else "", "from": text(email.headers.get("From")),
            "subject": text(email.headers.get("Subject")), "message_id": email.mid}


def addresses_in(headers, names):
    values = [str(v) for name in names for v in headers.get_all(name, [])]
    return {normalise(a) for _, a in getaddresses(values) if "@" in a}


def scan(proton, cfg):
    """Return the ProtonEmail of every email in the folders to scan."""
    gmail = normalise(cfg["gmail"])
    own = {normalise(a) for a in cfg["proton_addresses"]}
    return [ProtonEmail(folder, uid, date, headers, message_id(headers),
                        gmail in addresses_in(headers, ADDRESS_HEADERS),
                        bool(addresses_in(headers, RECIPIENT_HEADERS) & own))
            for folder in folders_to_scan(proton, cfg)
            for uid, date, headers in read_folder(proton, folder, HEADER_FIELDS)]


def classify(email, gmail_ids, trashed_ids, spam_ids, stays, cutoff):
    """Return the CAPTIONS key of one email. "trashed" and "absent" mean it moves."""
    if not email.mid:
        return "no_id"
    if email.mid in trashed_ids and email.came_through and email.mid not in stays:  # asked for: no grace delay
        return "trashed"
    if email.mid in gmail_ids:
        return "in_gmail"
    if email.mid in spam_ids:
        return "in_spam"
    if not email.via_gmail:
        return "not_via_gmail"
    if email.to_proton:
        return "also_sent_to_proton"
    if email.mid in stays:
        return "same_id_stays"
    if email.date is None or email.date > cutoff:
        return "recent"
    return "absent"


def compare(cfg, proton, gmail_ids, trashed_ids, spam_ids):
    cutoff = datetime.now(timezone.utc) - timedelta(days=cfg["grace_days"])
    # Label folders only tell Message-IDs apart, so one native or kept email holds back all with its Message-ID.
    stays = set()
    for folder in kept_folders(proton, cfg):
        stays |= uids_by_id(proton, folder).keys()
    # Read every folder before deciding: the email that stays may be in a later one.
    emails = scan(proton, cfg)
    stays |= {email.mid for email in emails if email.mid and not email.came_through}
    stats = dict.fromkeys(CAPTIONS, 0)
    removals, labellable = [], []
    for email in emails:
        verdict = classify(email, gmail_ids, trashed_ids, spam_ids, stays, cutoff)
        stats["scanned"] += 1
        stats[verdict] += 1
        if verdict in ("trashed", "absent"):
            removals.append(report_row(Action.REMOVE, email))
        elif verdict == "in_gmail" and email.came_through:
            labellable.append(report_row(Action.LABEL, email))
    # A label comes off every email with the Message-ID, the copy in Sent included.
    return Comparison(stats, removals, labellable, stays | spam_ids | uids_by_id(proton, SENT).keys())


def remove(proton, removals, log):
    current, done = None, 0
    count_moved = progress(len(removals), "emails moved to Trash")
    for row in removals:
        if row["folder"] != current:
            current = row["folder"]
            open_for_writing(proton, current)
        # Check again that this UID is still the same email.
        found = list(fetch_headers(proton, [row["uid"].encode()], "MESSAGE-ID"))
        if len(found) != 1 or message_id(found[0][2]) != row["message_id"]:
            say(f"  Skipped, changed since the scan: {row['subject']}")
            append_csv(log, [{**row, "action": Action.SKIPPED, "labels": []}])  # so that undo leaves it
        else:
            move(proton, current, row["uid"], TRASH)
            done += 1
        count_moved(1)
    return done
