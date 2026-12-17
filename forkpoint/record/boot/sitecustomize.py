"""forkpoint child bootstrap (imported automatically by `site` because the
runner prepends this directory to PYTHONPATH).

1. Imports the recorder from FORKPOINT_PKG (the directory containing the
   ``forkpoint`` package) under the private package name ``_forkpoint_rec``
   (``_forkpoint_rec.record.recorder``): nothing named ``forkpoint`` is put
   into sys.modules and sys.path is not changed, so a program with its own
   ``forkpoint`` module imports that one. The recording modules use relative
   imports only and never import ``forkpoint.*`` lazily.
2. Chains to the *real* sitecustomize (if any) found on sys.path without this
   directory, executes it and installs it as ``sys.modules['sitecustomize']``.
3. If FORKPOINT_OUT is set, starts the recorder (which registers atexit stop):
   ``record/recorder.py`` (sys.monitoring), or ``record/settrace_rec.py`` when
   ``sys.monitoring`` is missing (Python < 3.12) or FORKPOINT_RECORDER=settrace
   (FORKPOINT_RECORDER=monitoring forces the former; default ``auto``).
4. Removes this boot directory from sys.path so the target program sees an
   unmodified path.

Never raises: failures print one line to stderr and the program continues
unrecorded.
"""

import os
import sys


#: package name the recorder is imported under inside the recorded program
PRIVATE = "_forkpoint_rec"


def _load_private(pkg_dir, name):
    """Import ``<pkg_dir>/record/<name>.py`` as ``_forkpoint_rec.record.<name>``
    (``_forkpoint_rec`` is the forkpoint package directory registered under a
    private name, so relative imports inside the recorder resolve to it)."""
    _bse = sys.modules.get("_frozen_importlib_external")
    _bs = sys.modules.get("_frozen_importlib")
    if _bse is None or _bs is None:  # pragma: no cover
        from importlib.util import module_from_spec, spec_from_file_location
    else:
        module_from_spec = _bs.module_from_spec
        spec_from_file_location = _bse.spec_from_file_location
    if PRIVATE not in sys.modules:
        spec = spec_from_file_location(PRIVATE, os.path.join(pkg_dir, "__init__.py"),
                                       submodule_search_locations=[pkg_dir])
        mod = module_from_spec(spec)
        sys.modules[PRIVATE] = mod
        try:
            spec.loader.exec_module(mod)
        except BaseException:
            sys.modules.pop(PRIVATE, None)
            raise
    full = PRIVATE + ".record." + name
    __import__(full)
    return sys.modules[full]


def _boot():
    here = os.path.dirname(os.path.abspath(__file__))
    norm_here = os.path.normcase(here)

    def _is_here(p):
        try:
            return os.path.normcase(os.path.abspath(p or ".")) == norm_here
        except Exception:
            return False

    # 2. chain to the real sitecustomize
    try:
        # the frozen importlib modules are always loaded; using them avoids
        # importing the importlib package (and its dependencies) into the program
        _bse = sys.modules.get("_frozen_importlib_external")
        _bs = sys.modules.get("_frozen_importlib")
        if _bse is None or _bs is None:  # pragma: no cover
            from importlib.machinery import PathFinder
            from importlib.util import module_from_spec
        else:
            PathFinder = _bse.PathFinder
            module_from_spec = _bs.module_from_spec

        path_wo = [p for p in sys.path if not _is_here(p)]
        spec = PathFinder.find_spec("sitecustomize", path_wo)
        if spec is not None and spec.loader is not None:
            mod = module_from_spec(spec)
            me = sys.modules.get("sitecustomize")
            sys.modules["sitecustomize"] = mod
            try:
                spec.loader.exec_module(mod)
            except Exception:
                if me is not None:
                    sys.modules["sitecustomize"] = me
                raise
    except Exception as e:  # the user's sitecustomize failed: report like site does
        try:
            sys.stderr.write(f"forkpoint: error in chained sitecustomize: {type(e).__name__}: {e}\n")
        except Exception:
            pass

    # 1 + 3. start the recorder, loaded under a PRIVATE package name so that a
    # program with its own module or package called ``forkpoint`` imports
    # its own (nothing named ``forkpoint`` enters sys.modules and sys.path is
    # never touched); the recorder modules use relative imports only
    if os.environ.get("FORKPOINT_OUT"):
        pkg = os.environ.get("FORKPOINT_PKG") or os.path.dirname(os.path.dirname(os.path.dirname(here)))
        try:
            # FORKPOINT_RECORDER: auto (default) | monitoring | settrace (fallback recorder)
            which = (os.environ.get("FORKPOINT_RECORDER") or "auto").strip().lower()
            if which == "settrace" or (which != "monitoring" and not hasattr(sys, "monitoring")):
                name = "settrace_rec"
            else:
                name = "recorder"
            recorder = _load_private(os.path.join(pkg, "forkpoint"), name)
            recorder.start()
        except Exception as e:
            try:
                sys.stderr.write(f"forkpoint: recorder failed to start: {type(e).__name__}: {e}\n")
            except Exception:
                pass

    # 4. hide the boot dir from the target program
    sys.path[:] = [p for p in sys.path if not _is_here(p)]


_boot()
del _boot
