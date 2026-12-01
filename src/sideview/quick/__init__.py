from pathlib import Path
from typing import TYPE_CHECKING

from PySide6 import QtCore, QtGui
from PySide6.QtQml import qmlRegisterType

from .._backend import NativeWebViewError

if TYPE_CHECKING:
    from ._projection import SideViewFrameOutput

_registered = False


def register_types() -> None:
    """Register the SideView QML module before loading a QQmlEngine's components."""
    global _registered
    if QtCore.QLibraryInfo.version() < QtCore.QVersionNumber(6, 8):
        raise NativeWebViewError("SideView for Qt Quick requires PySide6 6.8 or later.")
    app = QtGui.QGuiApplication.instance()
    if not isinstance(app, QtGui.QGuiApplication) or app.thread() != QtCore.QThread.currentThread():
        raise NativeWebViewError("Register SideView on the QGuiApplication thread.")
    if _registered:
        return

    from ._browser import QuickBrowser
    from ._frames import FrameItem
    from ._projection import SideViewFrameOutput, SideViewProjection

    qmlRegisterType(QuickBrowser, "SideView.Internal", 1, 0, "BrowserItem")
    qmlRegisterType(FrameItem, "SideView.Internal", 1, 0, "FrameItem")
    component = Path(__file__).resolve().with_name("SideView.qml")
    qmlRegisterType(QtCore.QUrl.fromLocalFile(str(component)), "SideView", 1, 0, "SideView")
    qmlRegisterType(SideViewProjection, "SideView", 1, 0, "SideViewProjection")
    qmlRegisterType(SideViewFrameOutput, "SideView", 1, 0, "SideViewFrameOutput")
    _registered = True


def __getattr__(name: str):
    if name == "SideViewFrameOutput":
        from ._projection import SideViewFrameOutput

        return SideViewFrameOutput
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = ["SideViewFrameOutput", "register_types"]
