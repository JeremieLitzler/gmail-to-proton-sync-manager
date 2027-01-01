import contextlib
import csv
import imaplib
import io
import json
import sys
import tempfile
import types
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import sync
from gmail_proton_sync import config
from tests.fakes import FakeMailbox, email

KEEP = "Folders/Keep in Proton"
CONFIG = {"gmail": "me.test@gmail.com", "bridge_user": "me@proton.example",
          "proton_addresses": ["me@proton.example"]}


class CommandTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.keychain = {("proton-gmail-cleanup", "gmail:me.test@gmail.com"): "gmail-secret",
                         ("proton-gmail-cleanup", "bridge:me@proton.example"): "bridge-secret"}
        keyring = types.SimpleNamespace(
            get_password=lambda service, key: self.keychain.get((service, key)),
            set_password=lambda service, key, value: self.keychain.__setitem__((service, key), value))
        for patcher in (mock.patch.dict(sys.modules, {"keyring": keyring}),
                        mock.patch.object(config, "BASE", self.base),
                        mock.patch.object(config, "CONFIG", self.base / "config.json")):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.configure()
        self.mailboxes(gmail=[email("<kept@sender.example>", "Still in Gmail")],
                       INBOX=[email("<kept@sender.example>", "Still in Gmail"),
                              email("<gone@sender.example>", "Gone")])

    def configure(self, **changes):
        (self.base / "config.json").write_text(json.dumps({**CONFIG, **changes}), encoding="utf-8")

    def mailboxes(self, gmail, trash=(), spam=(), **proton):
        """Proton folders are keyword arguments: "_" is a space, "__" a "/"."""
        self.gmail = FakeMailbox({"INBOX": [], "[Gmail]/All Mail": gmail,
                                  "[Gmail]/Trash": trash, "[Gmail]/Spam": spam},
                                 flags={"[Gmail]/All Mail": "\\HasNoChildren \\All",
                                        "[Gmail]/Trash": "\\HasNoChildren \\Trash",
                                        "[Gmail]/Spam": "\\HasNoChildren \\Junk"})
        self.proton = FakeMailbox({"Trash": [], "Sent": [], **{name.replace("__", "/").replace("_", " "): emails
                                                for name, emails in proton.items()}})
        self.gmail_before = self.gmail.subjects()

    def run_command(self, *args, terminal=False):
        """Return (printed output, stop message or None)."""
        def connect(fake):
            factory = lambda *a, **k: fake
            factory.error = imaplib.IMAP4.error
            return factory

        out, stopped = io.StringIO(), None
        out.isatty = lambda: terminal
        with mock.patch("imaplib.IMAP4_SSL", connect(self.gmail)), \
                mock.patch("imaplib.IMAP4", connect(self.proton)), \
                mock.patch.object(sys, "argv", ["sync.py", *args]), contextlib.redirect_stdout(out):
            try:
                sync.main()
            except SystemExit as exit_:
                stopped = str(exit_.code)
        self.assertEqual(self.gmail.subjects(), self.gmail_before, "Gmail must not change")
        self.assertEqual(self.gmail.opened_for_writing, [], "Gmail must be read-only")
        return out.getvalue(), stopped

    def report(self, kind):
        paths = list(self.base.glob(f"{kind}-*.csv"))
        if not paths:
            return None
        with paths[0].open(newline="", encoding="utf-8-sig") as handle:
            return list(csv.DictReader(handle))


class Timing(CommandTest):
    def test_prints_and_logs_the_time_of_each_step(self):
        out, stopped = self.run_command("apply")
        self.assertIsNone(stopped)
        logged = (self.base / "timing.log").read_text(encoding="utf-8").splitlines()
        steps = ["read Gmail", "read and compare Proton", "compare labels", "move emails to Trash",
                 "take labels off", "delete labels", "create labels", "add labels to emails"]
        self.assertEqual([line.split(" ", 3)[3].rsplit(":", 1)[0] for line in logged], steps)
        for step in steps:
            self.assertIn(f"Time, {step}: ", out)

    def test_does_not_time_a_step_that_fails(self):
        with mock.patch.object(self.gmail, "login", side_effect=OSError("connection lost")):
            out, stopped = self.run_command("apply")
        self.assertEqual(stopped, "STOPPED: connection lost")
        self.assertNotIn("Time, ", out)
        self.assertFalse((self.base / "timing.log").exists())


