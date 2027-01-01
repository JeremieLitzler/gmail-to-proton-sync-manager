# Setup guide

`sync.py` finds Proton emails that came through Gmail and that you trashed there, or that are no longer there, and moves them to Proton's Trash. It also mirrors your Gmail labels onto the emails that came through Gmail. It never permanently deletes an email, and it opens Gmail read-only.

## Requirements

- Python 3 with the `keyring` package: `python -m pip install -r requirements.txt`, run from the repository folder
- [Proton Mail Bridge](https://proton.me/mail/bridge) (needs a paid Proton plan), running and signed in
- A Gmail account with 2-Step Verification, so that you can create an app password

## Prepare Gmail

1. Create an app password at <https://myaccount.google.com/apppasswords>.
2. In Gmail, open Settings > Labels and tick "Show in IMAP" for "All Mail", "Trash" (or "Bin") and "Spam".
3. In Gmail, open Settings > Forwarding and POP/IMAP. If "Folder size limits" is shown, select "Do not limit the number of messages in an IMAP folder". With a limit, older emails look as if they are gone from Gmail.

## Prepare Proton

1. In Bridge, open your account's mailbox details and note the IMAP port, username and password. The Bridge password is not your Proton account password.
2. Optional: create a Proton folder named `Keep in Proton`. Emails in that folder and its subfolders are never moved.

## Configure the script

Run the commands from the repository folder.

```sh
python sync.py setup
```

- Gmail address: Your Gmail address
- Username shown in Bridge: The IMAP username from Bridge
- All your Proton addresses: Every Proton address and alias you own, separated by commas. Do not include your Gmail address
- Bridge IMAP port: Press Enter for `1143`, or type the port Bridge shows
- Gmail app password: The app password created above (hidden while you type)
- Bridge password: The IMAP password from Bridge (hidden while you type)

Passwords are stored in the operating system keychain (Windows Credential Manager on Windows). The other settings are written to `config.json`.

## Upgrading from the review folder

Earlier versions moved emails to `Folders/Not in Gmail`. That folder is now an ordinary folder and is scanned like any other, so empty it before your first `apply`: delete what you no longer want, and move what you want to keep to `Keep in Proton`. To `undo` an earlier run, do it with the earlier version before upgrading: this version only looks in Trash. A leftover `review_folder` line in `config.json` is ignored.

## Run it

1. Test both connections and list the folders that will be scanned:

   ```sh
   python sync.py check
   ```

2. Write a report of what would change, without changing anything:

   ```sh
   python sync.py dry-run
   ```

   Open the `dry-run-*.csv` file and check that every email listed with the action `remove` is one you no longer want in your normal folders, that the labels listed with the action `label` (added) and `unlabel` (taken off) are the ones you expect, and that you no longer want the labels listed with the action `delete-label`.

3. Change a single email as a test (removals come before label changes), then look at it in Proton. `Gmail:` labels that no email carries are still deleted:

   ```sh
   python sync.py apply --limit 1
   ```

4. Apply the rest:

   ```sh
   python sync.py apply
   ```

   `apply` scans again instead of reading the dry-run report. If more than 50 emails would move, it stops without changing anything and tells you the `--max-moves` value to add. Label changes do not count against that maximum.

The removed emails are now in Proton's Trash. If Proton is set to empty the Trash automatically, they are permanently deleted after that delay.

## Undo

Every `apply` that changes something writes an `applied-*.csv` log. To move the removed emails back to their original folders with their labels, put back the labels that run took off (recreating the ones it deleted) and take off the labels it added:

```sh
python sync.py undo applied-YYYYMMDD-HHMMSS.csv
```

Undo only finds removed emails that are still in Proton's Trash. An email that `apply` skipped because it changed since the scan is logged as `skipped`, and `undo` does not move it. Labels that `apply` created stay in Proton until the next `apply`, which deletes the `Gmail:` ones no email carries. A recreated label does not get its former colour back.

## What gets moved

Only `INBOX`, `Archive` and your own folders (`Folders/...`) are scanned, never the keep folder.

An email that came through Gmail (your Gmail address is in its `To`, `Cc`, `Delivered-To`, `X-Original-To` or `X-Forwarded-To` header, none of your Proton addresses is in `To` or `Cc`) and whose `Message-ID` is in Gmail's Trash is moved at once, however recent it is. An email also sent to a Proton address is always kept, and so is every other email with the same `Message-ID`, trashed or not. The same goes for a native Proton email and a kept email.

Any other email is moved only if all of these are true:

- Its `Message-ID` is neither in Gmail's "All Mail" (archived emails are still there) nor in Gmail's Spam. An email in Spam is left alone until Gmail purges it.
- Your Gmail address is in its `To`, `Cc`, `Delivered-To`, `X-Original-To` or `X-Forwarded-To` header.
- None of your Proton addresses is in its `To` or `Cc` header. The other three headers do not count here, as every came-through-Gmail email has your Proton address in them. So an email sent to a Proton address in `Bcc` counts as came through Gmail.
- It is older than 7 days.

Emails without a `Message-ID` are always kept.

## How labels are mirrored

An email that came through Gmail (your Gmail address is in the headers above, none of your Proton addresses is in `To` or `Cc`) and is still in Gmail's "All Mail" gets exactly the labels you created in Gmail. Inbox, Starred, Important and categories are ignored. The label `Clients` under `Work` becomes the Proton label `Gmail:Work:Clients`, created if it is missing. Proton refuses names over 100 characters: `apply` skips such a label with a warning and carries on. The email stays in its Proton folder. **Every other Proton label is taken off it, including labels you added in Proton, with or without `Gmail:`.** To keep labels of your own on such an email, move it to `Keep in Proton`.

Kept emails, emails sent to Proton directly and emails whose counterpart is in Gmail's Spam keep their labels. So does an email with the same `Message-ID` as one in Proton's Sent folder: it can get labels, but loses none. Sent is only read, never changed, and does not stop a removal.

A `Gmail:` label that no email carries is deleted. An email in Proton's Trash still carries its labels. Labels without the `Gmail:` prefix are never deleted.

## Settings

Edit `config.json` to change these values. Running `setup` again resets them to the defaults.

- `keep_folder` (default `Folders/Keep in Proton`): Folder that is never scanned
- `grace_days` (default `7`): Emails newer than this are kept, unless trashed in Gmail
- `max_moves` (default `50`): `apply` stops above this number of removals

`config.json`, the CSV files and `sync.log` can contain your addresses, senders and subjects. `.gitignore` excludes them from git: keep it that way.

## Schedule a daily run

Do this only once you trust what `apply` does: a scheduled run changes Proton without asking. In PowerShell, from the repository folder:

```powershell
$action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument '/c echo %DATE% %TIME% >> sync.log & python -X utf8 -u sync.py apply >> sync.log 2>&1' -WorkingDirectory (Get-Location).Path
$trigger = New-ScheduledTaskTrigger -Daily -At '12:00'
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName 'Gmail to Proton sync' -Action $action -Trigger $trigger -Settings $settings
```

Change `12:00` to a time when you usually use the computer. A run needs all of these:

- The computer is on and awake. A run missed because it was not is started later
- You are signed in to Windows with the account that registered the task (a locked session is fine)
- Bridge is running and signed in. Set it to open when Windows starts

A console window shows while the run lasts. Closing it interrupts the run.

To remove the task:

```powershell
Unregister-ScheduledTask -TaskName 'Gmail to Proton sync' -Confirm:$false
```

The task stores the path of the repository folder: if you move the folder, remove the task and register it again.

### Read the log

Each run adds its date, its output and its errors to `sync.log` in the repository folder. Every `apply`, `dry-run` and `undo`, scheduled or not, also prints how long each step took and adds it, with the date, to `timing.log` in the same folder. To see the latest lines:

```powershell
Get-Content sync.log -Tail 20 -Encoding UTF8
```

A run that fails writes a line that starts with `STOPPED:` or a Python error, so look at the log from time to time. If more than the maximum number of emails would move (`max_moves`, 50 by default), the run stops without changing anything, labels included, and so does every following run while that is still the case. Run `python sync.py dry-run`, check the report, then run `python sync.py apply --max-moves N` yourself, with the number given in the log.

## Run the tests

From the repository folder:

```sh
python -m unittest
```

The tests use fake mailboxes and a fake keychain: they need no network, no Bridge and no `keyring` package.

## Troubleshooting

- `No config.json yet` or `No saved ... password`: Run `python sync.py setup`
- `Gmail "All Mail" is hidden` (or `"Trash"`, `"Spam"`): Tick "Show in IMAP" for that folder in Gmail, under Settings > Labels
- `... failed with a server or network error, trying again in ... seconds`: Proton's server answered 502, 503 or 504, or Bridge got no answer from it, for example because the internet connection or DNS dropped. A change is tried 5 times before the run stops; then run the command again later
- `... returned only ... emails`: Run the command again. If it keeps happening, check the folder size limit (see [Prepare Gmail](#prepare-gmail))
- Connection refused: Start Bridge and check that `bridge_port` in `config.json` matches Bridge
- Login failed: Run `setup` again with the Gmail app password and the Bridge password
- `This Bridge version does not support MOVE`: Update Bridge
