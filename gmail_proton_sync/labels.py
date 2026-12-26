"""Gmail labels and the Proton labels that mirror them."""
import base64
import re

from .config import Stop
from .imap import BATCH, all_uids, copy, fetch_headers, list_folders, ok, open_for_writing, quote
from .messages import message_id

ROOT = "Labels/"  # Bridge shows Proton labels as folders under this one
MIRRORED = ROOT + "Gmail:"
ASTRING = r'"(?:[^"\\]|\\.)*"|[^\s()"]+'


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
    uids = all_uids(proton, folder)
    found, seen = {}, 0
    for uid, _, headers in fetch_headers(proton, uids, "MESSAGE-ID"):
        seen += 1
        found.setdefault(message_id(headers), []).append(uid.decode())
    if seen < len(uids):
        raise Stop(f"{folder}: the server returned only {seen} of {len(uids)} emails")
    return found


def add_labels(proton, folder, uids_by_label):
    """Copy emails of one folder into label folders: they keep their folder and UID."""
    open_for_writing(proton, folder)
    for label, uids in uids_by_label.items():
        for start in range(0, len(uids), BATCH):
            copy(proton, folder, ",".join(uids[start:start + BATCH]), label)


def remove_label(proton, label, mids):
    """Take a label off emails. Return the Message-IDs that had it."""
    found = uids_by_id(proton, label)
    had = mids & found.keys()
    uids = [uid for mid in had for uid in found[mid]]
    open_for_writing(proton, label)
    for start in range(0, len(uids), BATCH):
        chunk = ",".join(uids[start:start + BATCH])
        ok(proton.uid("STORE", chunk, "+FLAGS", "(\\Deleted)"), f"Removing {readable(label)}")
        ok(proton.uid("EXPUNGE", chunk), f"Removing {readable(label)}")
    return had


def delete_label(proton, label):
    """Delete a label if no email carries it. Return whether it did."""
    if all_uids(proton, label):
        return False
    proton.unselect()
    ok(proton.delete(quote(label)), f"Deleting the label {readable(label)}")
    return True


def create_label(proton, label):
    ok(proton.create(quote(label)), f"Creating the label {readable(label)}")
