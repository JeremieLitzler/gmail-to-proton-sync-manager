"""The check command."""
from .config import load_config
from .imap import all_uids, folders_to_scan, gmail_all_mail, open_gmail, open_proton, require_move
from .removals import read_trash_and_spam


def cmd_check(_):
    cfg = load_config()
    gmail = open_gmail(cfg)
    name = gmail_all_mail(gmail)
    print(f"Gmail OK: {len(all_uids(gmail, name))} emails in {name}")
    read_trash_and_spam(gmail)
    gmail.logout()
    proton = open_proton(cfg)
    require_move(proton)
    print("Proton OK. Folders to scan:")
    for folder in folders_to_scan(proton, cfg):
        print(f"  {folder}: {len(all_uids(proton, folder))} emails")
    proton.logout()
