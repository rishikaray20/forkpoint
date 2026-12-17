"""Spawn a recorded child process.

``record_run(cmd, options, run_dir, ...)`` runs ``cmd`` (list args,
``shell=False``) with the recorder injected through the boot sitecustomize
and returns a :class:`RunResult` listing every recorded Python process.

Child environment (SPEC 3.1):
  PYTHONPATH          <forkpoint>/record/boot prepended to any existing value
  FORKPOINT_OUT       <run_dir>/traces  (each process writes p<ordinal>-<pid>.fptrace)
  FORKPOINT_ROOT      project root (options.root_dir(cwd))
  FORKPOINT_OPTS      json of Options.recorder_opts()
  FORKPOINT_PKG       parent dir of the forkpoint package
  FORKPOINT_RUN_INDEX str(run_index)
(PYTHONUTF8 is NOT forced since round 2: the program sees the encodings it
would see without forkpoint; the trace writer is ASCII-only anyway.)
Windows console (fixer round 5, ``console_io_env``): run from a console, a
Python program writes UTF-8 to it; under forkpoint its stdout/stderr are
files (the ANSI code page, cp1252), so ``print("🐢")`` would crash only
under forkpoint. When forkpoint's own stdout and stderr are consoles and the
user set none of PYTHONIOENCODING / PYTHONUTF8 / PYTHONLEGACYWINDOWSSTDIO,
the child gets PYTHONIOENCODING=utf-8 (what it would see without
forkpoint). A child that still dies of a UnicodeEncodeError gets a warning
suggesting PYTHONIOENCODING=utf-8.
``env_extra`` (e.g. PYTHONHASHSEED) is applied over the inherited env BEFORE
the injection (so a PYTHONPATH given there still gets the boot dir prepended);
a value of None removes the variable.

Timeout: on expiry the whole process tree is killed (Windows:
``taskkill /T /F /PID``; POSIX: SIGKILL to the child's session/process group).
Child stdout/stderr are captured to ``<run_dir>/stdout.txt`` / ``stderr.txt``
(decoded as UTF-8, else the platform's ANSI / locale encoding).

Child stdin (round 2): when forkpoint's own stdin is redirected from a file
or a pipe with data (``shared_stdin``), its bytes are read once and fed to
EVERY recorded run (``forkpoint run "python a.py" "python a.py" < in.txt``
gives both runs in.txt); otherwise (a terminal, NUL, an idle pipe) the
child's stdin is DEVNULL; a pipe that keeps delivering for more than
STDIN_WAIT seconds is dropped with a warning.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from forkpoint.config import Options

PKG_DIR = Path(__file__).resolve().parents[1]  # .../forkpoint
PKG_PARENT = PKG_DIR.parent
BOOT_DIR = PKG_DIR / "record" / "boot"

_PY_NAME_RE = re.compile(r"^(python(\d+(\.\d+)*)?|py)(\.exe)?$", re.IGNORECASE)
_PY_LAUNCHER_RE = re.compile(r"^(py)(\.exe)?$", re.IGNORECASE)
_PY_VERSION_FLAG_RE = re.compile(r"^-[23](\.\d+)?(t)?(-(32|64|arm64))?$", re.IGNORECASE)
#: py launcher tag selection: -V:3.14, -V:PythonCore/3.14, --version:TAG
_PY_TAG_FLAG_RE = re.compile(r"^(-V|--version):\S+$")
#: python options that take a separate argument
_PY_ARG_OPTS = {"-W", "-X", "-c", "-m", "--check-hash-based-pycs"}


class RecordingError(Exception):
    """Recording failed (no trace, child could not start, ...). CLI exit 3."""

    exit_code = 3

    def __init__(self, message: str, hint: str | None = None) -> None:
        super().__init__(message)
        self.hint = hint

    def __str__(self) -> str:
        base = super().__str__()
        return f"{base}\n  hint: {self.hint}" if self.hint else base


@dataclass
class ProcessTrace:
    """One recorded Python process of a run."""

    ordinal: int
    pid: int
    path: str
    argv: list = field(default_factory=list)
    header: dict = field(default_factory=dict)

    @property
    def command_line(self) -> str:
        """The process's command as started: ``sys.orig_argv`` when the
        header has it (keeps ``-m jobs.worker`` and ``-c ...``, which
        ``sys.argv`` replaces by the module's path / ``-c``), else argv."""
        orig = self.header.get("orig_argv") if isinstance(self.header, dict) else None
        return " ".join(str(x) for x in orig) if orig else " ".join(self.argv)

    @property
    def label(self) -> str:
        return f"p{self.ordinal} pid {self.pid}: " + self.command_line


@dataclass
class RunResult:
    """Outcome of one recorded run."""

    cmd: list  # the command actually executed (after python rewrite)
    original_cmd: list  # as given by the user
    cwd: str
    root: str
    run_dir: str  # holds traces/, stdout.txt, stderr.txt
    run_index: int = 1
    label: str = "A"
    exit_code: int | None = None  # real process exit code (None if unknown)
    timed_out: bool = False
    duration: float = 0.0  # seconds
    env_extra: dict = field(default_factory=dict)
    processes: list = field(default_factory=list)  # list[ProcessTrace], by ordinal
    stdout: str = ""
    stderr: str = ""
    hint: str | None = None  # set when 0 processes were recorded
    error: str | None = None  # spawn failure message
    warnings: list = field(default_factory=list)  # e.g. primary process recorded 0 steps

    @property
    def seed(self) -> str | None:
        return self.env_extra.get("PYTHONHASHSEED")

    @property
    def recorded(self) -> int:
        return len(self.processes)


# ------------------------------------------------------------ command utils
def split_command(s: str) -> list[str]:
    """Split one command string into argv the way the user's shell would.

    POSIX: ``shlex.split(s)``. Windows: the rules of ``CommandLineToArgvW`` /
    the MS C runtime (what cmd.exe passes on to a program): space/tab
    separate arguments outside double quotes; ``"`` toggles quoting anywhere
    in a word (``--name="a b"`` -> ``--name=a b``); ``""`` inside quotes is a
    literal quote; 2n backslashes before a ``"`` give n backslashes, 2n+1
    give n backslashes and a literal ``"``; other backslashes are literal
    (``C:\\dir\\x.py``). In addition a word that STARTS with ``'`` is
    single-quoted up to the next lone ``'`` (``''`` inside is a literal
    quote), as in PowerShell (``'my file.py'``); an apostrophe elsewhere
    (``it's``) is literal."""
    if os.name != "nt":
        return shlex.split(s)
    return split_windows(s)


def split_windows(s: str) -> list[str]:
    """Windows command-line splitting (see ``split_command``)."""
    args: list[str] = []
    i, n = 0, len(s)
    while True:
        while i < n and s[i] in " \t":
            i += 1
        if i >= n:
            return args
        buf: list[str] = []
        if s[i] == "'":
            j, seg = i + 1, []
            while j < n:
                if s[j] == "'":
                    if j + 1 < n and s[j + 1] == "'":
                        seg.append("'")
                        j += 2
                        continue
                    break
                seg.append(s[j])
                j += 1
            if j < n:  # closed: the quoted part, then the rest of the word
                buf.extend(seg)
                i = j + 1
        inq = False
        while i < n:
            c = s[i]
            if c in " \t" and not inq:
                break
            if c == "\\":
                k = i
                while k < n and s[k] == "\\":
                    k += 1
                nb = k - i
                if k < n and s[k] == '"':
                    buf.append("\\" * (nb // 2))
                    if nb % 2:
                        buf.append('"')
                        i = k + 1
                    else:
                        i = k
                else:
                    buf.append("\\" * nb)
                    i = k
                continue
            if c == '"':
                if inq and i + 1 < n and s[i + 1] == '"':
                    buf.append('"')
                    i += 2
                    continue
                inq = not inq
                i += 1
                continue
            buf.append(c)
            i += 1
        args.append("".join(buf))


def is_python_command(arg0: str) -> bool:
    return bool(_PY_NAME_RE.match(os.path.basename(arg0)))


def rewrite_python(cmd: list[str], executable: str | None = None) -> list[str]:
    """If argv[0] is a BARE interpreter command name (python / python3 /
    python3.14 / py / python.exe, no directory part), replace it with
    ``sys.executable`` and, after a ``py`` launcher, drop its version
    selection flags (-3, -3.14, -3.14-64, -V:3.14, -V:COMPANY/TAG).
    An explicit interpreter path (``.venv/Scripts/python.exe``,
    ``/usr/bin/python3``) is kept: it is the user's choice of environment."""
    if not cmd:
        return list(cmd)
    exe = executable or sys.executable
    arg0 = cmd[0]
    if os.path.dirname(arg0) or "/" in arg0 or "\\" in arg0:
        return list(cmd)
    if not _PY_NAME_RE.match(arg0):
        return list(cmd)
    rest = list(cmd[1:])
    if _PY_LAUNCHER_RE.match(arg0):
        while rest and (_PY_VERSION_FLAG_RE.match(rest[0]) or _PY_TAG_FLAG_RE.match(rest[0])):
            rest.pop(0)
    return [exe] + rest


def rewrite_notice(cmd: list[str], real_cmd: list[str]) -> str | None:
    """A warning when ``rewrite_python`` replaced an interpreter VERSION the
    user asked for (``py -3.12``, ``py -V:Company/Tag``, ``python3.12``) by
    forkpoint's own interpreter of another version; None when nothing was
    asked for or the versions agree."""
    if not cmd or not real_cmd or real_cmd[0] == cmd[0] or not _PY_NAME_RE.match(cmd[0]):
        return None
    asked = []
    m = re.match(r"^python(\d+(?:\.\d+)*)", cmd[0], re.IGNORECASE)
    if m:
        asked.append((cmd[0], m.group(1)))
    dropped = cmd[1: len(cmd) - (len(real_cmd) - 1)] if _PY_LAUNCHER_RE.match(cmd[0]) else []
    for sel in dropped:
        v = re.search(r"(\d+(?:\.\d+)?)", sel.split(":", 1)[-1] if ":" in sel else sel[1:])
        asked.append((f"{cmd[0]} {sel}", v.group(1) if v else None))
    have = f"{sys.version_info[0]}.{sys.version_info[1]}"
    for what, ver in asked:
        if ver is None or not (have == ver or have.startswith(ver + ".")):
            return (f"`{what}` was replaced by forkpoint's own interpreter (Python {have}, {sys.executable}); "
                    f"pass --no-rewrite to run the interpreter you asked for")
    return None


def python_flags(cmd: list[str]) -> set[str]:
    """Single-letter interpreter flags given before the script/-m/-c of a
    python command (e.g. {'I', 'u'} for ``python -Iu x.py``)."""
    flags: set[str] = set()
    if not cmd or not is_python_command(cmd[0]) and os.path.normcase(cmd[0]) != os.path.normcase(sys.executable):
        return flags
    i = 1
    while i < len(cmd):
        a = cmd[i]
        if not a.startswith("-") or a == "-":
            break
        if a in ("-c", "-m"):
            break
        if a.startswith("--"):
            i += 1
            continue
        if a in _PY_ARG_OPTS:
            i += 2
            continue
        letters = a[1:]
        for j, ch in enumerate(letters):
            if ch in "WX":
                break
            flags.add(ch)
        i += 1
    return flags


def injection_hint(cmd: list[str]) -> str:
    """Explain why no process was recorded."""
    flags = python_flags(cmd)
    bad = sorted(flags & {"I", "E", "S"})
    if bad:
        return (
            f"the child Python was started with -{''.join(bad)}, which ignores PYTHONPATH/site so the "
            "recorder cannot be injected; drop -I/-E/-S (or run the script with plain `python`)"
        )
    return (
        "no recorded Python process: the command may not run Python, may run a Python < 3.12, "
        "or may start Python with -I/-E/-S; try `forkpoint doctor`"
    )


# ---------------------------------------------------------------- spawning
def build_env(
    options: Options,
    traces_dir: str,
    root: str,
    run_index: int = 1,
    env_extra: dict | None = None,
    base_env: dict | None = None,
) -> dict:
    """The child environment (see module docstring)."""
    env = dict(os.environ if base_env is None else base_env)
    # env_extra first (it may carry the user's PYTHONPATH / PYTHONHASHSEED),
    # then the forkpoint injection, which always wins.
    for k, v in (env_extra or {}).items():
        if v is None:
            env.pop(k, None)
        else:
            env[k] = str(v)
    for k in list(env):
        if k.startswith("FORKPOINT_") and k in (
            "FORKPOINT_OUT", "FORKPOINT_ROOT", "FORKPOINT_OPTS", "FORKPOINT_PKG", "FORKPOINT_RUN_INDEX",
        ):
            del env[k]
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(BOOT_DIR) + (os.pathsep + existing if existing else "")
    env["FORKPOINT_OUT"] = str(traces_dir)
    env["FORKPOINT_ROOT"] = str(root)
    env["FORKPOINT_OPTS"] = json.dumps(options.recorder_opts())
    env["FORKPOINT_PKG"] = str(PKG_PARENT)
    env["FORKPOINT_RUN_INDEX"] = str(run_index)
    return env


def console_io_env(env: dict, streams=None) -> dict:
    """{"PYTHONIOENCODING": "utf-8"} when forkpoint runs in a Windows console
    (its stdout and stderr are both console handles) and ``env`` leaves the
    child's stdio encoding to Python's defaults; else {} (module docstring)."""
    if os.name != "nt":
        return {}
    if any(env.get(k) for k in ("PYTHONIOENCODING", "PYTHONUTF8", "PYTHONLEGACYWINDOWSSTDIO")):
        return {}
    from forkpoint.winterm import is_console

    outs = streams if streams is not None else (sys.__stdout__, sys.__stderr__)
    if outs and all(is_console(s) for s in outs):
        return {"PYTHONIOENCODING": "utf-8"}
    return {}


_ENCODE_ERR = re.compile(r"UnicodeEncodeError: '([\w-]+)' codec can't encode")


def encoding_hint(stderr: str, env: dict) -> str | None:
    """A warning for a child that died of a UnicodeEncodeError writing to
    its (file) stdout/stderr with a legacy code page, None otherwise."""
    m = _ENCODE_ERR.search(stderr or "")
    if not m or env.get("PYTHONIOENCODING") or env.get("PYTHONUTF8"):
        return None
    return (f"the program raised UnicodeEncodeError ('{m.group(1)}' codec): its output is redirected to a file, "
            f"which Python encodes with the legacy code page; set PYTHONIOENCODING=utf-8 (or PYTHONUTF8=1) to "
            f"record it as it runs in a UTF-8 console")


_STDIN: list = []  # [(bytes | None, warning | None)] once read
STDIN_WAIT = 10.0  # seconds to wait for EOF on a piped stdin that has data
STDIN_GRACE = 0.25  # seconds a pipe may take to deliver its first byte / EOF


def _pipe_ready(timeout: float) -> bool:
    """True when fd 0 (a pipe) has data or is at EOF within ``timeout``
    seconds; False for an idle pipe somebody keeps open (IDE / CI)."""
    deadline = time.monotonic() + timeout
    if os.name == "nt":
        try:
            import _winapi
            import msvcrt

            h = msvcrt.get_osfhandle(0)
        except (ImportError, OSError, ValueError):
            return False
        while True:
            try:
                avail = _winapi.PeekNamedPipe(h, 0)[0]
            except BrokenPipeError:
                return True  # the writer is gone: EOF
            except OSError:
                return False
            if avail:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.02)
    import select

    try:
        return bool(select.select([0], [], [], timeout)[0])
    except (OSError, ValueError):
        return False


def shared_stdin() -> tuple:
    """(bytes or None, warning or None): forkpoint's own stdin when it is a
    regular file, or a pipe that has data (or EOF) within STDIN_GRACE and
    reaches EOF within STDIN_WAIT seconds, read once per process and fed to
    every recorded run; None for a terminal, NUL, an idle pipe, a closed /
    unreadable stdin or an empty input."""
    if _STDIN:
        return _STDIN[0]
    import stat
    import threading

    data, warn = None, None
    try:
        mode = os.fstat(0).st_mode
        if stat.S_ISREG(mode) or (stat.S_ISFIFO(mode) and _pipe_ready(STDIN_GRACE)):
            chunks: list = []
            done = threading.Event()

            def _read() -> None:
                try:
                    while True:
                        b = os.read(0, 1 << 16)
                        if not b:
                            break
                        chunks.append(b)
                except OSError:
                    pass
                done.set()

            if stat.S_ISREG(mode):
                _read()
            else:
                threading.Thread(target=_read, name="forkpoint-stdin", daemon=True).start()
            if done.wait(STDIN_WAIT):
                data = b"".join(chunks) or None
            else:
                warn = (f"stdin is a pipe that did not reach end-of-file within {STDIN_WAIT:g} s; "
                        "the recorded program gets an empty stdin")
    except (OSError, ValueError):
        pass
    _STDIN.append((data, warn))
    return data, warn


def _decode_child(raw: bytes) -> str:
    """Child stdout/stderr bytes as text (universal newlines, like a text-mode
    read): UTF-8, else the ANSI code page / locale encoding the child used (it
    does not run in UTF-8 mode)."""
    return _decode_bytes(raw).replace("\r\n", "\n").replace("\r", "\n")


def _decode_bytes(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    enc = None
    if os.name == "nt":
        try:
            import _winapi

            enc = f"cp{_winapi.GetACP()}"
        except Exception:
            enc = None
    if enc is None:
        import locale

        enc = locale.getpreferredencoding(False) or "utf-8"
    try:
        return raw.decode(enc, errors="replace")
    except LookupError:
        return raw.decode("utf-8", errors="replace")


def kill_tree(proc: subprocess.Popen) -> None:
    """Kill ``proc`` and all its descendants. Never raises."""
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30,
            )
        else:
            try:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=10)
    except Exception:
        pass


def list_traces(traces_dir: str) -> list[ProcessTrace]:
    """All p<ordinal>-<pid>.fptrace[.gz] files in a directory, sorted by ordinal."""
    from forkpoint.tracefile.reader import read_header

    out = []
    d = Path(traces_dir)
    if not d.is_dir():
        return out
    for p in d.iterdir():
        m = re.match(r"^p(\d+)-(\d+)\.fptrace(\.gz)?$", p.name)
        if not m:
            continue
        hdr = read_header(str(p)) or {}
        out.append(ProcessTrace(ordinal=int(m.group(1)), pid=int(m.group(2)), path=str(p),
                                argv=list(hdr.get("argv") or []), header=hdr))
    out.sort(key=lambda t: t.ordinal)
    return out


_ENV_ASSIGN = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)


