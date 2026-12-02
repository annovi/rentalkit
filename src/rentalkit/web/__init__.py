"""Web interface: a thin FastAPI layer over the same services the CLI uses."""

from .app import WebState, create_app, serve
from .auth import set_password

__all__ = ["WebState", "create_app", "serve", "set_password"]
