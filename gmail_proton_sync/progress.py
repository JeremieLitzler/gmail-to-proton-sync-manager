"""The lines a run shows while it reads and changes emails, and the timing of each step."""
import shutil
import sys
import time
from datetime import datetime

from . import config

WIDTH = 80  # of a progress line, on a terminal wide enough
step_line = ""  # of the change step under way, which the read counter repeats


def width():
    """WIDTH, or less on a narrow terminal, where a full line would wrap."""
    return min(WIDTH, shutil.get_terminal_size().columns - 1)


def erase():
    """Blank the line and go back to its start."""
    print(" " * width(), end="\r", flush=True)


def clear_line():
    """Erase the progress line, before the run stops."""
    global step_line
    step_line = ""
    if sys.stdout.isatty():
        erase()


def say(message):
    """Print a message that can come in the middle of a change step."""
    if sys.stdout.isatty():
        erase()
    print(message)


class timed:
    """Print how long a step took, and add it to timing.log. A step that fails is not timed."""

    def __init__(self, step):
        self.step = step

    def __enter__(self):
        self.start = time.perf_counter()

    def __exit__(self, error, value, traceback):
        if error:
            return
        took = f"{self.step}: {time.perf_counter() - self.start:.1f} s"
        say(f"  Time, {took}")
        with (config.BASE / "timing.log").open("a", encoding="utf-8") as log:
            log.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {sys.argv[1]} {took}\n")


def progress(total, what, is_step=True):
    """Return a function that adds to a "done of total" line, shown until the total is reached.

    A change step shows its line from the start.
    """
    # Only on a terminal: a scheduled run's log file gets no progress lines.
    shown, done = sys.stdout.isatty(), 0

    def add(count):
        global step_line
        nonlocal done
        done += count
        if not shown or not total:
            return
        line = f"{done:,} of {total:,} {what}"
        if is_step:
            step_line = line if done < total else ""
        elif step_line:
            line += f" · {step_line}"
        # The cursor goes back to the start and the padding covers a longer line.
        size = width()
        print(f"{'  ' + line:<{size}.{size}}", end="\r", flush=True)
        if done >= total:
            erase()

    if is_step:
        add(0)
    return add
