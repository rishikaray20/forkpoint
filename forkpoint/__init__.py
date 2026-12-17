"""forkpoint: a differential debugger for Python.

Two runs of one program. forkpoint finds the exact statement where they stopped
agreeing, and the value that caused it.

The core is standard-library only. See docs/SPEC.md and docs/INTERFACES.md.
"""

__version__ = "1.0.0"

#: Format version written into .fptrace headers ("fp") and .fpdiff.json ("fp").
FORMAT_VERSION = 1

__all__ = ["__version__", "FORMAT_VERSION"]
