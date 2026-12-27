"""The undo command."""
from .config import load_config
from .imap import TRASH, all_uids, fetch_headers, move, open_for_writing, open_proton, require_move
from .labels import add_labels, create_label, group_by_label, proton_labels, remove_labels, uids_by_id
from .messages import message_id
from .progress import timed
from .report import Action, labels_of, read_csv


def cmd_undo(args):
    cfg = load_config()
    rows = read_csv(args.file)
    # Logs from before labels were mirrored have neither an action nor labels.
    skipped = {(row["folder"], row["uid"]) for row in rows if row.get("action") == Action.SKIPPED}
    removals = [row for row in rows if row.get("action") in (None, Action.REMOVE)
                and (row["folder"], row["uid"]) not in skipped]
    origins = {}  # one folder per logged removal, in the order they moved
    for row in removals:
        origins.setdefault(row["message_id"], []).append(row["folder"])
    proton = open_proton(cfg)
    require_move(proton)
    with timed("read Proton's Trash"):
        found = [(uid.decode(), origins[message_id(h)].pop(0))
                 for uid, _, h in fetch_headers(proton, all_uids(proton, TRASH), "MESSAGE-ID")
                 if origins.get(message_id(h))]
    with timed("move emails back"):
        open_for_writing(proton, TRASH)
        for uid, folder in found:
            move(proton, TRASH, uid, folder)
    print(f"Moved {len(found)} emails back.")
    with timed("restore labels"):
        restore_labels(proton, rows, removals)
    with timed("remove added labels"):
        added = group_by_label((labels_of(row), [row["message_id"]])
                               for row in rows if row.get("action") == Action.LABEL)
        existing = proton_labels(proton)  # a label deleted since has nothing to remove
        unlabelled = remove_labels(proton, {label: mids for label, mids in added.items() if label in existing})
    print(f"Removed labels from {len(unlabelled)} emails.")
    proton.logout()


def restore_labels(proton, rows, removals):
    """Recreate deleted labels, and give emails the labels that were removed from them or lost in Trash.

    Every logged email found in its folder gets them, so a second undo after a crash finishes the job.
    """
    unlabelled = [row for row in rows if row.get("action") == Action.UNLABEL]
    labelled = [row for row in removals + unlabelled if labels_of(row)]
    needed = {label for row in rows if row.get("action") in (Action.REMOVE, Action.UNLABEL, Action.DELETE_LABEL)
              for label in labels_of(row)}
    for label in sorted(needed - proton_labels(proton)):
        create_label(proton, label)
    for folder in dict.fromkeys(row["folder"] for row in labelled):
        uids = uids_by_id(proton, folder)
        add_labels(proton, folder, group_by_label((labels_of(row), uids.get(row["message_id"], []))
                                                  for row in labelled if row["folder"] == folder))
