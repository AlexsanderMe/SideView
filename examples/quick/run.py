from __future__ import annotations

import argparse
import sys
from pathlib import Path

from PySide6.QtCore import QByteArray, QIODevice, QObject, QSaveFile, Qt, QUrl, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtQml import QQmlApplicationEngine

EXAMPLES = {
    "browser": "Browser.qml",
    "projections": "Projections.qml",
    "shell": "Shell.qml",
}


class CaptureWriter(QObject):
    @Slot(QUrl, QByteArray, result=str)
    def save(self, destination: QUrl, encoded_frame: QByteArray) -> str:
        if not destination.isLocalFile():
            return "Choose a local file."
        output = QSaveFile(destination.toLocalFile())
        if not output.open(QIODevice.OpenModeFlag.WriteOnly):
            return output.errorString()
        if output.write(encoded_frame) != encoded_frame.size():
            output.cancelWriting()
            return "Could not write the PNG image."
        if not output.commit():
            return output.errorString()
        return ""


def main() -> int:
    parser = argparse.ArgumentParser(description="Run a SideView Qt Quick example.")
    parser.add_argument("example", choices=EXAMPLES)
    app = QGuiApplication(sys.argv)
    args = parser.parse_args(app.arguments()[1:])

    from sideview.quick import register_types

    app.setApplicationName("SideView Examples")
    register_types()

    engine = QQmlApplicationEngine()
    engine.objectCreationFailed.connect(
        lambda _url: app.exit(1), Qt.ConnectionType.QueuedConnection
    )
    if args.example == "browser":
        writer = CaptureWriter(engine)
        engine.setInitialProperties({"captureWriter": writer})

    engine.load(QUrl.fromLocalFile(str(Path(__file__).resolve().with_name(EXAMPLES[args.example]))))
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
