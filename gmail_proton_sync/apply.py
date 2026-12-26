"""The dry-run and apply commands: removals and labels together."""
import json
from collections import Counter
from functools import partial
from typing import Callable, NamedTuple

from .config import Stop, load_config
from .imap import open_proton, require_move
from .labels import (delete_label, deletion_rows, emptied_labels, label_changes, label_emails, log_rows, readable,
                     unlabel_emails)
from .removals import compare, read_gmail, remove
from .report import Action, write_csv


class Analysis(NamedTuple):
    stats: dict
    removals: list
    changes: list
    members: dict  # label folder: {Message-ID: UIDs}
    find_emptied_labels: Callable  # changes > labels to delete


def analyse(cfg, proton):
    print("Reading Gmail...")
    gmail = read_gmail(cfg)
    print(f"Gmail has {gmail.total} emails. Reading Proton...")
    stats, removals, labellable, keeps_labels = compare(cfg, proton, gmail.ids, gmail.trashed_ids, gmail.spam_ids)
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
    changes, members = label_changes(proton, labellable, gmail.labels, keeps_labels)
    print(f"  Emails to get labels: {sum(bool(row['labels']) for row in changes)}")
    print(f"  Emails to lose labels: {sum(bool(row['drop']) for row in changes)}")
    find_emptied_labels = partial(emptied_labels, members=members, labellable=labellable, gmail_labels=gmail.labels)
    print(f"  Labels to delete: {len(find_emptied_labels(changes))}")
    return Analysis(stats, removals, changes, members, find_emptied_labels)


def within_limit(rows, limit):
    """At most "limit" rows, all or none of each Message-ID: labels come off by Message-ID."""
    sizes = Counter(row["message_id"] for row in rows)
    chosen = set()
    for mid, size in sizes.items():
        if size <= limit:
            chosen.add(mid)
            limit -= size
    return [row for row in rows if row["message_id"] in chosen]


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
        raise Stop("No Proton email has a counterpart in Gmail, so the Message-IDs are probably different. Nothing moved.")
    if args.limit is not None:
        removals = within_limit(removals, args.limit)
        changes = within_limit(changes, args.limit - len(removals))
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
    additions = [row for row in rows if row["action"] == Action.LABEL]
    log = write_csv("applied", [{**row, "labels": json.dumps(row["labels"])} for row in removals + rows + deletion_rows(deletions)])
    done = remove(proton, removals, log)
    unlabelled = unlabel_emails(proton, [row for row in rows if row["action"] == Action.UNLABEL])
    deleted = sum(delete_label(proton, label) for label in deletions)
    labelled = label_emails(proton, additions)
    proton.logout()
    print(f"Moved {done} emails to Trash. Added labels to {labelled} emails. "
          f"Removed labels from {unlabelled} emails. Deleted {deleted} labels. Log: {log}")
