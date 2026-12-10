"""Render SDX Control Centre pages offscreen and save PNG previews.

Usage: QT_QPA_PLATFORM=offscreen python3 docs/render_preview.py [outdir]
Runs the real UI without a daemon (backend falls back to local read-only mode),
so pages render with whatever sysfs data the host has.
"""
import os
import sys

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ["SDX_SKIP_WELCOME"] = "1"
os.environ.setdefault("SC_THEME", "dark")  # match the app's real dark theme
os.environ.setdefault("QT_QPA_FONTDIR", "/usr/share/fonts")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from PyQt6.QtCore import QTimer, Qt  # noqa: E402
from PyQt6.QtWidgets import QApplication  # noqa: E402

from surface_companion.ui import theme  # noqa: E402
from surface_companion.ui.backend import Backend  # noqa: E402
from surface_companion.ui.main import MainWindow  # noqa: E402

OUT = sys.argv[1] if len(sys.argv) > 1 else "docs/preview"
PAGES = ["overview", "display", "performance", "sleep", "test"]


def main():
    app = QApplication([sys.argv[0]])
    app.setApplicationName("SDX Control Centre")
    theme.apply(app)
    win = MainWindow(Backend(session_bus=False))
    win.resize(1000, 760)
    win.show()

    state = {"grabbed": 0}

    def finish():
        os.makedirs(OUT, exist_ok=True)
        for key in PAGES:
            try:
                win.goto(key)
                app.processEvents()
                app.processEvents()
                pm = win.grab()
                pm.save(os.path.join(OUT, f"{key}.png"))
                print(f"saved {key}.png  ({pm.width()}x{pm.height()})")
            except Exception as e:  # noqa: BLE001
                print(f"FAILED {key}: {e}")
        app.quit()

    # let the first get_state round-trip (and fail over to local) settle
    QTimer.singleShot(1500, finish)
    app.exec()


if __name__ == "__main__":
    main()
