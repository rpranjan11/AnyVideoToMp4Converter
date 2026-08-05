"""App entry point: window, event wiring, DMG install helper."""
from __future__ import annotations

import os
import subprocess
import sys

from . import APP_NAME, __version__
from .api import Api
from .destinations import TempRegistry
from .ffmpeg_locator import detect_caps, locate
from .logging_setup import init_logging
from .queue_manager import QueueManager
from .settings import Settings

log = None  # set in main()


def resource_base() -> str:
    if hasattr(sys, "_MEIPASS"):
        return sys._MEIPASS
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def check_and_move_to_applications():
    """Detect if running from a mounted DMG and offer to move to /Applications."""
    if not getattr(sys, "frozen", False) or sys.platform != "darwin":
        return
    current_exec = sys.executable
    if "/Volumes/" not in current_exec:
        return

    msg = (
        f"Would you like to move {APP_NAME} to your Applications folder "
        "for faster access and to eject the installer disk?"
    )
    script = f'''
    set theQuestion to display dialog "{msg}" buttons {{"Later", "Move to Applications"}} default button 2 with icon note
    if button returned of theQuestion is "Move to Applications" then
        return "move"
    else
        return "later"
    end if
    '''
    try:
        result = subprocess.check_output(["osascript", "-e", script], timeout=30).decode().strip()
        if "move" not in result:
            return
        dest_app = os.path.join("/Applications", f"{APP_NAME}.app")
        app_bundle_path = current_exec
        while app_bundle_path != "/" and not app_bundle_path.endswith(".app"):
            app_bundle_path = os.path.dirname(app_bundle_path)
        if not app_bundle_path.endswith(".app"):
            return
        if os.path.exists(dest_app):
            subprocess.run(["rm", "-rf", dest_app])
        subprocess.run(["cp", "-R", app_bundle_path, "/Applications"])
        subprocess.run(["open", dest_app])
        volume_path = "/".join(app_bundle_path.split("/")[:3])
        if volume_path.startswith("/Volumes/"):
            subprocess.run(["hdiutil", "detach", volume_path], stderr=subprocess.DEVNULL)
        sys.exit(0)
    except SystemExit:
        raise
    except Exception as e:
        print(f"Installation helper info: {e}")


def _as_string(text: str) -> str:
    """Quote a value for embedding in an AppleScript string literal.

    Callers only pass constants today, but a stray quote or backslash in a future
    message would otherwise produce a broken — or injected — script.
    """
    return text.replace("\\", "\\\\").replace('"', '\\"')


def _fatal_dialog(message: str):
    try:
        subprocess.run([
            "osascript", "-e",
            f'display alert "{_as_string(APP_NAME)}" '
            f'message "{_as_string(message)}" as critical',
        ], timeout=30)
    except Exception:
        pass


def main():
    global log
    log = init_logging()
    log.info("=== %s v%s starting (python %s) ===", APP_NAME, __version__,
             sys.version.split()[0])

    try:
        check_and_move_to_applications()
    except SystemExit:
        raise
    except Exception as e:
        log.warning("install helper failed: %s", e)

    import webview  # deferred: not needed for the helper path above

    registry = TempRegistry()
    registry.sweep_orphans()

    try:
        binaries = locate()
    except FileNotFoundError as e:
        log.error("%s", e)
        _fatal_dialog("The bundled ffmpeg binary is missing. Please re-install the app.")
        sys.exit(1)
    caps = detect_caps(binaries)
    settings = Settings()

    # push_fn closes over a mutable cell: the window doesn't exist yet
    win_cell = {"w": None}

    def push(js: str):
        w = win_cell["w"]
        if w is not None:
            w.evaluate_js(js)

    manager = QueueManager(
        binaries=binaries, caps=caps, settings=settings,
        push_fn=push, temp_registry=registry,
    )
    api = Api(manager)

    html_path = os.path.join(resource_base(), "ui", "index.html")
    window = webview.create_window(
        APP_NAME,
        html_path,
        js_api=api,
        width=900,
        height=660,
        min_size=(680, 480),
    )
    win_cell["w"] = window
    api.set_window(window)

    def on_drop(e):
        try:
            files = (e.get("dataTransfer") or {}).get("files") or []
            paths = []
            for f in files:
                p = f.get("pywebviewFullPath")
                if p and os.path.exists(p):
                    paths.append(p)
            if paths:
                manager.add_paths(paths)
        except Exception:
            log.exception("drop handler failed")

    def on_loaded():
        try:
            # Registering from Python is what makes pywebview capture real file
            # paths from the native pasteboard (pywebviewFullPath).
            window.dom.document.events.drop += on_drop
        except Exception:
            log.exception("drop registration failed")

    def on_closing():
        active = manager.active_count()
        if active:
            ok = window.create_confirmation_dialog(
                "Quit?",
                f"{active} conversion(s) in progress will be canceled. Quit anyway?",
            )
            if not ok:
                return False
        manager.shutdown()
        return True

    window.events.loaded += on_loaded
    window.events.closing += on_closing

    webview.start(debug=bool(os.environ.get("AVC_DEBUG")))
    manager.shutdown()  # idempotent; covers exits that skip the closing event
    log.info("=== exited cleanly ===")


if __name__ == "__main__":
    main()
