"""Gmail labels and the Proton labels that mirror them."""
import base64
import re
from functools import partial
from typing import NamedTuple

from .config import Stop
from .imap import all_uids, batches, change, copy, fetch_headers, list_folders, open_for_writing, quote, read_folder
from .messages import message_id
from .progress import progress, say, timed
from .report import Action

ROOT = "Labels/"  # Bridge shows Proton labels as folders under this one
MIRRORED = ROOT + "Gmail:"
ASTRING = r'"(?:[^"\\]|\\.)*"|[^\s()"]+'


class LabelChanges(NamedTuple):
    changes: list  # rows of the emails to relabel
    members: dict  # label folder: {Message-ID: UIDs}


def group_by_label(pairs):
    """Turn (labels, values) pairs into {label: [values]}."""
    grouped = {}
    for labels, values in pairs:
        for label in labels:
            grouped.setdefault(label, []).extend(values)
    return grouped


def mirrored_labels(meta):
    """Return the Proton label folders for the X-GM-LABELS of one fetched Gmail email.

    Names stay in the IMAP encoding (modified UTF-7), which Gmail and Bridge share and which has no "/".
    """
    found = re.search(r'X-GM-LABELS \(((?:"(?:[^"\\]|\\.)*"|[^()"])*)\)', meta.decode("utf-8", "replace"))
    if not found:
        raise Stop("Gmail sent an email without its labels")
    names = (re.sub(r"\\(.)", r"\1", n[1:-1]) if n.startswith('"') else n for n in re.findall(ASTRING, found[1]))
    # Gmail's own states (Inbox, Starred, Important...) start with a backslash.
    return {MIRRORED + name.replace("/", ":") for name in names if not name.startswith("\\")}


def readable(folder):
    """The label name of a label folder, decoded from modified UTF-7."""
    def decode(part):
        if not part[1]:
            return "&"
        return base64.b64decode(part[1].replace(",", "/") + "===").decode("utf-16-be", "replace")

    return re.sub(r"&([^-]*)-", decode, folder.removeprefix(ROOT))


def proton_labels(proton):
    return {name for flags, name in list_folders(proton) if name.startswith(ROOT) and "\\noselect" not in flags}


def uids_by_id(proton, folder):
    """Return {Message-ID: [UIDs]} of a Proton folder, or stop if it cannot be read completely.

    Emails without a Message-ID are under None, so an empty result means an empty folder.
    """
    found = {}
    for uid, _, headers in read_folder(proton, folder, "MESSAGE-ID"):
        found.setdefault(message_id(headers), []).append(uid.decode())
    return found


def add_labels(proton, folder, uids_by_label, count_added=lambda count: None):
    """Copy emails of one folder into label folders: they keep their folder and UID."""
    open_for_writing(proton, folder)
    for label, uids in uids_by_label.items():
        for batch in batches(uids):
            copy(proton, folder, ",".join(batch), label)
            count_added(len(batch))


def mark_and_expunge(proton, uids):
    """Take the selected label off emails. Both commands go again together after a server error."""
    status, data = proton.uid("STORE", uids, "+FLAGS", "(\\Deleted)")
    return proton.uid("EXPUNGE", uids) if status == "OK" else (status, data)


def remove_label(proton, label, mids, count_taken_off):
    """Take a label off emails. Return the Message-IDs that had it."""
    found = uids_by_id(proton, label)
    had = mids & found.keys()
    open_for_writing(proton, label)
    count_taken_off(0)  # reading the label may have cleared the line
    # Cut by Message-ID, not by UID, so that the count reaches its total.
    for batch in batches(sorted(mids)):
        for uids in batches([uid for mid in batch for uid in found.get(mid, [])]):
            chunk = ",".join(uids)
            change(f"Removing {readable(label)}", partial(mark_and_expunge, proton, chunk))
        count_taken_off(len(batch))
    return had


def remove_labels(proton, mids_by_label, count_taken_off=lambda count: None):
    """Take labels off emails. Return the Message-IDs that had one."""
    return set().union(*(remove_label(proton, label, set(mids), count_taken_off) for label, mids in mids_by_label.items()))


