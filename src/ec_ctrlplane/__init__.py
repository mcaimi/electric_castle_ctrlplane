"""Control plane for electric_castle: backend proxy and web UI host."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("ec-ctrlplane")
except PackageNotFoundError:  # pragma: no cover - running from a source tree
    __version__ = "0.0.0"