def split_env_prefix(cmd: list) -> tuple:
    """({NAME: value}, rest of the command) for leading ``NAME=value`` words
    (``SLOW_MS=200 python app.py``, POSIX shell syntax): commands run without
    a shell, so ``record_run`` puts them in the child's environment itself
    (fixer round 7). A command made only of assignments keeps them as the
    command (nothing to run)."""
    env: dict = {}
    i = 0
    while i < len(cmd):
        m = _ENV_ASSIGN.match(str(cmd[i]))
        if m is None:
            break
        env[m.group(1)] = m.group(2)
        i += 1
    if i >= len(cmd):
        return {}, list(cmd)
    return env, list(cmd[i:])


def record_run(
    cmd: list[str],
    options: Options,
    run_dir: str | os.PathLike,
    *,
    run_index: int = 1,
    label: str = "A",
    env_extra: dict | None = None,
    cwd: str | os.PathLike | None = None,
    root: str | None = None,
) -> RunResult:
    """Run ``cmd`` once with recording. Never raises for child failures:
    spawn errors are reported in ``RunResult.error`` (exit_code None), zero
    recorded processes in ``RunResult.hint``.

    cmd      argv list (use split_command for strings)
    run_dir  directory for this run (created); traces go to run_dir/traces
    run_index  value of FORKPOINT_RUN_INDEX (1-based by convention: run mode
             A=1, B=2; flaky run i = i; record = 1)
    cwd      child working directory (default: current cwd)
    root     project root for user-code filtering (default options.root_dir(cwd))
    """
    run_dir = Path(run_dir).resolve()  # FORKPOINT_OUT must not depend on the child's cwd
    traces_dir = run_dir / "traces"
    traces_dir.mkdir(parents=True, exist_ok=True)
    cwd_s = str(Path(cwd).resolve()) if cwd is not None else os.getcwd()
    root_s = root or options.root_dir(cwd_s)
    assigns, bare = split_env_prefix(list(cmd))
    if assigns:
        # ``SLOW_MS=200 python app.py``: the command runs without a shell, so forkpoint sets the
        # variables itself (they win over env_extra, e.g. run mode's PYTHONHASHSEED=0)
        env_extra = {**(env_extra or {}), **assigns}
    real_cmd = list(bare) if options.no_rewrite else rewrite_python(list(bare))
    env = build_env(options, str(traces_dir), root_s, run_index, env_extra)
    env.update(console_io_env(env))
    result = RunResult(cmd=real_cmd, original_cmd=list(cmd), cwd=cwd_s, root=root_s, run_dir=str(run_dir),
                       run_index=run_index, label=label, env_extra=dict(env_extra or {}))
    notice = rewrite_notice(list(cmd), real_cmd)
    if notice:
        result.warnings.append(notice)
    out_p, err_p = run_dir / "stdout.txt", run_dir / "stderr.txt"
    stdin_data, stdin_warn = shared_stdin()
    if stdin_warn:
        result.warnings.append(stdin_warn)
    in_p = run_dir / "stdin.bin"
    if stdin_data:
        in_p.write_bytes(stdin_data)
    t0 = time.monotonic()
    kwargs: dict = {}
    if os.name != "nt":
        kwargs["start_new_session"] = True
    try:
        with open(out_p, "wb") as fo, open(err_p, "wb") as fe, \
                (open(in_p, "rb") if stdin_data else open(os.devnull, "rb")) as fi:
            try:
                proc = subprocess.Popen(real_cmd, cwd=cwd_s, env=env, stdin=fi,
                                        stdout=fo, stderr=fe, shell=False, **kwargs)
            except (OSError, ValueError) as e:
                result.error = f"cannot start {real_cmd[0] if real_cmd else '<empty>'}: {e}"
                result.hint = "check the command; it is run without a shell"
                return result
            try:
                result.exit_code = proc.wait(timeout=options.timeout if options.timeout and options.timeout > 0 else None)
            except subprocess.TimeoutExpired:
                result.timed_out = True
                kill_tree(proc)
                result.exit_code = proc.returncode
            except KeyboardInterrupt:
                kill_tree(proc)
                raise
    finally:
        result.duration = time.monotonic() - t0
        for attr, p in (("stdout", out_p), ("stderr", err_p)):
            try:
                setattr(result, attr, _decode_child(p.read_bytes()))
            except OSError:
                pass
    hint = encoding_hint(result.stderr, env) if result.exit_code not in (0, None) else None
    if hint:
        result.warnings.append(hint)
    result.processes = list_traces(str(traces_dir))
    if not result.processes and result.error is None:
        result.hint = injection_hint(real_cmd)
    for p in result.processes[:1]:
        if trace_steps(p.path) == 0:
            result.warnings.append(
                f"process p{p.ordinal} (pid {p.pid}) recorded 0 steps: no code under the project root "
                f"{root_s} ran in it (cwd {cwd_s}); check --root / --include")
    return result


