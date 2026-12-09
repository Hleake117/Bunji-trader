"""The Bunji app window (a native macOS window around the local app)."""
import sys
import webbrowser

URL = "http://127.0.0.1:8765"
try:
    import webview
except Exception:
    webbrowser.open(URL)
    sys.exit(0)

try:  # show "Bunji" and its icon in the Dock instead of "Python"
    from pathlib import Path
    from Foundation import NSBundle
    from AppKit import NSApplication, NSImage
    info = NSBundle.mainBundle().infoDictionary()
    info["CFBundleName"] = "Bunji"
    icon = Path(__file__).resolve().parents[2] / "Bunji.app" / "Contents" / "Resources" / "Bunji.icns"
    NSApplication.sharedApplication().setApplicationIconImage_(NSImage.alloc().initWithContentsOfFile_(str(icon)))
except Exception:
    pass

webview.create_window("Bunji", URL, width=1460, height=930, min_size=(1024, 700), background_color="#141e2d")
webview.start()
