from unittest.mock import AsyncMock

import pytest

from app import failure_alert


@pytest.mark.asyncio
async def test_bot_final_failure(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "10,20,10")
    monkeypatch.setenv("BOT_TOKEN", "123:synthetic_example")
    session = AsyncMock()
    session.__aenter__.return_value = session
    monkeypatch.setattr(failure_alert, "Bot", lambda token: session)
    assert await failure_alert.run() == 0
    recipients = [call.args[0] for call in session.send_message.await_args_list]
    assert recipients == [10, 20]


@pytest.mark.asyncio
async def test_alert_failure_keeps_other_recipients_and_hides_secrets(caplog):
    bot = AsyncMock()
    bot.send_message.side_effect = [TimeoutError("synthetic-secret"), True]
    assert await failure_alert.notify(bot, {10, 20}) == 1
    assert bot.send_message.await_count == 2
    assert "synthetic-secret" not in caplog.text
    assert "TimeoutError" in caplog.text


@pytest.mark.asyncio
async def test_backup_failure_independent_of_bot_status(monkeypatch):
    monkeypatch.setenv("ADMIN_IDS", "10,20,10")
    monkeypatch.setenv("BOT_TOKEN", "123:synthetic_example")
    session = AsyncMock()
    session.__aenter__.return_value = session
    monkeypatch.setattr(failure_alert, "Bot", lambda token: session)
    assert await failure_alert.run(backup=True) == 0
    assert [call.args for call in session.send_message.await_args_list] == [
        (10, failure_alert.BACKUP_NOTICE), (20, failure_alert.BACKUP_NOTICE)]


def test_failure_routes_and_restart_policy():
    from configparser import ConfigParser
    from pathlib import Path

    for kind in ("bot", "backup"):
        unit = ConfigParser(interpolation=None)
        alert = ConfigParser(interpolation=None)
        directory = Path(__file__).resolve().parents[2] / "deploy"
        unit.read(directory / f"krb-{kind}.service")
        assert unit["Unit"]["OnFailure"] == f"krb-{kind}-alert.service"
        alert.read(directory / unit["Unit"]["OnFailure"])
        assert "OnFailure" not in alert["Unit"]
        assert alert["Service"]["Restart"] == "no"
        assert alert["Service"]["ExecStart"].endswith("-m app.failure_alert")
        if kind == "bot":
            assert unit["Service"]["RestartMode"] == "direct"
            assert unit["Service"]["Restart"] == "on-failure"
        else:
            assert alert["Service"]["Environment"] == "KRB_ALERT_SOURCE=backup"


def test_invalid_recipient_does_not_send_or_leak_config(monkeypatch, caplog):
    monkeypatch.setenv("KRB_ALERT_SOURCE", "backup")
    monkeypatch.setenv("ADMIN_IDS", "10,synthetic-invalid")
    monkeypatch.setenv("BOT_TOKEN", "123:synthetic_example")
    monkeypatch.setattr(failure_alert, "Bot", lambda token: pytest.fail("unexpected request"))
    assert failure_alert.main() == 1
    assert "synthetic-invalid" not in caplog.text
    assert "synthetic_example" not in caplog.text
