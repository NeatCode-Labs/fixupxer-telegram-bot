"""BOT-03 startup, mode validation, webhook hardening, and main() lifecycle tests."""
import asyncio
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import fixupxer_bot as bot


def _base_webhook_env(**overrides):
    env = {
        "TELEGRAM_BOT_TOKEN": "123456:ABCdef_TokenValue",
        "FIXUPXER_MODE": "webhook",
        "FIXUPXER_WEBHOOK_URL": "https://bot.example.com/telegram",
        "FIXUPXER_WEBHOOK_SECRET": "valid_Secret-Token_123",
    }
    env.update(overrides)
    return env


def test_polling_mode_default_and_empty_ignore_webhook_vars():
    for mode_val in ("", "   ", "polling", "POLLING"):
        cfg = bot._resolve_runtime_config({
            "TELEGRAM_BOT_TOKEN": "123456:ABCdef",
            "FIXUPXER_MODE": mode_val,
        })
        assert cfg.mode == "polling"
        assert cfg.token == "123456:ABCdef"


def test_unknown_mode_fails_fast():
    with pytest.raises(SystemExit, match="Unsupported FIXUPXER_MODE"):
        bot._resolve_runtime_config({
            "TELEGRAM_BOT_TOKEN": "123456:ABCdef",
            "FIXUPXER_MODE": "webhok",
        })


def test_webhook_requires_secret_token_with_migration_guidance():
    env = _base_webhook_env()
    del env["FIXUPXER_WEBHOOK_SECRET"]
    with pytest.raises(SystemExit, match="FIXUPXER_WEBHOOK_SECRET"):
        bot._resolve_runtime_config(env)


@pytest.mark.parametrize("secret", [
    "",
    "bad secret with space",
    "bad$char",
    "valid_secret\n",
    "a" * 257,
])
def test_webhook_rejects_invalid_secret_token(secret):
    with pytest.raises(SystemExit):
        bot._resolve_runtime_config(_base_webhook_env(FIXUPXER_WEBHOOK_SECRET=secret))


def test_webhook_accepts_max_length_secret():
    secret = "A" * 256
    cfg = bot._resolve_runtime_config(_base_webhook_env(FIXUPXER_WEBHOOK_SECRET=secret))
    assert cfg.webhook_secret == secret


@pytest.mark.parametrize("url", [
    "",
    "http://bot.example.com/telegram",
    "https:///telegram",
    "https://user:pass@bot.example.com/telegram",
    "https://bot.example.com:8080/telegram",
    "https://bot.example.com:notaport/telegram",
    "https://bot.example.com/telegram?foo=1",
    "https://bot.example.com/telegram#frag",
    "https://bot.example.com/telegram\n",
    "https://bot.example.com\\telegram",
    "https://[bad",
    "https://bot.example.com/123456:ABCdef_TokenValue",
    "https://bot.example.com/123456%3AABCdef_TokenValue",
])
def test_webhook_rejects_invalid_public_urls(url):
    with pytest.raises(SystemExit):
        bot._resolve_runtime_config(_base_webhook_env(FIXUPXER_WEBHOOK_URL=url))


@pytest.mark.parametrize("url,expected_path", [
    ("https://bot.example.com/telegram", "telegram"),
    ("https://bot.example.com:443/hook/v1/", "hook/v1"),
    ("https://bot.example.com:8443/hook_1-2", "hook_1-2"),
    ("https://bot.example.com:80/", ""),
    ("https://bot.example.com:88", ""),
])
def test_webhook_accepts_supported_telegram_ports_and_derives_path(url, expected_path):
    cfg = bot._resolve_runtime_config(_base_webhook_env(FIXUPXER_WEBHOOK_URL=url))
    assert cfg.webhook_url == url
    assert cfg.webhook_path == expected_path
    assert cfg.webhook_listen == "127.0.0.1"
    assert cfg.webhook_port == 8443


@pytest.mark.parametrize("bad_path", [
    "//",
    "//hook//",
    "/hook//sub",
    ".",
    "..",
    "/a/../b",
    "/hook.*",
    "/hook(a)",
    "/hook+1",
    "/hook?x=1",
    "/hook\n",
    "   ",
    "123456:ABCdef_TokenValue",
])
def test_webhook_rejects_dangerous_explicit_paths(bad_path):
    with pytest.raises(SystemExit):
        bot._resolve_runtime_config(_base_webhook_env(FIXUPXER_WEBHOOK_PATH=bad_path))


