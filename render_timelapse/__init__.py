"""Register and unregister the add-on modules."""

import tomllib
from pathlib import Path

from . import history_ui, preferences, panel, rendering, tracking
from .log import get_logger

# Logging object instead of print
_logger = get_logger()

# Load version for logging
_manifest = tomllib.loads(Path(__file__).with_name("blender_manifest.toml").read_text())
_manifest_version = _manifest["version"]
_version = ".".join(_manifest_version.split(".")[:2])

# Modules that the add-on registers
_modules = (preferences, panel, tracking, rendering, history_ui)
_registered = False


def register():
    global _registered
    if _registered:
        return
    completed = []
    try:
        for module in _modules:
            module.register()
            completed.append(module)
    except Exception:
        for module in reversed(completed):
            try:
                module.unregister()
            except Exception:
                _logger.exception("Registration rollback failed for %s", module.__name__)
        raise
    _registered = True
    _logger.debug(f"v{_version} registered")


def unregister():
    global _registered
    if not _registered:
        return
    for module in reversed(_modules):
        module.unregister()
    _registered = False
    _logger.debug("unregistered\n")
