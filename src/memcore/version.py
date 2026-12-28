"""Installed package metadata, with a source checkout fallback."""
from importlib.metadata import PackageNotFoundError, version

SOURCE_VERSION = "0.6.0"

try:
    __version__ = version("memcore")
except PackageNotFoundError:
    __version__ = SOURCE_VERSION
