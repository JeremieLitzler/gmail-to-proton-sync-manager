"""The CSV files: the dry-run report and the log that undo reads."""
import csv
from datetime import datetime

from . import config

COLUMNS = ("action", "folder", "uid", "date", "from", "subject", "message_id", "labels")


def safe_cell(value):
    """Stop spreadsheets from running text in an email subject as a formula."""
    return "'" + value if value[:1] in ("=", "+", "-", "@") else value


def write_csv(kind, rows):
    path = config.BASE / f"{kind}-{datetime.now():%Y%m%d-%H%M%S}.csv"
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, COLUMNS)
        writer.writeheader()
        for row in rows:
            writer.writerow({**row, "from": safe_cell(row["from"]), "subject": safe_cell(row["subject"])})
    return path


def read_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))
