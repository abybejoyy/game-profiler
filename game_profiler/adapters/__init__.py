"""Adapter registry. Modules are imported lazily; a missing or broken adapter module
never breaks importing this package (see load_errors)."""
from __future__ import annotations

import importlib
import inspect
from typing import Dict, List, Optional, Type

from .. import model

DETECT_ORDER = ["git", "hg", "svn", "p4", "plastic"]
load_errors: Dict[str, str] = {}
_cache: Dict[str, Optional[Type[model.Adapter]]] = {}


def get(name: str) -> Optional[Type[model.Adapter]]:
    """Adapter class for a vcs name, or None if the module is absent/broken."""
    if name in _cache:
        return _cache[name]
    cls = None
    try:
        mod = importlib.import_module("%s.%s" % (__name__, name))
        cls = getattr(mod, "ADAPTER", None)
        if cls is None:
            for _, obj in inspect.getmembers(mod, inspect.isclass):
                if issubclass(obj, model.Adapter) and obj is not model.Adapter \
                        and not inspect.isabstract(obj) and getattr(obj, "vcs", "") == name:
                    cls = obj
                    break
        if cls is None:
            load_errors[name] = "no Adapter subclass with vcs=%r" % name
    except ModuleNotFoundError as e:
        if e.name != "%s.%s" % (__name__, name):
            load_errors[name] = "missing dependency: %s" % e.name
    except Exception as e:  # a broken module must not crash the CLI
        load_errors[name] = "%s: %s" % (type(e).__name__, e)
    _cache[name] = cls
    return cls


def available() -> List[str]:
    return [n for n in DETECT_ORDER if get(n) is not None]


def detect(source: str) -> Optional[Type[model.Adapter]]:
    for name in DETECT_ORDER:
        cls = get(name)
        if cls is None:
            continue
        try:
            if cls.detect(source):
                return cls
        except Exception as e:
            load_errors["detect:" + name] = "%s: %s" % (type(e).__name__, e)
    return None
