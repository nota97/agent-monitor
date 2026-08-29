import subprocess

from providers import telegram_provider


PROXY_ENV = ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "no_proxy")


def test_system_proxy_is_loaded_for_launchd_environment(monkeypatch):
    for name in PROXY_ENV:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(telegram_provider.sys, "platform", "darwin")
    monkeypatch.setattr(
        telegram_provider.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args[0],
            0,
            "HTTPSEnable : 1\nHTTPSProxy : 127.0.0.1\nHTTPSPort : 7897\n",
            "",
        ),
    )

    telegram_provider._ensure_proxy_environment()

    assert telegram_provider.os.environ["http_proxy"] == "http://127.0.0.1:7897"
    assert telegram_provider.os.environ["https_proxy"] == "http://127.0.0.1:7897"
    assert telegram_provider.os.environ["no_proxy"] == "127.0.0.1,localhost"


def test_explicit_proxy_is_not_replaced(monkeypatch):
    monkeypatch.setenv("https_proxy", "http://configured.proxy:8080")
    monkeypatch.setattr(
        telegram_provider.subprocess,
        "run",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("不应读取系统代理")),
    )

    telegram_provider._ensure_proxy_environment()

    assert telegram_provider.os.environ["https_proxy"] == "http://configured.proxy:8080"
