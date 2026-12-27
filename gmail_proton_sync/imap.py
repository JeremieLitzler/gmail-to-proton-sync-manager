"""Gmail and Proton Bridge connections and folders."""
import imaplib
import re
import shutil
import ssl
import sys
from datetime import datetime
from email import message_from_bytes, policy

from .config import Stop, password

imaplib._MAXLINE = 50_000_000  # large mailboxes return very long UID lists

BATCH = 200
# Only INBOX, Archive and your own folders are scanned.
SCAN_ROOTS = ("INBOX", "Archive")
TRASH = "Trash"  # Proton's Trash, as Bridge names it
SENT = "Sent"  # Proton's Sent, as Bridge names it
WIDTH = 80  # of a progress line, on a terminal wide enough
step = ""  # the progress of the change step under way, which the read counter repeats


def ok(response, action):
    status, data = response
    if status != "OK":
        raise Stop(f"{action} failed: {data}")
    return data


def quote(name):
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def list_folders(conn):
    folders = []
    for line in ok(conn.list(), "Listing folders"):
        if not isinstance(line, bytes):
            continue
        match = re.match(r'\(([^()]*)\) (?:"(?:[^"\\]|\\.)*"|NIL) (.+)$', line.decode("utf-8", "replace"))
        if match:
            flags, name = match.groups()
            if name.startswith('"'):
                name = re.sub(r"\\(.)", r"\1", name[1:-1])
            folders.append((flags.lower().split(), name))
    return folders


def all_uids(conn, folder):
    count = int(ok(conn.select(quote(folder), readonly=True), f"Opening {folder}")[0])
    data = ok(conn.uid("SEARCH", None, "ALL"), f"Searching {folder}")
    uids = (data[0] or b"").split()
    if len(uids) < count:
        raise Stop(f"{folder}: the server returned {len(uids)} of {count} emails")
    return uids


def batches(items):
    """Cut a list into the chunks of at most BATCH that one command takes."""
    for start in range(0, len(items), BATCH):
        yield items[start:start + BATCH]


def width():
    """WIDTH, or less on a narrow terminal, where a full line would wrap."""
    return min(WIDTH, shutil.get_terminal_size().columns - 1)


def clear_line():
    """Erase the progress line, before the run prints something else or stops."""
    global step
    step = ""
    if sys.stdout.isatty():
        print(" " * width(), end="\r", flush=True)


def say(message):
    """Print a message that can come in the middle of a change step."""
    if sys.stdout.isatty():
        print(" " * width(), end="\r")
    print(message)


def progress(total, done_what, is_step=True):
    """Return a function that adds to a "done of total" line, shown until the total is reached.

    A change step shows its line from the start.
    """
    # Only on a terminal: a scheduled run's log file gets no progress lines.
    shown, done = sys.stdout.isatty(), 0

    def add(count):
        global step
        nonlocal done
        done += count
        if not shown or not total:
            return
        line = f"{done:,} of {total:,} {done_what}"
        if is_step:
            step = line if done < total else ""
        elif step:
            line += f" · {step}"
        # The cursor goes back to the start and the padding covers a longer line.
        size = width()
        print(f"{'  ' + line:<{size}.{size}}", end="\r", flush=True)
        if done >= total:
            print(" " * size, end="\r", flush=True)

    if is_step:
        add(0)
    return add


def counted_batches(uids):
    """batches(), showing how many emails have been read."""
    count_read = progress(len(uids), "emails read", is_step=False) if len(uids) > BATCH else None
    for batch in batches(uids):
        yield batch
        if count_read:
            count_read(len(batch))


