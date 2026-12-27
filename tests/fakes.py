"""In-memory stand-ins for the Gmail and Proton Bridge IMAP servers."""
import imaplib
import re


def email(mid="<a@sender.example>", subject="Hello", to="me.test@gmail.com",
          sender="shop@sender.example", date="01-Jan-2020 10:00:00 +0000", labels=()):
    # A came-through-Gmail email carries the Proton address in these, whoever it was addressed to.
    headers = [f"{name}: me@proton.example" for name in ("Delivered-To", "X-Original-To", "X-Forwarded-To")]
    headers += [f"From: {sender}", f"To: {to}", f"Subject: {subject}"]
    if mid:
        headers.append(f"Message-ID: {mid}")
    # labels: Gmail only, as they appear on the wire inside X-GM-LABELS (...)
    return {"date": date, "headers": ("\r\n".join(headers) + "\r\n\r\n").encode(), "labels": labels}


def unquote(name):
    return re.sub(r"\\(.)", r"\1", name[1:-1])


class FakeMailbox:
    """Proton labels are the "Labels/..." folders, which hold the same email objects as the others."""

    def __init__(self, folders, flags=None, capabilities="IMAP4rev1 MOVE"):
        self.folders, self.flags = {}, flags or {}
        self.capabilities = capabilities
        self.next_uid = 1
        self.selected, self.writable = None, False
        self.opened_for_writing = []
        self.hidden_from_search = 0
        self.hidden_from_fetch = 0  # emails a FETCH silently leaves out
        self.hidden_folder = None  # limit the two above to this folder
        for name, emails in folders.items():
            self.folders[name] = {}
            for item in emails:
                self._add(name, item)

    def _add(self, folder, item):
        self.folders[folder][str(self.next_uid)] = item
        self.next_uid += 1

    def subjects(self):
        """Folder name -> subjects, the externally visible state."""
        return {name: sorted(re.search(rb"Subject: (.*?)\r\n", e["headers"])[1].decode()
                             for e in emails.values())
                for name, emails in self.folders.items()}

    def login(self, user, password):
        return "OK", [b""]

    def starttls(self, ssl_context=None):
        return "OK", [b""]

    def logout(self):
        return "BYE", [b""]

    def noop(self):
        return "OK", [b""]

    def capability(self):
        return "OK", [self.capabilities.encode()]

    def list(self):
        return "OK", [f'({self.flags.get(name, "")}) "/" "{name}"'.encode() for name in self.folders]

    def create(self, name):
        if len(unquote(name).removeprefix("Labels/")) > 100:  # Proton's limit
            return "NO", [b"Name too long"]
        self.folders[unquote(name)] = {}
        return "OK", [b""]

    def delete(self, name):
        assert unquote(name) != self.selected, "deleting the selected mailbox"
        del self.folders[unquote(name)]
        return "OK", [b""]

    def unselect(self):
        self.selected = None
        return "OK", [b""]

    def select(self, name, readonly=False):
        name = unquote(name)
        if name not in self.folders:
            return "NO", [b"no such folder"]
        self.selected, self.writable = name, not readonly
        if not readonly:
            self.opened_for_writing.append(name)
        return "OK", [str(len(self.folders[name])).encode()]

    def uid(self, command, *args):
        emails = self.folders[self.selected]
        hides = self.hidden_folder in (None, self.selected)
        if command == "SEARCH":
            return "OK", [" ".join(list(emails)[self.hidden_from_search if hides else 0:]).encode()]
        if command == "FETCH":
            data = []
            wanted = [u for u in args[0].split(",") if u in emails]
            for uid in wanted[:len(wanted) - (self.hidden_from_fetch if hides else 0)]:
                item = emails[uid]
                meta = f'1 (UID {uid} INTERNALDATE "{item["date"]}"'.encode()
                if "X-GM-LABELS" in args[1]:
                    meta += b" X-GM-LABELS ("
                    for i, label in enumerate(item["labels"]):
                        meta += b" " if i else b""
                        if isinstance(label, bytes):  # the server may send a name as a literal
                            data.append((meta + b"{%d}" % len(label), label))
                            meta = b""
                        else:
                            meta += label.encode()
                    meta += b")"
                meta += b" BODY[HEADER.FIELDS (MESSAGE-ID)] {%d}" % len(item["headers"])
                data += [(meta, item["headers"]), b")"]
            return "OK", data
        if command == "MOVE":
            target = unquote(args[1])
            if not self.writable or target not in self.folders:
                return "NO", [b"cannot move"]
            item = emails.pop(args[0], None)
            if item is None:  # as IMAP does: a UID that is gone is ignored
                return "OK", [b""]
            self._add(target, item)
            if self.selected == "Trash":  # as Bridge does: leaving Trash loses the labels
                for name, labelled in self.folders.items():
                    if name.startswith("Labels/"):
                        self.folders[name] = {u: e for u, e in labelled.items() if e is not item}
            return "OK", [b""]
        if command == "COPY":
            target = unquote(args[1])
            if target not in self.folders:
                return "NO", [b"cannot copy"]
            for uid in args[0].split(","):
                if all(e is not emails[uid] for e in self.folders[target].values()):
                    self._add(target, emails[uid])
            return "OK", [b""]
        if command == "STORE":
            assert self.writable and args[1:] == ("+FLAGS", "(\\Deleted)")
            self.deleted = set(args[0].split(","))
            return "OK", [b""]
        if command == "EXPUNGE":
            assert self.writable
            for uid in set(args[0].split(",")) & self.deleted:
                emails.pop(uid, None)
            return "OK", [b""]
        raise AssertionError(f"unexpected IMAP command {command}")
