#!/usr/bin/env python3
"""Move Proton emails that were trashed in Gmail, or came through Gmail but are
no longer there, to Proton's Trash, and mirror Gmail's labels on the others. No email
is permanently deleted, and Gmail is opened read-only.

An email with a Proton address in To or Cc is native, and never counts as came
through Gmail. Proton's Sent folder is only read: an email with the same Message-ID
as one there loses no label.

Commands:
  setup            ask for addresses and passwords (passwords go to the OS keychain)
  check            test both connections and list the folders to be scanned
  dry-run          write a CSV report of what would change, change nothing
  apply            move the emails to Trash and mirror the labels
  undo FILE.csv    reverse the changes listed in an "applied" CSV, skipped removals excepted
"""
import argparse
import imaplib
import sys

from gmail_proton_sync.apply import cmd_apply, cmd_dry_run
from gmail_proton_sync.check import cmd_check
from gmail_proton_sync.config import Stop
from gmail_proton_sync.progress import clear_line
from gmail_proton_sync.setup import cmd_setup
from gmail_proton_sync.undo import cmd_undo


def count(value):
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("must be 0 or more")
    return number


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("setup").set_defaults(run=cmd_setup)
    sub.add_parser("check").set_defaults(run=cmd_check)
    sub.add_parser("dry-run").set_defaults(run=cmd_dry_run)
    apply = sub.add_parser("apply")
    apply.add_argument("--limit", type=count, help="change at most this many emails, for testing")
    apply.add_argument("--max-moves", type=count, help="stop if more emails than this would move")
    apply.set_defaults(run=cmd_apply)
    undo = sub.add_parser("undo")
    undo.add_argument("file")
    undo.set_defaults(run=cmd_undo)
    args = parser.parse_args()
    try:
        args.run(args)
    except KeyboardInterrupt:
        clear_line()
        raise
    except (Stop, imaplib.IMAP4.error, OSError) as error:
        clear_line()
        sys.exit(f"STOPPED: {error}")


if __name__ == "__main__":
    main()