class Setup(CommandTest):
    def setUp(self):
        super().setUp()
        (self.base / "config.json").unlink()
        self.keychain.clear()

    def answer(self, *answers):
        for patcher in (mock.patch("builtins.input", side_effect=answers),
                        mock.patch("getpass.getpass", side_effect=["abcd efgh", " bridge pass "])):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_saves_settings_and_puts_passwords_in_the_keychain(self):
        self.answer("new@gmail.com", "me@proton.example", "alias@proton.example, ", "")
        _, stopped = self.run_command("setup")
        self.assertIsNone(stopped)
        saved = json.loads((self.base / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["proton_addresses"], ["alias@proton.example", "me@proton.example"])
        self.assertEqual((saved["bridge_port"], saved["grace_days"], saved["max_moves"]), (1143, 7, 50))
        self.assertEqual(self.keychain, {("proton-gmail-cleanup", "gmail:new@gmail.com"): "abcdefgh",
                                         ("proton-gmail-cleanup", "bridge:me@proton.example"): "bridge pass"})

    def test_refuses_the_gmail_address_as_a_proton_address(self):
        self.answer("new@gmail.com", "me@proton.example", "n.ew+x@gmail.com", "")
        _, stopped = self.run_command("setup")
        self.assertIn("Do not list your Gmail address", stopped)
        self.assertFalse((self.base / "config.json").exists())
        self.assertEqual(self.keychain, {})


class Check(CommandTest):
    def test_lists_only_the_scanned_folders(self):
        self.mailboxes(gmail=[email()], INBOX=[email()], Archive=[], Sent=[email()], Trash=[email()],
                       Folders__Work=[email(), email("<b@sender.example>")],
                       Folders__Keep_in_Proton=[email()])
        out, stopped = self.run_command("check")
        self.assertIsNone(stopped)
        self.assertEqual(out.splitlines(), [
            "Gmail OK: 1 emails in [Gmail]/All Mail", "Proton OK. Folders to scan:",
            "  INBOX: 1 emails", "  Archive: 0 emails", "  Folders/Work: 2 emails"])

    def test_stops_when_all_mail_is_hidden(self):
        self.gmail.flags = {}
        self.assertIn('"All Mail" is hidden', self.run_command("check")[1])

    def test_stops_when_bridge_cannot_move(self):
        self.proton.capabilities = "IMAP4rev1"
        self.assertIn("does not support MOVE", self.run_command("check")[1])


class SafetyStops(CommandTest):
    def assert_apply_stops(self, message):
        before = self.proton.subjects()
        _, stopped = self.run_command("apply")
        self.assertTrue(stopped.startswith("STOPPED: "), stopped)
        self.assertIn(message, stopped)
        self.assertEqual(self.proton.subjects(), before)
        self.assertIsNone(self.report("applied"))

    def test_not_configured(self):
        (self.base / "config.json").unlink()
        self.assert_apply_stops("No config.json yet")

    def test_no_saved_password(self):
        self.keychain.clear()
        self.assert_apply_stops("No saved bridge password")

    def test_bridge_on_another_computer(self):
        self.configure(bridge_host="mail.example")
        self.assert_apply_stops("bridge_host must be this computer")

    def test_empty_gmail(self):
        self.mailboxes(gmail=[], INBOX=[email()])
        self.assert_apply_stops("Gmail returned no emails")

    def test_incomplete_gmail_read(self):
        self.gmail.hidden_from_fetch = 1
        self.assert_apply_stops("Gmail returned only 0 of 1 emails")

    def test_incomplete_folder_listing(self):
        self.gmail.hidden_from_search = 1
        self.assert_apply_stops("the server returned 0 of 1 emails")

    def test_incomplete_proton_folder_read(self):
        self.proton.hidden_folder, self.proton.hidden_from_fetch = "INBOX", 1
        self.assert_apply_stops("INBOX: the server returned only 1 of 2 emails")

    def test_bridge_cannot_move(self):
        self.proton.capabilities = "IMAP4rev1"
        self.assert_apply_stops("does not support MOVE")

    def test_no_proton_email_has_a_counterpart(self):
        self.mailboxes(gmail=[email("<other@sender.example>")], INBOX=[email()])
        self.assert_apply_stops("No Proton email has a counterpart in Gmail")

    def test_above_the_maximum(self):
        self.configure(max_moves=0)
        self.assert_apply_stops("above the limit of 0")


class DryRun(CommandTest):
    def test_reports_only_absent_came_through_gmail_emails_and_changes_nothing(self):
        now = datetime.now(timezone.utc).strftime("%d-%b-%Y %H:%M:%S +0000")
        self.mailboxes(
            gmail=[email("<kept@sender.example>")],
            INBOX=[email("<kept@sender.example>", "Still in Gmail"),
                   email("<gone@sender.example>", "=1+1", to="M.e.Test+shop@googlemail.com"),
                   email("<native@sender.example>", "Native", to="me@proton.example"),
                   email("<both@sender.example>", "Both", to="me.test@gmail.com, me+x@proton.example"),
                   email("<new@sender.example>", "Recent", date=now),
                   email(None, "No ID"),
                   email("<x@protonmail.internalid>", "Invented ID")],
            Folders__Keep_in_Proton=[email("<k@sender.example>", "Kept")])
        before = self.proton.subjects()
        out, stopped = self.run_command("dry-run")
        self.assertIsNone(stopped)
        self.assertEqual(self.proton.subjects(), before)
        [row] = self.report("dry-run")
        self.assertEqual((row["folder"], row["subject"], row["message_id"], row["date"]),
                         ("INBOX", "'=1+1", "<gone@sender.example>", "2020-01-01T10:00:00+00:00"))
        for line in ("Scanned in Proton: 7", "Still in Gmail (kept): 1",
                     "Did not come through Gmail (kept): 1", "Also sent to a Proton address (kept): 1",
                     "Newer than 7 days (kept): 1", "No Message-ID (kept): 2", "Absent from Gmail: 1"):
            self.assertIn(line, out)


class TrashAndSpam(CommandTest):
    def test_removes_trashed_came_through_emails_at_once_but_not_kept_or_also_sent_to_proton_ones(self):
        now = datetime.now(timezone.utc).strftime("%d-%b-%Y %H:%M:%S +0000")
        self.mailboxes(
            gmail=[],
            trash=[email("<new@sender.example>"), email("<both@sender.example>"), email("<k@sender.example>")],
            INBOX=[email("<new@sender.example>", "Recent", date=now),
                   email("<both@sender.example>", "Both", to="me.test@gmail.com, me@proton.example")],
            Folders__Keep_in_Proton=[email("<k@sender.example>", "Kept")])
        self.gmail._add("[Gmail]/All Mail", email("<other@sender.example>"))
        self.gmail_before = self.gmail.subjects()
        out, stopped = self.run_command("apply")
        self.assertIsNone(stopped)
        self.assertIn("In Gmail's Trash (removed): 1", out)
        self.assertEqual(self.proton.subjects(),
                         {"INBOX": ["Both"], "Folders/Keep in Proton": ["Kept"], "Sent": [], "Trash": ["Recent"]})


    def test_an_email_that_stays_blocks_removal_of_every_email_with_its_message_id(self):
        both = "me.test@gmail.com, me@proton.example"
        for gmail_side in ("trashed", "absent"):
            with self.subTest(gmail_side):
                ids = ["<both@sender.example>", "<native@sender.example>", "<k@sender.example>"]
                self.mailboxes(
                    gmail=[email("<other@sender.example>")],
                    trash=[email(mid) for mid in ids] if gmail_side == "trashed" else [],
                    INBOX=[email("<other@sender.example>", "Still in Gmail"),
                           email(ids[0], "Also sent"), email(ids[1], "Native too"), email(ids[2], "Kept too")],
                    Folders__Work=[email(ids[0], "To both", to=both),
                                   email(ids[1], "Native", to="me@proton.example")],
                    Folders__Keep_in_Proton=[email(ids[2], "Kept")])
                before = self.proton.subjects()
                out, stopped = self.run_command("apply")
                self.assertIsNone(stopped)
                self.assertEqual(self.proton.subjects(), before)
                self.assertIn("Same Message-ID as an email that stays (kept): 3", out)

    def test_leaves_an_email_in_spam_until_gmail_purges_it(self):
        self.mailboxes(gmail=[email("<kept@sender.example>")], spam=[email("<junk@sender.example>")],
                       INBOX=[email("<kept@sender.example>", "Still in Gmail"),
                              email("<junk@sender.example>", "In spam")])
        out, stopped = self.run_command("apply")
        self.assertIsNone(stopped)
        self.assertIn("In Gmail's Spam (kept): 1", out)
        self.assertEqual(self.proton.subjects()["INBOX"], ["In spam", "Still in Gmail"])

        self.gmail.folders["[Gmail]/Spam"].clear()
        self.gmail_before = self.gmail.subjects()
        self.run_command("apply")
        self.assertEqual(self.proton.subjects()["Trash"], ["In spam"])


    def assert_apply_and_check_stop(self, *messages):
        before = self.proton.subjects()
        for command in ("apply", "check"):
            _, stopped = self.run_command(command)
            for message in messages:
                self.assertIn(message, stopped or "", command)
        self.assertEqual(self.proton.subjects(), before)

    def test_stops_when_trash_or_spam_is_hidden_from_imap(self):
        for label in ("Trash", "Spam"):
            with self.subTest(label):
                self.mailboxes(gmail=[email()], INBOX=[email()])
                del self.gmail.folders[f"[Gmail]/{label}"]
                self.gmail_before = self.gmail.subjects()
                self.assert_apply_and_check_stop(f'"{label}" is hidden', f"Settings > Labels > {label} > Show in IMAP")

    def test_stops_when_trash_or_spam_is_read_incompletely(self):
        for label in ("Trash", "Spam"):
            for hidden in ("hidden_from_search", "hidden_from_fetch"):
                with self.subTest(f"{label} {hidden}"):
                    self.mailboxes(gmail=[email()], trash=[email()], spam=[email()], INBOX=[email()])
                    self.gmail.hidden_folder = f"[Gmail]/{label}"
                    setattr(self.gmail, hidden, 1)
                    self.assert_apply_and_check_stop(f"[Gmail]/{label}: ", "0 of 1 emails", "Run the command again")


class ApplyAndUndo(CommandTest):
    def setUp(self):
        super().setUp()
        self.mailboxes(gmail=[email("<kept@sender.example>")],
                       INBOX=[email("<kept@sender.example>", "Still in Gmail"),
                              email("<one@sender.example>", "One")],
                       Folders__Work=[email("<two@sender.example>", "Two")])
        self.before = self.proton.subjects()

    def test_apply_removes_to_trash_and_undo_puts_back_in_the_original_folder(self):
        out, stopped = self.run_command("apply")
        self.assertIsNone(stopped)
        self.assertIn("Moved 2 emails", out)
        self.assertEqual(self.proton.subjects(),
                         {"INBOX": ["Still in Gmail"], "Folders/Work": [], "Sent": [], "Trash": ["One", "Two"]})
        self.assertEqual([(r["folder"], r["subject"]) for r in self.report("applied")],
                         [("INBOX", "One"), ("Folders/Work", "Two")])

        [log] = self.base.glob("applied-*.csv")
        out, stopped = self.run_command("undo", str(log))
        self.assertIsNone(stopped)
        self.assertIn("Moved 2 emails back.", out)
        self.assertEqual(self.proton.subjects(), self.before)

    def test_skips_and_logs_an_email_that_changed_since_the_scan_and_undo_leaves_it(self):
        select = self.proton.select

        def select_and_swap(name, readonly=False):
            if not readonly and name == '"INBOX"' and "2" in self.proton.folders["INBOX"]:
                self.proton._add("Trash", self.proton.folders["INBOX"]["2"])  # trashed by hand meanwhile
                self.proton.folders["INBOX"]["2"] = email("<swapped@sender.example>", "Swapped")
            return select(name, readonly)

        self.proton.select = select_and_swap
        out, _ = self.run_command("apply")
        self.assertIn("Skipped, changed since the scan: One\n", out)  # no padding in a log
        self.assertIn("Moved 1 emails", out)
        self.assertEqual(self.proton.subjects()["INBOX"], ["Still in Gmail", "Swapped"])
        self.assertEqual([(r["action"], r["subject"]) for r in self.report("applied")],
                         [("remove", "One"), ("remove", "Two"), ("skipped", "One")])

        [log] = self.base.glob("applied-*.csv")
        self.assertIn("Moved 1 emails back.", self.run_command("undo", str(log))[0])
        self.assertEqual(self.proton.subjects()["Trash"], ["One"])

    def test_log_is_complete_before_a_crash_so_undo_works(self):
        uid = self.proton.uid
        moves = []

        def drop_on_second_move(command, *args):
            if command == "MOVE":
                moves.append(args)
                if len(moves) == 2:
                    raise OSError("connection lost")
            return uid(command, *args)

        self.proton.uid = drop_on_second_move
        _, stopped = self.run_command("apply")
        self.assertEqual(stopped, "STOPPED: connection lost")
        self.assertEqual([r["subject"] for r in self.report("applied")], ["One", "Two"])

        self.proton.uid = uid
        [log] = self.base.glob("applied-*.csv")
        self.run_command("undo", str(log))
        self.assertEqual(self.proton.subjects(), self.before)

    def two_with_one_message_id(self):
        self.mailboxes(gmail=[email("<kept@sender.example>")],
                       INBOX=[email("<kept@sender.example>"), email("<same@sender.example>", "In inbox")],
                       Folders__Work=[email("<same@sender.example>", "In work")])
        return self.proton.subjects()

    def test_undo_puts_emails_with_the_same_message_id_back_in_their_own_folders(self):
        before = self.two_with_one_message_id()
        self.run_command("apply")
        [log] = self.base.glob("applied-*.csv")
        self.assertIn("Moved 2 emails back.", self.run_command("undo", str(log))[0])
        self.assertEqual(self.proton.subjects(), before)

    def test_undo_moves_back_no_more_emails_than_the_log_removed(self):
        self.two_with_one_message_id()
        self.run_command("apply")
        self.proton._add("Trash", email("<same@sender.example>", "Trashed by hand"))
        [log] = self.base.glob("applied-*.csv")
        self.assertIn("Moved 2 emails back.", self.run_command("undo", str(log))[0])
        self.assertEqual(self.proton.subjects()["Trash"], ["Trashed by hand"])

    def test_scans_archive(self):
        self.mailboxes(gmail=[email("<kept@sender.example>")],
                       INBOX=[email("<kept@sender.example>")],
                       Archive=[email("<gone@sender.example>", "Archived")])
        self.run_command("apply")
        self.assertEqual(self.proton.subjects()["Trash"], ["Archived"])

    def test_undo_stops_when_bridge_cannot_move(self):
        self.run_command("apply")
        [log] = self.base.glob("applied-*.csv")
        moved = self.proton.subjects()
        self.proton.capabilities = "IMAP4rev1"
        _, stopped = self.run_command("undo", str(log))
        self.assertIn("does not support MOVE", stopped)
        self.assertEqual(self.proton.subjects(), moved)

    def test_limit_moves_all_emails_with_the_same_message_id_or_none(self):
        before = self.two_with_one_message_id()
        self.assertIn("Nothing to change.", self.run_command("apply", "--limit", "1")[0])
        self.assertEqual(self.proton.subjects(), before)
        self.assertIn("Moved 2 emails", self.run_command("apply", "--limit", "2")[0])
        [log] = self.base.glob("applied-*.csv")
        self.run_command("undo", str(log))
        self.assertEqual(self.proton.subjects(), before)

    def test_limit_moves_at_most_that_many(self):
        self.run_command("apply", "--limit", "1")
        self.assertEqual(self.proton.subjects()["Trash"], ["One"])
        self.assertEqual(len(self.report("applied")), 1)

    def test_refuses_negative_limits(self):
        before = self.proton.subjects()
        for option in ("--limit", "--max-moves"):
            with self.subTest(option), contextlib.redirect_stderr(io.StringIO()) as errors:
                self.assertEqual(self.run_command("apply", option, "-1")[1], "2")
                self.assertIn("must be 0 or more", errors.getvalue())
        self.assertEqual(self.proton.subjects(), before)

    def test_max_moves_overrides_the_configured_maximum(self):
        self.configure(max_moves=1)
        _, stopped = self.run_command("apply", "--max-moves", "2")
        self.assertIsNone(stopped)
        self.assertEqual(self.proton.subjects()["Trash"], ["One", "Two"])

    def test_nothing_to_move_creates_no_log(self):
        self.mailboxes(gmail=[email()], INBOX=[email()])
        out, _ = self.run_command("apply")
        self.assertIn("Nothing to change.", out)
        self.assertIsNone(self.report("applied"))

    def test_existing_config_with_a_review_folder_loads_and_that_folder_is_ordinary(self):
        self.configure(review_folder="Folders/Not in Gmail")
        self.mailboxes(gmail=[email("<kept@sender.example>")],
                       INBOX=[email("<kept@sender.example>")],
                       Folders__Not_in_Gmail=[email("<gone@sender.example>", "Parked")])
        _, stopped = self.run_command("apply")
        self.assertIsNone(stopped)
        self.assertEqual(self.proton.subjects()["Trash"], ["Parked"])


class Progress(CommandTest):
    def test_counts_the_emails_read_on_a_terminal_only(self):
        self.mailboxes(gmail=[email("<a@sender.example>"), email("<b@sender.example>")], INBOX=[email("<a@sender.example>")])
        with mock.patch("gmail_proton_sync.imap.BATCH", 1):
            self.assertIn("1 of 2 emails read", self.run_command("dry-run", terminal=True)[0])
            self.assertNotIn("emails read", self.run_command("dry-run")[0])

    def test_counts_the_emails_moved_to_trash_on_a_terminal_only(self):
        for terminal in (True, False):
            with self.subTest(terminal=terminal):
                self.mailboxes(gmail=[email("<kept@sender.example>")],
                               INBOX=[email("<kept@sender.example>"), email("<one@sender.example>"),
                                      email("<two@sender.example>")])
                out = self.run_command("apply", terminal=terminal)[0]
                for line in (f"{done} of 2 emails moved to Trash" for done in (0, 1, 2)):
                    (self.assertIn if terminal else self.assertNotIn)(line, out)

    def test_counts_the_label_changes_on_a_terminal_only(self):
        lines = [f"{done} of 2 {what}" for done in (0, 1, 2)
                 for what in ("labels taken off", "labels deleted", "labels created", "labels added to emails")]
        for terminal in (True, False):
            with self.subTest(terminal=terminal):
                self.mailboxes(gmail=[email("<a@sender.example>", labels=["New", "Newer"])],
                               INBOX=[email("<a@sender.example>")])
                for name in ("Labels/Gmail:Old", "Labels/Gmail:Older"):
                    self.proton.create(f'"{name}"')
                    self.proton._add(name, next(iter(self.proton.folders["INBOX"].values())))
                with mock.patch("gmail_proton_sync.imap.BATCH", 1):
                    out, stopped = self.run_command("apply", terminal=terminal)
                self.assertIsNone(stopped)
                for line in lines:
                    (self.assertIn if terminal else self.assertNotIn)(line, out)

    def test_clears_the_progress_line_before_a_stop_message(self):
        self.mailboxes(gmail=[email("<kept@sender.example>")],
                       INBOX=[email("<kept@sender.example>"), email("<one@sender.example>"),
                              email("<two@sender.example>")])
        real, moves = self.proton.uid, []

        def fail_second_move(command, *args):
            if command == "MOVE":
                moves.append(args)
                if len(moves) > 1:
                    return "NO", [b"refused"]
            return real(command, *args)

        with mock.patch.object(self.proton, "uid", fail_second_move):
            out, stopped = self.run_command("apply", terminal=True)
        self.assertIn("STOPPED", stopped)
        self.assertTrue(out.endswith(" " * 79 + "\r"), repr(out[-80:]))

    def test_keeps_the_progress_line_inside_a_narrow_terminal(self):
        self.mailboxes(gmail=[email("<kept@sender.example>")],
                       INBOX=[email("<kept@sender.example>"), email("<one@sender.example>")])
        with mock.patch.dict("os.environ", {"COLUMNS": "20"}):
            out = self.run_command("apply", terminal=True)[0]
        self.assertIn("0 of 1 emails", out)
        self.assertEqual({len(part) for part in out.split("\r")[:-1] if "\n" not in part}, {19})

    def test_clears_the_progress_line_on_ctrl_c(self):
        self.mailboxes(gmail=[email("<kept@sender.example>")],
                       INBOX=[email("<kept@sender.example>"), email("<one@sender.example>")])
        real = self.proton.uid

        def interrupt(command, *args):
            if command == "MOVE":
                raise KeyboardInterrupt
            return real(command, *args)

        with mock.patch.object(self.proton, "uid", interrupt), mock.patch("sync.clear_line") as clear:
            self.assertRaises(KeyboardInterrupt, self.run_command, "apply")
        clear.assert_called_once()

    def test_takes_labels_off_at_most_a_batch_of_emails_at_a_time(self):
        self.mailboxes(gmail=[email("<a@sender.example>")], INBOX=[email("<a@sender.example>")])
        self.proton.create('"Labels/Gmail:Old"')
        for _ in range(2):  # two copies with one Message-ID
            self.proton._add("Labels/Gmail:Old", dict(next(iter(self.proton.folders["INBOX"].values()))))
        real, stored = self.proton.uid, []

        def spy(command, *args):
            if command == "STORE":
                stored.append(args[0])
            return real(command, *args)

        with mock.patch("gmail_proton_sync.imap.BATCH", 1), mock.patch.object(self.proton, "uid", spy):
            out, stopped = self.run_command("apply", terminal=True)
        self.assertIsNone(stopped)
        self.assertEqual([len(uids.split(",")) for uids in stored], [1, 1])
        self.assertIn("1 of 2 emails read · 0 of 1 labels taken off", out)


class ServerErrors(CommandTest):
    BAD_GATEWAY = ("NO", [b"502 PUT https://mail-api.proton.me/x: 502 Bad Gateway (Code=0, Status=502)"])

    def setUp(self):
        super().setUp()
        self.fill()
        patcher = mock.patch("time.sleep")
        self.sleep = patcher.start()
        self.addCleanup(patcher.stop)

    def fill(self):
        """One email to remove, one to relabel: the run moves, takes off, deletes, creates and copies."""
        self.mailboxes(gmail=[email("<a@sender.example>", "a", labels=["New"])],
                       INBOX=[email("<a@sender.example>", "a"), email("<gone@sender.example>", "gone")])
        self.proton.create('"Labels/Gmail:Old"')
        self.proton._add("Labels/Gmail:Old", next(iter(self.proton.folders["INBOX"].values())))

    def waits(self):
        return [call.args[0] for call in self.sleep.call_args_list]

    def failing(self, method, command=None, times=1, answer=BAD_GATEWAY, does_it_anyway=False):
        """Make the first "times" calls of a fake Proton command answer with an error."""
        real, left = getattr(self.proton, method), [times]

        def fake(*args):
            if (command is None or args[0] == command) and left[0]:
                left[0] -= 1
                if does_it_anyway:
                    real(*args)
                return answer
            return real(*args)

        return mock.patch.object(self.proton, method, fake)

    def assert_synced(self):
        self.assertEqual({name: subjects for name, subjects in self.proton.subjects().items()
                          if name in ("INBOX", "Trash") or name.startswith("Labels/")},
                         {"INBOX": ["a"], "Trash": ["gone"], "Labels/Gmail:New": ["a"]})

    def test_retries_every_command_that_changes_proton(self):
        for method, command in (("uid", "MOVE"), ("uid", "STORE"), ("uid", "EXPUNGE"), ("uid", "COPY"),
                                ("create", None), ("delete", None)):
            for does_it_anyway in (False, True):
                with self.subTest(command or method, does_it_anyway=does_it_anyway):
                    self.fill()
                    self.sleep.reset_mock()
                    with self.failing(method, command, does_it_anyway=does_it_anyway):
                        out, stopped = self.run_command("apply")
                    self.assertIsNone(stopped)
                    self.assertIn("trying again in 5 seconds", out)
                    self.assertEqual(self.waits(), [5])
                    self.assert_synced()

    def test_retries_when_the_network_drops(self):
        no_host = ("NO", [b'received no response from API: Put "https://mail-api.proton.me/mail/v4/messages/unlabel": '
                          b"dial tcp: lookup mail-api.proton.me: no such host"])
        self.fill()
        with self.failing("uid", "EXPUNGE", answer=no_host):
            _, stopped = self.run_command("apply")
        self.assertIsNone(stopped)
        self.assertEqual(self.waits(), [5])
        self.assert_synced()

    def test_stops_after_five_tries(self):
        with self.failing("uid", "EXPUNGE", times=5):
            _, stopped = self.run_command("apply")
        self.assertIn("502 Bad Gateway", stopped)
        self.assertEqual(self.waits(), [5, 15, 30, 60])

    def test_stops_at_once_on_another_error(self):
        with self.failing("uid", "MOVE", answer=("NO", [b"422 Unprocessable (Code=2001, Status=422)"])):
            _, stopped = self.run_command("apply")
        self.assertIn("422", stopped)
        self.assertEqual(self.waits(), [])


class Labels(CommandTest):
    def mail(self, **gmail_labels):
        """Both mailboxes hold the emails named; INBOX ones came through Gmail."""
        self.mailboxes(gmail=[email(f"<{n}@sender.example>", n, labels=ls) for n, ls in gmail_labels.items()],
                       INBOX=[email(f"<{n}@sender.example>", n) for n in gmail_labels])

    def label(self, name, folder, subject):
        """Give a Proton email a label."""
        [item] = [e for e in self.proton.folders[folder].values() if b"Subject: " + subject.encode() + b"\r" in e["headers"]]
        if f"Labels/{name}" not in self.proton.folders:
            self.proton.create(f'"Labels/{name}"')
        self.proton._add(f"Labels/{name}", item)

    def labels(self):
        return {name[7:]: subjects for name, subjects in self.proton.subjects().items() if name.startswith("Labels/")}

    def test_apply_adds_only_user_labels_and_creates_missing_ones_leaving_the_email_in_its_folder(self):
        self.mail(one=('"\\\\Important"', "\\Inbox", "\\Starred", "Work/Clients", '"To read"'), two=("Work/Clients",),
                  plain=())
        self.label("Gmail:To read", "INBOX", "one")
        folder = dict(self.proton.folders["INBOX"])
        out, stopped = self.run_command("apply")
        self.assertIsNone(stopped)
        self.assertEqual(self.labels(), {"Gmail:Work:Clients": ["one", "two"], "Gmail:To read": ["one"]})
        self.assertEqual(self.proton.folders["INBOX"], folder)
        self.assertIn("Added labels to 2 emails", out)
        self.assertIn("Nothing to change.", self.run_command("apply")[0])

    def test_skips_a_label_whose_name_proton_refuses_and_adds_the_others(self):
        long = "x" * 100
        self.mail(one=(long, "Work"), two=(long,))
        out, stopped = self.run_command("apply")
        self.assertIsNone(stopped)
        self.assertEqual(self.labels(), {"Gmail:Work": ["one"]})
        self.assertIn(f"Skipped the label Gmail:{long}", out)
        self.assertIn("Added labels to 1 emails", out)

    def test_reads_non_ascii_and_literal_label_names(self):
        self.mail(one=("&AMk-cole", b'say "hi"'))
        self.run_command("dry-run")
        [row] = self.report("dry-run")
        self.assertEqual(row["labels"], 'Gmail:École, Gmail:say "hi"')
        self.run_command("apply")
        self.assertEqual(self.labels(), {"Gmail:&AMk-cole": ["one"], 'Gmail:say "hi"': ["one"]})

    def test_removes_every_label_the_counterpart_does_not_have_with_or_without_the_prefix(self):
        self.mail(one=("Work",), two=())
        for name in ("Gmail:Work", "Gmail:Old", "Mine"):
            self.label(name, "INBOX", "one")
        self.label("Mine", "INBOX", "two")
        folder = dict(self.proton.folders["INBOX"])
        out, stopped = self.run_command("apply")
        self.assertIsNone(stopped)
        self.assertEqual(self.labels()["Gmail:Work"], ["one"])
        self.assertEqual(self.labels()["Mine"], [])
        self.assertEqual(self.labels().get("Gmail:Old", []), [])
        self.assertEqual(self.proton.folders["INBOX"], folder)
        self.assertIn("Removed labels from 2 emails", out)

    def test_native_kept_and_spam_counterparts_keep_their_labels(self):
        self.mailboxes(
            gmail=[email("<n@sender.example>"), email("<k@sender.example>"), email("<t@sender.example>")],
            spam=[email("<j@sender.example>"), email("<t@sender.example>")],
            INBOX=[email("<n@sender.example>", "Native", to="me@proton.example"),
                   email("<j@sender.example>", "Junk"), email("<t@sender.example>", "Twice"),
                   email("<k@sender.example>", "Also kept")],
            Folders__Keep_in_Proton=[email("<k@sender.example>", "Kept")])
        for subject in ("Native", "Junk", "Twice"):
            self.label("Mine", "INBOX", subject)
        self.label("Mine", KEEP, "Kept")
        before = self.proton.subjects()
        out, stopped = self.run_command("apply")
        self.assertIsNone(stopped)
        self.assertEqual(self.proton.subjects(), before)
        self.assertIn("Nothing to change.", out)

    def test_an_email_with_the_same_message_id_as_one_in_sent_loses_no_label_but_can_be_removed(self):
        self.mailboxes(gmail=[email("<s@sender.example>", labels=("Work",))],
                       trash=[email("<r@sender.example>")],
                       INBOX=[email("<s@sender.example>", "To myself"), email("<r@sender.example>", "Trashed")],
                       Sent=[email("<s@sender.example>", "Sent copy"), email("<r@sender.example>", "Sent too")])
        self.label("Mine", "INBOX", "To myself")
        sent = dict(self.proton.folders["Sent"])
        out, stopped = self.run_command("apply")
        self.assertIsNone(stopped)
        self.assertEqual(self.labels(), {"Mine": ["To myself"], "Gmail:Work": ["To myself"]})
        self.assertEqual(self.proton.subjects()["Trash"], ["Trashed"])
        self.assertEqual(self.proton.folders["Sent"], sent)
        self.assertNotIn("Sent", self.proton.opened_for_writing)

    def test_stops_instead_of_removing_labels_when_a_read_is_incomplete(self):
        self.mail(one=("Work",))
        self.label("Mine", "INBOX", "one")
        before = self.proton.subjects()
        uid = self.gmail.uid

        def no_labels(command, *args):
            status, data = uid(command, *args)
            if command == "FETCH":
                data = [(d[0].replace(b"X-GM-LABELS", b"X-OTHER"), d[1]) if isinstance(d, tuple) else d for d in data]
            return status, data

        self.gmail.uid = no_labels
        self.assertIn("without its labels", self.run_command("apply")[1])
        self.gmail.uid = uid
        self.proton.hidden_folder, self.proton.hidden_from_fetch = "Labels/Mine", 1
        self.assertIn("returned only 0 of 1", self.run_command("apply")[1])
        self.assertEqual(self.proton.subjects(), before)

    def test_limit_counts_an_email_once_for_its_additions_and_removals(self):
        self.mail(one=("Work",), two=("Work",))
        self.label("Mine", "INBOX", "one")
        self.label("Mine", "INBOX", "two")
        self.run_command("apply", "--limit", "1")
        self.assertEqual(self.labels(), {"Gmail:Work": ["one"], "Mine": ["two"]})

    def test_limit_never_splits_emails_with_the_same_message_id(self):
        self.mailboxes(gmail=[email("<same@sender.example>"), email("<other@sender.example>")],
                       INBOX=[email("<same@sender.example>", "In inbox"), email("<other@sender.example>", "Other")],
                       Folders__Work=[email("<same@sender.example>", "In work")])
        for folder, subject in (("INBOX", "In inbox"), ("Folders/Work", "In work"), ("INBOX", "Other")):
            self.label("Mine", folder, subject)
        before = self.proton.subjects()
        self.run_command("apply", "--limit", "1")
        self.assertEqual(self.labels(), {"Mine": ["In inbox", "In work"]})

        for log in self.base.glob("applied-*.csv"):
            log.unlink()
        self.proton.folders["Labels/Mine"].clear()
        for folder, subject in (("INBOX", "In inbox"), ("Folders/Work", "In work"), ("INBOX", "Other")):
            self.label("Mine", folder, subject)
        self.run_command("apply", "--limit", "2")
        self.assertEqual(self.labels(), {"Mine": ["Other"]})
        [log] = self.base.glob("applied-*.csv")
        self.run_command("undo", str(log))
        self.assertEqual(self.proton.subjects(), before)

    def stale_labels(self):
        """One has a label Gmail does not; Old, Empty, Mine and Unused are carried by nothing afterwards or before."""
        self.mail(one=("Work",))
        for name in ("Gmail:Old", "Mine"):
            self.label(name, "INBOX", "one")
        for name in ("Gmail:Empty", "Unused"):
            self.proton.create(f'"Labels/{name}"')

    def test_apply_deletes_mirrored_labels_no_email_carries_and_undo_recreates_them(self):
        self.stale_labels()
        before = self.proton.subjects()
        out, stopped = self.run_command("apply")
        self.assertIsNone(stopped)
        self.assertEqual(self.labels(), {"Gmail:Work": ["one"], "Mine": [], "Unused": []})
        self.assertIn("Deleted 2 labels", out)
        [log] = self.base.glob("applied-*.csv")
        self.assertIsNone(self.run_command("undo", str(log))[1])
        self.assertEqual(self.proton.subjects(), {**before, "Labels/Gmail:Work": []})

    def test_dry_run_reports_label_removals_and_deletions_and_changes_nothing(self):
        self.stale_labels()
        before = self.proton.subjects()
        out, stopped = self.run_command("dry-run")
        self.assertIsNone(stopped)
        self.assertEqual(self.proton.subjects(), before)
        self.assertEqual(self.proton.opened_for_writing, [])
        self.assertEqual([(r["action"], r["subject"], r["labels"]) for r in self.report("dry-run")],
                         [("label", "one", "Gmail:Work"), ("unlabel", "one", "Gmail:Old, Mine"),
                          ("delete-label", "", "Gmail:Empty"), ("delete-label", "", "Gmail:Old")])
        self.assertIn("Emails to lose labels: 1", out)
        self.assertIn("Labels to delete: 2", out)

    def test_keeps_a_mirrored_label_still_carried_by_any_email(self):
        self.mail(one=(), two=())
        self.label("Gmail:Old", "INBOX", "one")
        self.label("Gmail:Old", "INBOX", "two")
        self.proton._add("Trash", email(None, "trashed earlier"))
        self.label("Gmail:Unidentified", "Trash", "trashed earlier")
        self.run_command("apply", "--limit", "1")
        self.assertEqual(self.labels(), {"Gmail:Old": ["two"], "Gmail:Unidentified": ["trashed earlier"]})

    def test_undo_recreates_a_deleted_label_after_a_crash(self):
        self.mail(one=())
        self.label("Gmail:Old", "INBOX", "one")
        before = self.proton.subjects()
        delete = self.proton.delete

        def delete_then_drop(name):
            delete(name)
            raise OSError("connection lost")

        self.proton.delete = delete_then_drop
        self.assertEqual(self.run_command("apply")[1], "STOPPED: connection lost")
        [log] = self.base.glob("applied-*.csv")
        self.assertIsNone(self.run_command("undo", str(log))[1])
        self.assertEqual(self.proton.subjects(), before)

    def test_native_and_kept_emails_get_no_label(self):
        self.mailboxes(
            gmail=[email("<n@sender.example>", labels=("Work",)), email("<k@sender.example>", labels=("Work",))],
            INBOX=[email("<n@sender.example>", "Native", to="me@proton.example")],
            Folders__Keep_in_Proton=[email("<k@sender.example>", "Kept")])
        out, _ = self.run_command("apply")
        self.assertIn("Nothing to change.", out)
        self.assertEqual(self.labels(), {})

    def test_dry_run_reports_label_additions_and_changes_nothing(self):
        self.mail(one=("Work",), two=("Work", "Home"))
        self.label("Gmail:Work", "INBOX", "two")
        before = self.proton.subjects()
        out, stopped = self.run_command("dry-run")
        self.assertIsNone(stopped)
        self.assertEqual(self.proton.subjects(), before)
        self.assertEqual(self.proton.opened_for_writing, [])
        self.assertEqual([(r["action"], r["subject"], r["labels"]) for r in self.report("dry-run")],
                         [("label", "one", "Gmail:Work"), ("label", "two", "Gmail:Home")])
        self.assertIn("Emails to get labels: 2", out)

    def test_labels_do_not_count_against_the_maximum(self):
        self.configure(max_moves=0)
        self.mail(one=("Work",), two=("Work",))
        _, stopped = self.run_command("apply")
        self.assertIsNone(stopped)
        self.assertEqual(self.labels(), {"Gmail:Work": ["one", "two"]})

    def test_limit_counts_removals_and_label_changes(self):
        self.mail(one=("Work",), two=("Work",))
        self.proton._add("INBOX", email("<gone@sender.example>", "gone"))
        self.run_command("apply", "--limit", "2")
        self.assertEqual(self.proton.subjects()["Trash"], ["gone"])
        self.assertEqual(self.labels(), {"Gmail:Work": ["one"]})

    def test_undo_removes_added_labels_and_restores_those_of_removed_emails(self):
        self.mail(one=("Work",))
        self.proton._add("INBOX", email("<gone@sender.example>", "gone"))
        self.label("Mine", "INBOX", "gone")
        self.label("Gmail:Old", "INBOX", "gone")
        self.label("Mine", "INBOX", "one")
        before = self.proton.subjects()
        self.run_command("apply")
        [log] = self.base.glob("applied-*.csv")
        out, stopped = self.run_command("undo", str(log))
        self.assertIsNone(stopped)
        self.assertEqual(self.proton.subjects(), {**before, "Labels/Gmail:Work": []})
        self.assertIn("Removed labels from 1 emails", out)

    def test_undo_skips_a_label_deleted_since_the_run(self):
        self.mail(one=("A", "B"))
        self.run_command("apply")
        self.proton.delete('"Labels/Gmail:A"')
        [log] = self.base.glob("applied-*.csv")
        out, stopped = self.run_command("undo", str(log))
        self.assertIsNone(stopped)
        self.assertEqual(self.labels(), {"Gmail:B": []})

    def test_log_is_written_before_any_label_change_so_undo_works_after_a_crash(self):
        self.mail(one=("A", "B"))
        uid, copies = self.proton.uid, []

        def drop_on_second_copy(command, *args):
            if command == "COPY":
                copies.append(args)
                if len(copies) == 2:
                    raise OSError("connection lost")
            return uid(command, *args)

        self.proton.uid = drop_on_second_copy
        self.assertEqual(self.run_command("apply")[1], "STOPPED: connection lost")
        self.proton.uid = uid
        [log] = self.base.glob("applied-*.csv")
        self.assertIsNone(self.run_command("undo", str(log))[1])
        self.assertEqual(self.labels(), {"Gmail:A": [], "Gmail:B": []})


if __name__ == "__main__":
    unittest.main()