def fetch(conn, uids, items):
    """Yield (description, headers) of each email, asking for "items" in one FETCH per batch."""
    for batch in counted_batches(uids):
        chunk = b",".join(batch).decode()
        data = ok(conn.uid("FETCH", chunk, f"(UID INTERNALDATE {items})"), "Reading headers")
        before = b""  # the part of a description that came before a literal, e.g. a label name
        for i, item in enumerate(data):
            if not isinstance(item, tuple):
                continue
            meta = before + item[0]
            if not re.search(rb"BODY\[HEADER[^\]]*\] \{\d+\}$", item[0]):
                value = item[1].decode("utf-8", "replace")
                before = meta[:meta.rindex(b"{")] + quote(value).encode()
                continue
            before = b""
            if i + 1 < len(data) and isinstance(data[i + 1], bytes):
                meta += b" " + data[i + 1]
            yield meta, item[1]


def fetch_headers(conn, uids, fields):
    """Yield (uid, internal date, headers)."""
    for meta, raw in fetch(conn, uids, f"BODY.PEEK[HEADER.FIELDS ({fields})]"):
        uid = re.search(rb"\bUID (\d+)", meta)
        if not uid:
            raise Stop("The server sent an email without a UID")
        stamp = re.search(rb'INTERNALDATE "([^"]+)"', meta)
        date = datetime.strptime(stamp[1].decode().strip(), "%d-%b-%Y %H:%M:%S %z") if stamp else None
        yield uid[1], date, message_from_bytes(raw, policy=policy.compat32)


def read_folder(conn, folder, fields):
    """Return [(uid, internal date, headers)] of a whole folder, or stop if it cannot be read completely."""
    uids = all_uids(conn, folder)
    emails = list(fetch_headers(conn, uids, fields))
    if len(emails) < len(uids):
        raise Stop(f"{folder}: the server returned only {len(emails)} of {len(uids)} emails")
    return emails


def open_gmail(cfg):
    conn = imaplib.IMAP4_SSL(cfg["gmail_host"], cfg["gmail_port"],
                             ssl_context=ssl.create_default_context(), timeout=120)
    conn.login(cfg["gmail"], password("gmail", cfg["gmail"]))
    return conn


def open_proton(cfg):
    if cfg["bridge_host"] not in ("127.0.0.1", "localhost", "::1"):
        raise Stop("bridge_host must be this computer")
    # Bridge uses a self-signed certificate. The traffic never leaves this computer.
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    conn = imaplib.IMAP4(cfg["bridge_host"], cfg["bridge_port"], timeout=300)
    conn.starttls(ssl_context=context)
    conn.login(cfg["bridge_user"], password("bridge", cfg["bridge_user"]))
    return conn


def gmail_folder(conn, flag, label):
    """Find a Gmail system folder by its flag, as its name depends on the account's language."""
    for flags, name in list_folders(conn):
        if flag in flags:
            return name
    raise Stop(f'Gmail "{label}" is hidden. In Gmail: Settings > Labels > {label} > Show in IMAP.')


def gmail_all_mail(conn):
    return gmail_folder(conn, "\\all", "All Mail")


def kept_folders(conn, cfg):
    keep = cfg["keep_folder"]
    return [name for flags, name in list_folders(conn)
            if "\\noselect" not in flags and (name == keep or name.startswith(keep + "/"))]


def folders_to_scan(conn, cfg):
    keep = cfg["keep_folder"]
    return [name for flags, name in list_folders(conn)
            if "\\noselect" not in flags
            and (name.upper() == "INBOX" or name in SCAN_ROOTS or name.startswith("Folders/"))
            and name != keep and not name.startswith(keep + "/")]


def open_for_writing(conn, folder):
    ok(conn.select(quote(folder)), f"Opening {folder}")


def move(conn, source, uid, target):
    ok(conn.uid("MOVE", uid, quote(target)), f"Moving an email from {source}")


def copy(conn, source, uids, target):
    ok(conn.uid("COPY", uids, quote(target)), f"Copying an email from {source}")


def require_move(conn):
    ok(conn.noop(), "Checking Bridge")
    capabilities = b" ".join(ok(conn.capability(), "Reading capabilities")).upper().split()
    if b"MOVE" not in capabilities:
        raise Stop("This Bridge version does not support MOVE. Update Bridge.")
