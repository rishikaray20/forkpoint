"""User-code predicate for the recorder.

A code object is *user code* (recorded) when its filename satisfies, in order:

1. matches an ``exclude`` glob              -> NOT user
2. matches an ``include`` glob              -> user (even inside site-packages)
3. starts with '<' (``<string>``, ``<frozen …>``, ``<stdin>``) -> NOT user
4. inside the forkpoint package directory    -> NOT user
5. inside the stdlib / site-packages / dist-packages / sys.prefix Lib dirs -> NOT user
6. inside ``root``                           -> user
7. otherwise                                 -> NOT user

Path identity: both the root and every filename are CANONICALISED the same
way before comparing -- ``os.path.realpath`` (resolves symlinks, junctions
and 8.3 short names on Windows) then ``os.path.normcase``. The result is
cached per filename. So a cwd reached through a junction / symlink / short
name, whose ``co_filename`` keeps that spelling, still matches a root that
``Path.resolve()`` expanded (and vice versa).

Globs use fnmatch semantics ('*' also matches '/') and are tested against both
the root-relative path (``/`` separators) and the absolute path (``/``
separators). On Windows comparisons are case-insensitive (os.path.normcase).

File identity in traces: :meth:`CodeFilter.relpath` returns the root-relative
path with '/' separators for files under root (computed on the canonical
paths, so it is the same whatever spelling the program used), otherwise the
absolute path with '/' separators.

Only ``os``/``sys``/``site`` are needed at import time (``fnmatch`` is
imported lazily when globs are given), so recording preloads as few modules
as possible into the target program.
"""

from __future__ import annotations

import os
import sys

_PKG_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # .../forkpoint


def _canon(p: str) -> str:
    """realpath + normcase (falls back to abspath if realpath fails)."""
    try:
        return os.path.normcase(os.path.realpath(p))
    except (OSError, ValueError):
        return os.path.normcase(os.path.abspath(p))


def _real(p: str) -> str:
    try:
        return os.path.realpath(p)
    except (OSError, ValueError):
        return os.path.abspath(p)


_norm = _canon  # backward-compatible name


def _slash(p: str) -> str:
    return p.replace("\\", "/")


def library_dirs() -> list[str]:
    """Canonical directories whose files are never user code (unless included):
    the stdlib (dirname of ``os.__file__``), site-packages directories
    (``site.getsitepackages`` / user site) and ``<prefix>/Lib|lib|DLLs`` for
    sys.prefix, sys.base_prefix and sys.exec_prefix."""
    dirs: set[str] = set()
    try:
        dirs.add(_canon(os.path.dirname(os.__file__)))
    except Exception:
        pass
    try:
        import site

        for p in list(getattr(site, "getsitepackages", lambda: [])()) + [getattr(site, "getusersitepackages",
                                                                               lambda: "")()]:
            if p:
                dirs.add(_canon(p))
    except Exception:
        pass
    for prefix in {sys.prefix, sys.base_prefix, getattr(sys, "exec_prefix", sys.prefix)}:
        for sub in ("Lib", "lib", "DLLs"):
            cand = os.path.join(prefix, sub)
            if os.path.isdir(cand):
                dirs.add(_canon(cand))
    return sorted(dirs)


class CodeFilter:
    """Caches ``is_user(filename)`` and ``relpath(filename)`` decisions."""

    def __init__(self, root: str, include=(), exclude=(), extra_library_dirs=()) -> None:
        self.root = _canon(root)
        self.root_real = _real(root)
        self.root_display = _slash(self.root_real)
        self.include = [os.path.normcase(_slash(g)) for g in include]
        self.exclude = [os.path.normcase(_slash(g)) for g in exclude]
        self.pkg_dir = _canon(_PKG_DIR)
        self.lib_dirs = library_dirs() + [_canon(d) for d in extra_library_dirs]
        self._user: dict[str, bool] = {}
        self._rel: dict[str, str] = {}

    @staticmethod
    def _under(path: str, directory: str) -> bool:
        return path == directory or path.startswith(directory.rstrip("\\/") + os.sep)

    def _globbed(self, norm_abs: str, globs: list[str]) -> bool:
        if not globs:
            return False
        from fnmatch import fnmatchcase

        rel = os.path.normcase(self.relpath_of_norm(norm_abs))
        absn = _slash(norm_abs)
        return any(fnmatchcase(rel, g) or fnmatchcase(absn, g) for g in globs)

    def relpath_of_norm(self, norm_abs: str) -> str:
        if self._under(norm_abs, self.root):
            return _slash(os.path.relpath(norm_abs, self.root))
        return _slash(norm_abs)

    def is_user(self, filename: str) -> bool:
        cached = self._user.get(filename)
        if cached is not None:
            return cached
        result = self._decide(filename)
        self._user[filename] = result
        return result

    def _decide(self, filename: str) -> bool:
        if not filename or filename.startswith("<"):
            # synthetic sources still obey an explicit include such as "<string>"
            if not self.include:
                return False
            from fnmatch import fnmatchcase

            return any(fnmatchcase(filename, g) for g in self.include)
        try:
            n = _canon(filename)
        except Exception:
            return False
        if self._globbed(n, self.exclude):
            return False
        if self._globbed(n, self.include):
            return True
        if self._under(n, self.pkg_dir):
            return False
        parts = n.replace("\\", "/").split("/")
        if "site-packages" in parts or "dist-packages" in parts:
            return False
        for d in self.lib_dirs:
            if self._under(n, d):
                return False
        return self._under(n, self.root)

    def relpath(self, filename: str) -> str:
        """Root-relative '/'-separated path (or absolute '/' path if outside root).
        Case is preserved from the canonical (realpath) spelling."""
        cached = self._rel.get(filename)
        if cached is not None:
            return cached
        if filename.startswith("<"):
            rel = filename
        else:
            real = _real(filename)
            if self._under(os.path.normcase(real), self.root):
                rel = _slash(os.path.relpath(real, self.root_real))
            else:
                rel = _slash(real)
        self._rel[filename] = rel
        return rel
