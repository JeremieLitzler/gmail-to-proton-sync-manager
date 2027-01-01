# Archive sync is one-way

The sync moves a Proton email from `INBOX` to `Archive` when its counterpart is archived in Gmail, and never moves one back when Gmail's returns to the Inbox. The sync keeps no memory between runs, so it cannot tell an email it archived from one archived by hand in Proton, and moving back would undo the user's own action. As Gmail is the reference, an email moved back to `INBOX` in Proton while still archived in Gmail is archived again.
