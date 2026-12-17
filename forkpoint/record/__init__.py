"""Recording side: everything that runs *inside* the recorded child process.

Modules here must stay importable with the standard library only and must never
raise into the target program (see recorder.py).
"""
