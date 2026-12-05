"""Safe JSON persistence for recording and mesh sidecar files.

Blender 5.1 ships with Python's :mod:`compression.zstd`.  Keeping the codec
behind this small module makes recording files portable while avoiding a hard
dependency on a system ``zstd`` executable.  All writes are atomic so a crash
or an interrupted periodic save cannot leave the previous recording corrupt.
"""

from __future__ import annotations

import gzip
import json
import os
from typing import Any


try:  # Python 3.14+, used by Blender 5.1.
    from compression import zstd as _stdlib_zstd
except ImportError:  # pragma: no cover - exercised by older dev interpreters.
    _stdlib_zstd = None

try:  # Optional fallback for running the loader outside Blender.
    import zstandard as _third_party_zstd
except ImportError:  # pragma: no cover - dependency is intentionally optional.
    _third_party_zstd = None


def stdlib_zstd_available() -> bool:
    """Return whether Python's standard-library Zstandard codec is available."""
    return _stdlib_zstd is not None


def zstd_available() -> bool:
    """Return whether any in-process Zstandard compatibility codec is available."""
    return _stdlib_zstd is not None or _third_party_zstd is not None


def compression_from_path(path: str | os.PathLike[str]) -> str:
    """Infer ``json``, ``gzip`` or ``zstd`` from a file name."""
    value = os.fspath(path).lower()
    if value.endswith(".zst"):
        return "zstd"
    if value.endswith(".gz"):
        return "gzip"
    return "json"


def read_json(path: str | os.PathLike[str]) -> Any:
    """Read JSON from an uncompressed, gzip, or Zstandard file."""
    path = os.fspath(path)
    compression = compression_from_path(path)
    if compression == "gzip":
        with gzip.open(path, "rt", encoding="utf-8") as stream:
            return json.load(stream)
    if compression == "zstd":
        if _stdlib_zstd is not None:
            with _stdlib_zstd.open(path, "rt", encoding="utf-8") as stream:
                return json.load(stream)
        if _third_party_zstd is not None:
            with open(path, "rb") as stream:
                raw = _third_party_zstd.ZstdDecompressor().stream_reader(stream)
                try:
                    return json.loads(raw.read().decode("utf-8"))
                finally:
                    raw.close()
        raise RuntimeError("Zstandard support is unavailable")
    with open(path, "r", encoding="utf-8") as stream:
        return json.load(stream)


def write_json(
    path: str | os.PathLike[str],
    data: Any,
    *,
    compact: bool = False,
    atomic: bool = True,
    compression_level: int | None = None,
) -> int:
    """Write JSON and return the resulting number of bytes.

    The compression format is inferred from *path*.  ``compression_level``
    overrides the codec default when callers prefer a faster checkpoint over
    the smaller final output.  With ``atomic=True`` the data is written next
    to the destination and installed with ``os.replace``.  This also works
    when a periodic save replaces an existing file.
    """
    path = os.path.abspath(os.fspath(path))
    parent = os.path.dirname(path)
    os.makedirs(parent, exist_ok=True)
    target = f"{path}.tmp" if atomic else path
    compression = compression_from_path(path)
    kwargs = {
        "ensure_ascii": False,
        "allow_nan": False,
        "separators": (",", ":") if compact else None,
    }
    if not compact:
        kwargs["indent"] = 2

    try:
        if compression == "gzip":
            level = 8 if compression_level is None else compression_level
            with gzip.open(
                target,
                "wt",
                encoding="utf-8",
                compresslevel=level,
            ) as stream:
                json.dump(data, stream, **kwargs)
        elif compression == "zstd":
            level = 10 if compression_level is None else compression_level
            if _stdlib_zstd is not None:
                with _stdlib_zstd.open(
                    target,
                    "wt",
                    encoding="utf-8",
                    level=level,
                ) as stream:
                    json.dump(data, stream, **kwargs)
            elif _third_party_zstd is not None:
                payload = json.dumps(data, **kwargs).encode("utf-8")
                compressed = _third_party_zstd.ZstdCompressor(
                    level=level,
                ).compress(payload)
                with open(target, "wb") as stream:
                    stream.write(compressed)
            else:
                raise RuntimeError("Zstandard support is unavailable")
        else:
            with open(target, "w", encoding="utf-8") as stream:
                json.dump(data, stream, **kwargs)

        if atomic:
            os.replace(target, path)
        return os.path.getsize(path)
    except Exception:
        if atomic:
            try:
                os.unlink(target)
            except OSError:
                pass
        raise


def safe_sidecar_name(display_name: str, identity: str, suffix: str) -> str:
    """Build a readable filename that cannot escape its sidecar directory."""
    import hashlib
    import re

    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", display_name).strip("._")
    stem = (stem or "object")[:48]
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
    return f"{stem}_{digest}{suffix}"


def resolve_relative_path(base_dir: str, value: str) -> str:
    """Resolve a recording-relative path without changing legacy absolutes."""
    if os.path.isabs(value):
        return os.path.normpath(value)
    return os.path.normpath(os.path.join(base_dir, value))
