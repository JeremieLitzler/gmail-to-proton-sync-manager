"""The undo command."""
import json

from .config import load_config
from .imap import TRASH, all_uids, fetch_headers, move, open_for_writing, open_proton, require_move
from .labels import add_labels, create_label, proton_labels, remove_label, uids_by_id
from .messages import message_id
from .report import read_csv


def cmd_undo(args):
    cfg = load_config()
    rows = read_csv(args.file)
    # Logs from before labels were mirrored have neither an action nor labels.
    skipped = {(row["folder"], row["uid"]) for row in rows if row.get("action") == "skipped"}
    removals = [row for row in rows if row.get("action") in (None, "remove")
                and (row["folder"], row["uid"]) not in skipped]
    origins = {}  # one folder per logged removal, in the order they moved
    for row in removals:
        origins.setdefault(row["message_id"], []).append(row["folder"])
    proton = open_proton(cfg)
    require_move(proton)
    found = [(uid.decode(), origins[message_id(h)].pop(0))
             for uid, _, h in fetch_headers(proton, all_uids(proton, TRASH), "MESSAGE-ID")
             if origins.get(message_id(h))]
    open_for_writing(proton, TRASH)
    for uid, folder in found:
        move(proton, TRASH, uid, folder)
    print(f"Moved {len(found)} emails back.")
    restore_labels(proton, rows, removals)
    added = {}
    for row in rows:
        if row.get("action") == "label":
            for label in json.loads(row["labels"]):
                added.setdefault(label, set()).add(row["message_id"])
    unlabelled = set()
    for label in added.keys() & proton_labels(proton):  # one deleted since has nothing to remove
        unlabelled |= remove_label(proton, label, added[label])
    print(f"Removed labels from {len(unlabelled)} emails.")
    proton.logout()


def restore_labels(proton, rows, removals):
    """Recreate deleted labels, and give emails the labels that were removed from them or lost in Trash.

    Every logged email found in its folder gets them, so a second undo after a crash finishes the job.
    """
    unlabelled = [row for row in rows if row.get("action") == "unlabel"]
    labelled = [row for row in removals + unlabelled if json.loads(row.get("labels") or "[]")]
    needed = {label for row in rows if row.get("action") in ("remove", "unlabel", "delete-label")
              for label in json.loads(row["labels"] or "[]")}
    for label in sorted(needed - proton_labels(proton)):
        create_label(proton, label)
    for folder in dict.fromkeys(row["folder"] for row in labelled):
        uids = uids_by_id(proton, folder)
        uids_by_label = {}
        for row in labelled:
            if row["folder"] == folder:
                for label in json.loads(row["labels"]):
                    uids_by_label.setdefault(label, []).extend(uids.get(row["message_id"], []))
        add_labels(proton, folder, uids_by_label)
