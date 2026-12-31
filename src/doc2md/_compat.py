"""Re-export shims for the v2 module names (``pdf_to_markdown``, ``rag_module``,
``batch_convert``). Removed in v4.0 (Phase 5).

A shim is a module object whose attributes resolve live from the doc2md modules
that now own the code. Assigning an attribute on the shim (as
``monkeypatch.setattr(pdf_to_markdown, "CONFIG_FILE", ...)`` does) rebinds that
name in every loaded doc2md module that holds the same object, so patches keep
reaching the moved code exactly as they did when it all lived in one file.
"""
import importlib
import sys
import types

_MISSING = object()
_FORWARDED_DUNDERS = {"__version__", "__version_date__"}


class ShimModule(types.ModuleType):
    def _shim_sources(self):
        return [importlib.import_module(name) for name in self.__dict__["_shim_source_names"]]

    def __getattr__(self, name):
        if name.startswith("__") and name.endswith("__") and name not in _FORWARDED_DUNDERS:
            raise AttributeError(name)
        aliases = self.__dict__.get("_shim_aliases", {})
        lookup = aliases.get(name, name)
        for module in self._shim_sources():
            if lookup in module.__dict__:
                return module.__dict__[lookup]
        raise AttributeError(f"module {self.__name__!r} has no attribute {name!r}")

    def _shim_rebind(self, name, old, value):
        lookup = self.__dict__.get("_shim_aliases", {}).get(name, name)
        targets = [module for key, module in list(sys.modules.items())
                   if (key == "doc2md" or key.startswith("doc2md.")) and module is not None
                   and old is not _MISSING and module.__dict__.get(lookup, _MISSING) is old]
        for module in targets:
            setattr(module, lookup, value)
        return bool(targets)

    def __setattr__(self, name, value):
        if name.startswith("_shim_") or (name.startswith("__") and name.endswith("__")):
            return super().__setattr__(name, value)
        if name in self.__dict__:
            return super().__setattr__(name, value)
        try:
            old = getattr(self, name)
        except AttributeError:
            old = _MISSING
        if not self._shim_rebind(name, old, value):
            return super().__setattr__(name, value)
        # pytest's monkeypatch sees no entry in the shim's own __dict__ and so
        # undoes the patch with delattr(); remember what to restore.
        self.__dict__.setdefault("_shim_saved", {}).setdefault(name, []).append(old)

    def __delattr__(self, name):
        if name in self.__dict__:
            return super().__delattr__(name)
        saved = self.__dict__.get("_shim_saved", {}).get(name)
        if not saved:
            raise AttributeError(name)
        self._shim_rebind(name, getattr(self, name), saved.pop())

    def __dir__(self):
        names = set(self.__dict__)
        for module in self._shim_sources():
            names.update(k for k in module.__dict__ if not k.startswith("__"))
        return sorted(names)


def _wildcard_names(sources):
    """What ``from <shim> import *`` exports: each source's ``__all__`` if it
    has one (rag_module's v2 list), else its public non-module names."""
    names = []
    for module in sources:
        public = getattr(module, "__all__", None)
        if public is None:
            public = [key for key, value in module.__dict__.items()
                      if not key.startswith("_") and not isinstance(value, types.ModuleType)]
        names.extend(name for name in public if name not in names)
    return names


def install(module_name, sources, aliases=None, exports=None):
    """Turn ``sys.modules[module_name]`` into a live re-export of ``sources``.

    ``exports`` fixes the ``import *`` names (the v2 module's public names);
    by default they are derived from the sources.
    """
    module = sys.modules[module_name]
    loaded = [importlib.import_module(name) for name in sources]
    module.__all__ = list(exports) if exports is not None else (
        _wildcard_names(loaded) + [a for a in (aliases or {}) if not a.startswith("_")])
    module.__class__ = ShimModule
    module._shim_source_names = tuple(sources)
    module._shim_aliases = dict(aliases or {})
    return module
