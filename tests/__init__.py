"""forkpoint test suite (unittest; also runs under pytest).

Run: python -m unittest discover -s tests -t .
"""

import os as _os

# The flaky "Reproduce fail" line is written in the syntax of the user's shell
# (report/termbox.py shell_flavor); the goldens and text assertions use POSIX.
_os.environ.setdefault("FORKPOINT_SHELL", "posix")
