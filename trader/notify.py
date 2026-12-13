"""Optional phone push notifications through ntfy (self-hosted or ntfy.sh). Off unless ntfy_url is set."""
from __future__ import annotations

import threading
import urllib.request

from . import config


def send(title: str, message: str, tags: str = "", priority: str = "default") -> None:
    url = (config.cfg().get("ntfy_url") or "").strip()
    if not url:
        return

    def _post() -> None:
        try:
            req = urllib.request.Request(url, data=message.encode("utf-8"), method="POST", headers={
                "Title": title.encode("ascii", "ignore").decode(), "Tags": tags, "Priority": priority})
            urllib.request.urlopen(req, timeout=10).read()
        except Exception:
            pass  # notifications must never break trading

    threading.Thread(target=_post, daemon=True).start()
