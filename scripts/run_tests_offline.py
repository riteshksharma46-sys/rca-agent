"""Offline test runner — works without pytest.

Uses tests/conftest.py stubs for missing deps (loguru, tenacity, mcp, chromadb).
Walks test_*.py, invokes functions named test_*, reports pass/fail/skip.

Usage:
    python scripts/run_tests_offline.py
    python scripts/run_tests_offline.py -v tests/test_requirements.py
"""

from __future__ import annotations

import inspect
import sys
import traceback
from pathlib import Path
from types import ModuleType

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

# Activate stubs
import tests.conftest  # noqa: F401,E402 (side-effect: installs stubs)


# ---------------------------------------------------------------------------
# Minimal pytest shim
# ---------------------------------------------------------------------------
class _Skipped(Exception): pass


class _PytestShim:
    class _Raises:
        def __init__(self, exc_type, match=None):
            self.exc_type = exc_type
            self.match = match
            self.exception = None
        def __enter__(self): return self
        def __exit__(self, exc_type, exc, tb):
            if exc is None:
                raise AssertionError(f"did not raise {self.exc_type.__name__}")
            if not issubclass(exc_type, self.exc_type):
                return False
            if self.match and self.match not in str(exc):
                raise AssertionError(
                    f"raised {exc_type.__name__} but message {exc!r} did not match {self.match!r}"
                )
            self.exception = exc
            return True

    @staticmethod
    def raises(exc_type, match=None):
        return _PytestShim._Raises(exc_type, match)

    @staticmethod
    def skip(msg="skipped"):
        raise _Skipped(msg)

    @staticmethod
    def fail(msg="fail"):
        raise AssertionError(msg)

    @staticmethod
    def fixture(*a, **kw):
        def deco(fn): return fn
        if a and callable(a[0]):
            return a[0]
        return deco

    class mark:
        @staticmethod
        def parametrize(param_names, values):
            def deco(fn):
                fn._parametrize = (param_names, values)
                return fn
            return deco


sys.modules["pytest"] = _PytestShim  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Fixture shims: tmp_path, monkeypatch
# ---------------------------------------------------------------------------
class _MonkeyPatch:
    def __init__(self):
        self._env_backup = {}
        self._attr_backup = []
    def setenv(self, k, v):
        self._env_backup.setdefault(k, __import__("os").environ.get(k))
        __import__("os").environ[k] = v
    def delenv(self, k, raising=True):
        import os
        self._env_backup.setdefault(k, os.environ.get(k))
        os.environ.pop(k, None)
    def setattr(self, target, name_or_value, value=None):
        # support monkeypatch.setattr(mod, "name", value) OR monkeypatch.setattr(mod.name, value)
        if value is None:
            # Not supported in our tests; fall back to no-op
            return
        self._attr_backup.append((target, name_or_value, getattr(target, name_or_value, None)))
        setattr(target, name_or_value, value)
    def undo(self):
        import os
        for k, v in self._env_backup.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        for target, name, old in reversed(self._attr_backup):
            try:
                setattr(target, name, old)
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------
def _expand_parametrize(fn):
    meta = getattr(fn, "_parametrize", None)
    if not meta:
        yield fn.__name__, fn, ()
        return
    names, values = meta
    name_list = [n.strip() for n in names.split(",")] if isinstance(names, str) else list(names)
    for vals in values:
        if not isinstance(vals, (tuple, list)):
            vals = (vals,)
        label = ",".join(str(v)[:30] for v in vals)
        yield f"{fn.__name__}[{label}]", fn, tuple(vals)


def _run_one(name, fn, args):
    import tempfile

    sig = inspect.signature(fn)
    kwargs = {}
    mpatch = None
    tmp = None
    for pname in sig.parameters:
        if pname == "tmp_path":
            tmp = Path(tempfile.mkdtemp())
            kwargs["tmp_path"] = tmp
        elif pname == "monkeypatch":
            mpatch = _MonkeyPatch()
            kwargs["monkeypatch"] = mpatch
    # fill positional args from parametrize
    names = list(sig.parameters)
    param_names = [n for n in names if n not in kwargs]
    for n, v in zip(param_names, args):
        kwargs[n] = v
    try:
        fn(**kwargs)
        return "PASS", None
    except _Skipped as s:
        return "SKIP", str(s)
    except Exception:
        return "FAIL", traceback.format_exc()
    finally:
        if mpatch:
            mpatch.undo()


def discover(paths):
    for p in paths:
        pp = Path(p)
        if pp.is_file():
            yield pp
        else:
            yield from pp.rglob("test_*.py")


def load_module(path: Path) -> ModuleType:
    import importlib.util

    # tests/ package layout
    rel = path.relative_to(PROJECT_ROOT).with_suffix("")
    modname = ".".join(rel.parts)
    spec = importlib.util.spec_from_file_location(modname, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[modname] = mod
    spec.loader.exec_module(mod)
    return mod


def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("paths", nargs="*", default=[str(PROJECT_ROOT / "tests")])
    parser.add_argument("-v", "--verbose", action="store_true")
    parser.add_argument("--failfast", action="store_true")
    args = parser.parse_args()

    totals = {"PASS": 0, "FAIL": 0, "SKIP": 0}
    failures = []

    for path in discover(args.paths):
        if path.name == "conftest.py":
            continue
        try:
            mod = load_module(path)
        except Exception as exc:  # noqa: BLE001
            print(f"LOAD-FAIL {path}: {exc}")
            totals["FAIL"] += 1
            failures.append((str(path), traceback.format_exc()))
            continue

        print(f"\n--- {path.relative_to(PROJECT_ROOT)} ---")
        for attr in dir(mod):
            if not attr.startswith("test_"):
                continue
            fn = getattr(mod, attr)
            if not callable(fn):
                continue
            for label, target, args_ in _expand_parametrize(fn):
                status, info = _run_one(label, target, args_)
                totals[status] += 1
                marker = {"PASS": "✓", "FAIL": "✗", "SKIP": "—"}[status]
                if args.verbose or status != "PASS":
                    print(f"  {marker} {label}")
                    if status == "FAIL" and info:
                        print("\n".join("      " + l for l in info.splitlines()))
                if status == "FAIL":
                    failures.append((f"{path.name}::{label}", info))
                    if args.failfast:
                        break

    print("\n" + "=" * 60)
    print(f"{totals['PASS']} passed  {totals['FAIL']} failed  {totals['SKIP']} skipped")
    sys.exit(1 if totals["FAIL"] else 0)


if __name__ == "__main__":
    main()