@pytest.mark.parametrize("bad_url", [
    "https://bot.example.com//hook//",
    "https://bot.example.com/a/../b",
    "https://bot.example.com/hook.*",
    "https://bot.example.com/hook(a)",
])
def test_webhook_rejects_dangerous_derived_paths(bad_url):
    with pytest.raises(SystemExit):
        bot._resolve_runtime_config(_base_webhook_env(FIXUPXER_WEBHOOK_URL=bad_url))


def test_webhook_explicit_path_cannot_equal_plain_token():
    with pytest.raises(SystemExit, match="TELEGRAM_BOT_TOKEN"):
        bot._resolve_runtime_config(_base_webhook_env(
            TELEGRAM_BOT_TOKEN="plain-token-value",
            FIXUPXER_WEBHOOK_PATH="/plain-token-value/",
        ))


def test_webhook_explicit_path_allows_reverse_proxy_rewrite():
    cfg = bot._resolve_runtime_config(_base_webhook_env(
        FIXUPXER_WEBHOOK_URL="https://bot.example.com/public/hook",
        FIXUPXER_WEBHOOK_PATH="/internal/telegram-hook/",
        FIXUPXER_WEBHOOK_LISTEN="0.0.0.0",
        FIXUPXER_WEBHOOK_PORT="9000",
    ))
    assert cfg.webhook_path == "internal/telegram-hook"
    assert cfg.webhook_listen == "0.0.0.0"
    assert cfg.webhook_port == 9000


@pytest.mark.parametrize("port", ["0", "65536", "-1", "abc"])
def test_webhook_rejects_invalid_local_port(port):
    with pytest.raises(SystemExit):
        bot._resolve_runtime_config(_base_webhook_env(FIXUPXER_WEBHOOK_PORT=port))


@pytest.mark.parametrize("listen", [
    "127.0.0.1\n",
    "127.0.0.1:8443",
    "0.0.0.0:8443",
    "http://127.0.0.1",
    "[::1]",
    "bad host",
    "bad:host",
    "not_a_host",
])
def test_webhook_rejects_invalid_listen_address(listen):
    with pytest.raises(SystemExit):
        bot._resolve_runtime_config(_base_webhook_env(FIXUPXER_WEBHOOK_LISTEN=listen))


@pytest.mark.parametrize("listen", ["127.0.0.1", "0.0.0.0", "::1", "::", "localhost", "bot.internal"])
def test_webhook_accepts_valid_listen_addresses(listen):
    cfg = bot._resolve_runtime_config(_base_webhook_env(FIXUPXER_WEBHOOK_LISTEN=listen))
    assert cfg.webhook_listen == listen


@pytest.mark.parametrize("bad_public_url", [
    "https://bot.example.com//hook//",
    "https://bot.example.com/a/../b",
    "https://bot.example.com/hook.*",
    "https://bot.example.com/123456%3AABCdef_TokenValue",
])
def test_webhook_rejects_invalid_public_path_even_with_explicit_local_path(monkeypatch, bad_public_url):
    init_called = []
    monkeypatch.setattr(bot, "init_db", lambda: init_called.append(True))
    for k, v in _base_webhook_env(
        FIXUPXER_WEBHOOK_URL=bad_public_url,
        FIXUPXER_WEBHOOK_PATH="/internal/hook",
    ).items():
        monkeypatch.setenv(k, v)
    with pytest.raises(SystemExit):
        bot.main()
    assert init_called == []


def test_main_rejects_invalid_listen_address_before_init_db(monkeypatch):
    init_called = []
    monkeypatch.setattr(bot, "init_db", lambda: init_called.append(True))
    for k, v in _base_webhook_env(FIXUPXER_WEBHOOK_LISTEN="127.0.0.1:8443").items():
        monkeypatch.setenv(k, v)
    with pytest.raises(SystemExit):
        bot.main()
    assert init_called == []


def _install_fake_application(monkeypatch, *, with_job_queue: bool = True):
    fake_app = MagicMock()
    fake_app.job_queue = MagicMock() if with_job_queue else None

    class _FakeBuilder:
        def __init__(self):
            self.token_val = None
            self.shutdown_cb = None

        def token(self, value):
            self.token_val = value
            return self

        def post_shutdown(self, cb):
            self.shutdown_cb = cb
            return self

        def concurrent_updates(self, value):
            self.concurrent_val = value
            return self

        def connection_pool_size(self, value):
            return self

        def get_updates_connection_pool_size(self, value):
            return self

        def build(self):
            return fake_app

    builder = _FakeBuilder()
    fake_cls = types.SimpleNamespace(builder=lambda: builder)
    monkeypatch.setattr(bot, "Application", fake_cls)
    return fake_app, builder