def trace_steps(path: str) -> int | None:
    """Step count from a trace footer (None if there is no footer or the
    file is gzip-compressed/unreadable). Reads only the file's tail."""
    try:
        with open(path, "rb") as fh:
            if fh.read(2) == b"\x1f\x8b":
                return None
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - 4096))
            tail = fh.read().decode("utf-8", "replace").rstrip("\n").rsplit("\n", 1)[-1]
        if not tail.startswith('{"k":"end"'):
            return None
        return int(json.loads(tail).get("steps", 0))
    except (OSError, ValueError, TypeError):
        return None


def select_process(result: RunResult, selector: str | None = None) -> ProcessTrace:
    """Pick the process to diff: ``None`` -> ordinal 0; digits -> that ordinal;
    otherwise a regex searched in ' '.join(argv) and in the command line as
    started (``sys.orig_argv``: ``-m module`` names, D49). Raises RecordingError (with
    the injection hint) when nothing was recorded or nothing matches."""
    if not result.processes:
        msg = "0 processes recorded"
        if result.error:
            msg += f" ({result.error})"
        raise RecordingError(msg, result.hint or injection_hint(result.cmd))
    if selector is None or selector == "":
        return result.processes[0]
    if selector.isdigit():
        n = int(selector)
        for p in result.processes:
            if p.ordinal == n:
                return p
        raise RecordingError(f"no recorded process with ordinal {n}",
                             "recorded: " + "; ".join(p.label for p in result.processes))
    try:
        rx = re.compile(selector)
    except re.error as e:
        raise RecordingError(f"invalid --process regex {selector!r}: {e}",
                             "use an ordinal (0, 1, ...) or a valid regular expression") from None
    for p in result.processes:
        # sys.argv and sys.orig_argv: `--process jobs.worker` finds `python -m jobs.worker`
        if rx.search(" ".join(p.argv)) or rx.search(p.command_line):
            return p
    raise RecordingError(f"no recorded process matches {selector!r}",
                         "recorded: " + "; ".join(p.label for p in result.processes))
