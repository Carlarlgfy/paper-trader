"""Entry point kept for the systemd unit: uvicorn app:app."""
from trader.web import app  # noqa: F401