def test_main_validates_before_init_db(monkeypatch):
    init_called = []
    monkeypatch.setattr(bot, "init_db", lambda: init_called.append(True))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABCdef")
    monkeypatch.setenv("FIXUPXER_MODE", "webhook")
    monkeypatch.delenv("FIXUPXER_WEBHOOK_SECRET", raising=False)
    monkeypatch.setenv("FIXUPXER_WEBHOOK_URL", "https://bot.example.com/telegram")

    with pytest.raises(SystemExit):
        bot.main()
    assert init_called == []


def test_main_polling_wires_handlers_and_runs_polling(monkeypatch):
    init_called = []
    monkeypatch.setattr(bot, "init_db", lambda: init_called.append(True))
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "IG_PROBE_INTERVAL_SECONDS", 120)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABCdef")
    monkeypatch.setenv("FIXUPXER_MODE", "polling")

    fake_app, builder = _install_fake_application(monkeypatch, with_job_queue=True)
    bot.main()

    assert init_called == [True]
    assert builder.token_val == "123456:ABCdef"
    assert builder.shutdown_cb is bot._post_shutdown
    fake_app.job_queue.run_repeating.assert_called_once()
    fake_app.run_polling.assert_called_once()
    fake_app.run_webhook.assert_not_called()


def test_main_webhook_valid_passes_hardened_arguments_and_handles_missing_job_queue(monkeypatch):
    monkeypatch.setattr(bot, "init_db", lambda: None)
    monkeypatch.setattr(bot, "IG_VERIFY_EMBED", True)
    monkeypatch.setattr(bot, "IG_PROBE_INTERVAL_SECONDS", 120)
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:ABCdef")
    monkeypatch.setenv("FIXUPXER_MODE", "webhook")
    monkeypatch.setenv("FIXUPXER_WEBHOOK_URL", "https://bot.example.com/telegram-hook")
    monkeypatch.setenv("FIXUPXER_WEBHOOK_SECRET", "top_secret-123")
    monkeypatch.delenv("FIXUPXER_WEBHOOK_PATH", raising=False)
    monkeypatch.delenv("FIXUPXER_WEBHOOK_LISTEN", raising=False)
    monkeypatch.delenv("FIXUPXER_WEBHOOK_PORT", raising=False)

    fake_app, _ = _install_fake_application(monkeypatch, with_job_queue=False)
    bot.main()

    fake_app.run_polling.assert_not_called()
    fake_app.run_webhook.assert_called_once_with(
        listen="127.0.0.1",
        port=8443,
        url_path="telegram-hook",
        webhook_url="https://bot.example.com/telegram-hook",
        secret_token="top_secret-123",
    )


def test_post_shutdown_closes_probe_client_atomically_and_checkpoints_db(monkeypatch):
    closed = []

    class _DummyClient:
        async def aclose(self):
            # Client global must already be cleared before aclose awaits.
            assert bot._probe_http_client is None
            closed.append(True)

    checkpointed = []
    monkeypatch.setattr(bot, "_probe_http_client", _DummyClient())
    monkeypatch.setattr(bot, "STATS_DISABLED", False)
    monkeypatch.setattr(bot, "_wal_checkpoint_sync", lambda: checkpointed.append(True))

    asyncio.run(bot._post_shutdown(None))
    assert closed == [True]
    assert checkpointed == [True]
    assert bot._probe_http_client is None


def test_docker_files_support_optional_webhook_build_and_loopback_publishing():
    root = Path(bot.__file__).resolve().parent
    dockerfile = (root / "Dockerfile").read_text(encoding="utf-8")
    compose = (root / "docker-compose.yml").read_text(encoding="utf-8")
    assert "ARG INSTALL_WEBHOOK=0" in dockerfile
    assert "requirements-webhook.txt" in dockerfile
    assert '127.0.0.1:8443:8443' in compose
    assert 'FIXUPXER_WEBHOOK_LISTEN: "0.0.0.0"' in compose
    assert '"8443:8443"' not in compose.replace('"127.0.0.1:8443:8443"', "")


def test_dockerignore_excludes_local_secrets_databases_and_venvs():
    root = Path(bot.__file__).resolve().parent
    entries = {
        line.strip()
        for line in (root / ".dockerignore").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }
    for required in (
        ".env",
        ".env.*",
        "OPERATIONS.md",
        "*.db",
        "*.db-wal",
        "*.db-shm",
        "*.db-journal",
        "*.sqlite",
        "*.sqlite-wal",
        "*.sqlite-shm",
        "*.sqlite-journal",
        "*.sqlite3",
        "*.sqlite3-wal",
        "*.sqlite3-shm",
        "*.sqlite3-journal",
        "*.bak*",
        "**/__pycache__",
        "**/*.pyc",
        "**/*.pyo",
        ".venv-*",
    ):
        assert required in entries
