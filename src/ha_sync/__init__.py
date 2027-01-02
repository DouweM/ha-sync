"""Home Assistant UI/YAML Sync Tool."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("ha-sync")
except PackageNotFoundError:  # Running from an uninstalled source checkout.
    __version__ = "unknown"