def delete_label(proton, label):
    """Delete a label if no email carries it. Return whether it did."""
    if all_uids(proton, label):
        return False
    proton.unselect()
    change(f"Deleting the label {readable(label)}", lambda: proton.delete(quote(label)),
           done=lambda: label not in proton_labels(proton))
    return True


def delete_labels(proton, labels):
    """delete_label() each label. Return how many were deleted."""
    deleted, count_deleted = 0, progress(len(labels), "labels deleted")
    for label in labels:
        deleted += delete_label(proton, label)
        count_deleted(1)
    return deleted


def create_label(proton, label):
    change(f"Creating the label {readable(label)}", lambda: proton.create(quote(label)),
           done=lambda: label in proton_labels(proton))


def create_or_skip(proton, label):
    """Create a label. Return False if Proton refuses it, such as a name over 100 characters."""
    try:
        create_label(proton, label)
    except Stop as error:
        say(f"  Skipped the label {readable(label)}: {error}")
        return False
    return True


def label_changes(proton, labellable, gmail_labels, keeps_labels):
    """Return the LabelChanges: the rows of the emails whose labels differ from Gmail's, and the labels as read.

    Each row gets the labels to add in "labels" and those to remove in "drop".
    """
    members = {label: uids_by_id(proton, label) for label in sorted(proton_labels(proton))}
    for row in labellable:
        mid = row["message_id"]
        has = {label for label, mids in members.items() if mid in mids}
        row["labels"] = sorted(gmail_labels[mid] - has)
        row["drop"] = [] if mid in keeps_labels else sorted(has - gmail_labels[mid])
    return LabelChanges([row for row in labellable if row["labels"] or row["drop"]], members)


def emptied_labels(changes, members, labellable, gmail_labels):
    """Return the mirrored labels no email will carry once "changes" are made."""
    wanted = set().union(*(gmail_labels[row["message_id"]] for row in labellable))
    dropped = group_by_label((row["drop"], [row["message_id"]]) for row in changes)
    return [label for label, mids in members.items() if label.startswith(MIRRORED)
            and label not in wanted and mids.keys() <= set(dropped.get(label, []))]


def deletion_rows(labels):
    return [{"action": Action.DELETE_LABEL, "labels": [label], "from": "", "subject": ""} for label in labels]


def log_rows(changes):
    """Split each changed email into an Action.LABEL row and an Action.UNLABEL row."""
    rows = []
    for change in changes:
        row = {key: value for key, value in change.items() if key != "drop"}
        if change["labels"]:
            rows.append(row)
        if change["drop"]:
            rows.append({**row, "action": Action.UNLABEL, "labels": change["drop"]})
    return rows


def unlabel_emails(proton, rows):
    mids_by_label = group_by_label((row["labels"], [row["message_id"]]) for row in rows)
    total = sum(len(set(mids)) for mids in mids_by_label.values())
    return len(remove_labels(proton, mids_by_label, progress(total, "labels taken off")))


def label_emails(proton, additions):
    refused = set()
    new = sorted({label for row in additions for label in row["labels"]} - proton_labels(proton))
    with timed("create labels"):
        count_created = progress(len(new), "labels created")
        for label in new:
            if not create_or_skip(proton, label):
                refused.add(label)
            count_created(1)
    done = 0
    with timed("add labels to emails"):
        count_added = progress(sum(len(row["labels"]) for row in additions), "labels added to emails")
        for folder in dict.fromkeys(row["folder"] for row in additions):
            rows = [row for row in additions if row["folder"] == folder]
            open_for_writing(proton, folder)
            # Check again that these UIDs are still the same emails.
            now = {uid.decode(): message_id(headers) for uid, _, headers in
                   fetch_headers(proton, [row["uid"].encode() for row in rows], "MESSAGE-ID")}
            unchanged = []
            for row in rows:
                if now.get(row["uid"]) != row["message_id"]:
                    say(f"  Skipped, changed since the scan: {row['subject']}")
                    continue
                unchanged.append((set(row["labels"]) - refused, [row["uid"]]))
            done += sum(bool(labels) for labels, _ in unchanged)
            # Skipped emails and refused labels count too, so that the count reaches its total.
            count_added(sum(len(row["labels"]) for row in rows) - sum(len(labels) for labels, _ in unchanged))
            add_labels(proton, folder, group_by_label(unchanged), count_added)
    return done
