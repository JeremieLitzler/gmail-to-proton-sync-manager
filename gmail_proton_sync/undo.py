"""The undo command."""
import csv

from .config import load_config
from .imap import all_uids, fetch_headers, move, ok, open_proton, quote, require_move
from .messages import message_id


def cmd_undo(args):
    cfg = load_config()
    with open(args.file, newline="", encoding="utf-8-sig") as handle:
        origin = {row["message_id"]: row["folder"] for row in csv.DictReader(handle)}
    proton = open_proton(cfg)
    require_move(proton)
    review = cfg["review_folder"]
    found = [(uid.decode(), origin[message_id(h)])
             for uid, _, h in fetch_headers(proton, all_uids(proton, review), "MESSAGE-ID")
             if message_id(h) in origin]
    ok(proton.select(quote(review)), f"Opening {review}")
    for uid, folder in found:
        move(proton, review, uid, folder)
    proton.logout()
    print(f"Moved {len(found)} emails back.")
