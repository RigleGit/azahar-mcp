"""azahar-mcp: script, observe and debug Nintendo 3DS apps running in Azahar."""

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("azahar-mcp")
except PackageNotFoundError:  # running from a source tree without an install
    __version__ = "0.0.0"
