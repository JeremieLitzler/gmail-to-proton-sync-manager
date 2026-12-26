# Manage the synchronization from Gmail to Proton

`sync.py` keeps Proton in line with Gmail: emails you trashed in Gmail, and emails that came through Gmail but are no longer there, are moved to Proton's Trash. The labels you created in Gmail are added to the same emails in Proton, named `Gmail:...`. Emails in Gmail's Spam are left alone until Gmail purges them. Nothing is permanently deleted, Gmail is opened read-only, and changes can be undone.

See the [setup guide](SETUP_GUIDE.md) to install and run it.
