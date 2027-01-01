# Gmail to Proton sync

Keeps a Proton mailbox in line with a Gmail mailbox that forwards into it. Gmail is the reference and is never changed.

## Language

**Counterpart**:
The Gmail email and the Proton email that are the same message.
_Avoid_: Match, copy, duplicate

**Came-through-Gmail email**:
A Proton email addressed to the Gmail address and to none of the Proton addresses.
_Avoid_: Forwarded email

**Native Proton email**:
A Proton email sent to a Proton address directly.
_Avoid_: Direct email

**Trashed email**:
An email sitting in Gmail's Trash.
_Avoid_: Deleted email

**Archived email**:
An email in Gmail's All Mail that is not in the Inbox.
_Avoid_: Filed email

**Absent email**:
A **Came-through-Gmail email** with no **Counterpart** anywhere the sync looks in Gmail.
_Avoid_: Missing email, non-existent email

**Kept email**:
A Proton email the user has put under `Folders/Keep in Proton`; the sync never touches it.
_Avoid_: Protected email

**Removal**:
Moving a Proton email to Proton's Trash.
_Avoid_: Deletion, purge

**Gmail label**:
A label the user created in Gmail, as opposed to Gmail's own states such as Inbox, Starred or Important.
_Avoid_: Tag, category

**Mirrored label**:
The Proton label standing for a **Gmail label**, named `Gmail:` followed by each level of the Gmail label, separated by `:`.
_Avoid_: Synced tag, imported label
