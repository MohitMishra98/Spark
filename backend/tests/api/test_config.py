"""Tests for Settings provider API key loading and os.environ export."""

import os

from app.config import Settings


def test_settings_exports_provider_keys_without_overwriting(monkeypatch) -> None:
    """Non-empty keys from Settings populate os.environ via setdefault without clobbering."""
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "existing-shell-openai-key")

    try:
        cfg = Settings(
            _env_file=None,
            GOOGLE_API_KEY="test-google-key",
            GROQ_API_KEY="test-groq-key",
            OPENAI_API_KEY="dotenv-openai-key",
            ANTHROPIC_API_KEY="   ",
        )
        cfg.export_runtime_env()

        assert os.environ["GOOGLE_API_KEY"] == "test-google-key"
        assert os.environ["GROQ_API_KEY"] == "test-groq-key"
        assert os.environ["OPENAI_API_KEY"] == "existing-shell-openai-key"
        assert "ANTHROPIC_API_KEY" not in os.environ or os.environ["ANTHROPIC_API_KEY"] != "   "
    finally:
        os.environ.pop("GOOGLE_API_KEY", None)
        os.environ.pop("GROQ_API_KEY", None)
