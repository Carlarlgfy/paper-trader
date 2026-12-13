#!/usr/bin/env python3
"""Desktop app window for the paper-trader dashboard.

Uses the system GTK + WebKit (no browser, no snap), so it launches reliably from the
Brain's remote-desktop session. The trader itself always runs as a background service;
this window only shows it. Closing the window does not stop the bot. Launching again
while a window is open brings that window to the front and reloads it, so it always shows the latest version
(the page also reloads itself after an update).
"""
import os
import subprocess
import time
import urllib.request
from pathlib import Path

os.environ.setdefault("WEBKIT_DISABLE_COMPOSITING_MODE", "1")  # the VNC display has no GPU acceleration
os.environ.setdefault("WEBKIT_DISABLE_DMABUF_RENDERER", "1")

import gi  # noqa: E402

gi.require_version("Gtk", "3.0")
gi.require_version("WebKit2", "4.1")
from gi.repository import GLib, Gtk, WebKit2  # noqa: E402

URL = "http://127.0.0.1:8765"
ICON = Path(__file__).resolve().parent.parent / "assets" / "icon.png"
APP_ID = "com.thebrain.PaperTrader"

WAITING_PAGE = """<html><body style="background:#0a1219;color:#e8f0f5;font:16px system-ui;padding:40px">
<h2>Starting TheBrain Paper Trader…</h2><p>The background service is starting. This page retries automatically.</p>
<script>setTimeout(()=>location.href='%s',3000)</script></body></html>""" % URL


def service_up() -> bool:
    try:
        urllib.request.urlopen(URL + "/api/state", timeout=2).read()
        return True
    except Exception:
        return False


def ensure_service() -> None:
    if service_up():
        return
    subprocess.run(["systemctl", "--user", "start", "thebrain-paper-trader.service"], check=False)
    for _ in range(20):
        if service_up():
            return
        time.sleep(0.5)


class App(Gtk.Application):
    def __init__(self):
        super().__init__(application_id=APP_ID)
        self.window = None

    def do_activate(self):
        if self.window:
            self.view.load_uri(URL)  # re-clicking the icon always shows the current version
            self.window.present()
            return
        ensure_service()
        win = Gtk.ApplicationWindow(application=self, title="TheBrain Paper Trader")
        win.set_default_size(1400, 950)
        if ICON.exists():
            win.set_icon_from_file(str(ICON))
        view = WebKit2.WebView()
        view.get_settings().set_enable_developer_extras(False)
        view.connect("load-failed", self.on_load_failed)
        view.load_uri(URL)
        win.add(view)
        win.show_all()
        self.window, self.view = win, view

    def on_load_failed(self, view, event, uri, error):
        ensure_service()
        view.load_html(WAITING_PAGE, URL)
        return True


if __name__ == "__main__":
    GLib.set_prgname("thebrain-paper-trader")
    GLib.set_application_name("TheBrain Paper Trader")
    App().run(None)
