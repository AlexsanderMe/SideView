from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING

from ._backend import NativeWebViewError

if TYPE_CHECKING:
    from .widget import NativeWebView

try:
    __version__ = version("sideview")
except PackageNotFoundError:
    __version__ = "0+unknown"

__all__ = ["NativeWebView", "NativeWebViewError", "__version__"]


def __getattr__(name: str):
    if name == "NativeWebView":
        from .widget import NativeWebView

        globals()[name] = NativeWebView
        return NativeWebView
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
