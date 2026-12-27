"""The lines a terminal shows while a run reads and changes emails."""
import shutil
import sys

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
