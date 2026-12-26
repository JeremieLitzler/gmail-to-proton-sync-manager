"""The CSV files: the dry-run report and the log that undo reads."""
import csv
import json
from datetime import datetime
from enum import Enum

from . import config

COLUMNS = ("action", "folder", "uid", "date", "from", "subject", "message_id", "labels")


class Action(str, Enum):
    """What a row of a report or log does."""
    REMOVE = "remove"
    LABEL = "label"
    UNLABEL = "unlabel"
    DELETE_LABEL = "delete-label"
    SKIPPED = "skipped"  # a removal apply left alone

    __str__ = str.__str__  # the CSV gets the value


def safe_cell(value):
    """Stop spreadsheets from running text in an email subject as a formula."""
    return "'" + value if value[:1] in ("=", "+", "-", "@") else value


def write_csv(kind, rows):
    path = config.BASE / f"{kind}-{datetime.now():%Y%m%d-%H%M%S}.csv"
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, COLUMNS)
        writer.writeheader()
        _write_rows(writer, rows)
    return path


def append_csv(path, rows):
    with path.open("a", newline="", encoding="utf-8") as handle:
        _write_rows(csv.DictWriter(handle, COLUMNS), rows)


def _write_rows(writer, rows):
    for row in rows:
        labels = row["labels"]  # a list, or the readable text of the dry run
        writer.writerow({**row, "from": safe_cell(row["from"]), "subject": safe_cell(row["subject"]),
                         "labels": json.dumps(labels) if isinstance(labels, list) else labels})


def read_csv(path):
    with open(path, newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def labels_of(row):
    """The labels of a row read from a log. Logs from before labels were mirrored have none."""
    return json.loads(row.get("labels") or "[]")
