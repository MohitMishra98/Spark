"""API router registration."""

from app.api.routes import auth, chats, runs, workspaces

__all__ = ["auth", "chats", "runs", "workspaces"]
