"""The undo command."""
from .config import load_config
from .imap import TRASH, all_uids, fetch_headers, move, open_for_writing, open_proton, require_move
from .messages import message_id
from .report import read_csv


def cmd_undo(args):
    cfg = load_config()
    origin = {row["message_id"]: row["folder"] for row in read_csv(args.file)}
    proton = open_proton(cfg)
    require_move(proton)
    found = [(uid.decode(), origin[message_id(h)])
             for uid, _, h in fetch_headers(proton, all_uids(proton, TRASH), "MESSAGE-ID")
             if message_id(h) in origin]
    open_for_writing(proton, TRASH)
    for uid, folder in found:
        move(proton, TRASH, uid, folder)
    proton.logout()
    print(f"Moved {len(found)} emails back.")
