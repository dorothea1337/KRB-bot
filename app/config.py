"""Typed settings loaded from the process environment."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class ConfigError(ValueError):
    """An invalid setting. Messages contain setting names and expected formats."""


@dataclass(frozen=True)
class Settings:
    bot_token: str = field(repr=False)
    admin_ids: frozenset[int]
    contact_admin_ids: frozenset[int]
    storage_chat_id: int
    bank_materials_url: str | None
    news_topic_id: int
    info_topic_id: int
    system_topic_id: int
    access_mode: Literal["open", "members"]
    membership_chat_id: int | None
    database_path: Path
    backup_dir: Path
    timezone: ZoneInfo
    log_level: str
    contacts_enabled: bool
    privacy_policy_url: str | None
    contact_consent_version: str | None
    ad_consent_version: str | None
    contact_consent_text_path: Path | None
    ad_consent_text_path: Path | None
    draft_ttl_days: int
    max_items_per_submission: int
    max_submissions_per_10_min: int
    max_submissions_per_day: int


def _integer(name: str, value: str, minimum: int, maximum: int = 2**63 - 1) -> int:
    if re.fullmatch(r"-?[0-9]{1,19}", value):
        number = int(value)
        if minimum <= number <= maximum:
            return number
    raise ConfigError(f"{name}: ожидается целое число от {minimum} до {maximum}")


def load_settings(
    environ: Mapping[str, str] | None = None, *, production: bool = False
) -> Settings:
    env = os.environ if environ is None else environ

    def get(name: str, default: str = "") -> str:
        return env.get(name, default).strip()

    def require(name: str) -> str:
        value = get(name)
        if not value:
            raise ConfigError(f"{name}: обязательное поле")
        return value

    def ids(name: str, value: str) -> frozenset[int]:
        return frozenset(_integer(name, item.strip(), 1) for item in value.split(","))

    token = require("BOT_TOKEN")
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise ConfigError("BOT_TOKEN: ожидается токен Telegram-бота")

    admin_ids = ids("ADMIN_IDS", require("ADMIN_IDS"))
    contact_admin_value = get("CONTACT_ADMIN_IDS")
    contact_admin_ids = (
        ids("CONTACT_ADMIN_IDS", contact_admin_value) if contact_admin_value else frozenset()
    )
    if not contact_admin_ids <= admin_ids:
        raise ConfigError("CONTACT_ADMIN_IDS: все ID должны входить в ADMIN_IDS")

    storage_chat_id = _integer("STORAGE_CHAT_ID", require("STORAGE_CHAT_ID"), -(2**63), -1)
    bank_materials_url = get("BANK_MATERIALS_URL")
    storage_id_text = str(storage_chat_id)
    if bank_materials_url and (
        not storage_id_text.startswith("-100")
        or not re.fullmatch(
            rf"https://t\.me/c/{storage_id_text[4:]}/[1-9][0-9]*(?:/[1-9][0-9]*)?",
            bank_materials_url,
        )
    ):
        raise ConfigError("BANK_MATERIALS_URL: ожидается ссылка на сообщение в STORAGE_CHAT_ID")

    news_topic_id = _integer("NEWS_TOPIC_ID", require("NEWS_TOPIC_ID"), 1)
    info_topic_id = _integer("INFO_TOPIC_ID", require("INFO_TOPIC_ID"), 1)
    system_topic_id = _integer("SYSTEM_TOPIC_ID", require("SYSTEM_TOPIC_ID"), 1)
    if len({news_topic_id, info_topic_id, system_topic_id}) != 3:
        raise ConfigError("NEWS_TOPIC_ID, INFO_TOPIC_ID, SYSTEM_TOPIC_ID: ID тем должны различаться")

    access_mode = require("ACCESS_MODE")
    if access_mode not in ("open", "members"):
        raise ConfigError("ACCESS_MODE: допустимые значения open и members")
    membership_setting = require if access_mode == "members" else get
    membership_value = membership_setting("MEMBERSHIP_CHAT_ID")
    membership_chat_id = (
        _integer("MEMBERSHIP_CHAT_ID", membership_value, -(2**63), -1)
        if membership_value
        else None
    )

    contacts_value = get("CONTACTS_ENABLED", "false").lower()
    if contacts_value not in ("true", "false"):
        raise ConfigError("CONTACTS_ENABLED: допустимые значения true и false")
    contacts_enabled = contacts_value == "true"

    policy_setting = require if production or contacts_enabled else get
    policy_url = policy_setting("PRIVACY_POLICY_URL")
    if policy_url:
        try:
            url = urlsplit(policy_url)
            valid_url = url.scheme == "https" and url.hostname and url.username is None
            if any(character.isspace() for character in policy_url) or not valid_url:
                raise ValueError
        except ValueError:
            raise ConfigError("PRIVACY_POLICY_URL: ожидается HTTPS-ссылка") from None

    consent_setting = require if contacts_enabled else get
    contact_version = consent_setting("CONTACT_CONSENT_VERSION")
    ad_version = consent_setting("AD_CONSENT_VERSION")
    contact_text = consent_setting("CONTACT_CONSENT_TEXT_PATH")
    ad_text = consent_setting("AD_CONSENT_TEXT_PATH")
    if contacts_enabled and not contact_admin_ids:
        raise ConfigError("CONTACT_ADMIN_IDS: обязательное поле при включённом сборе контактов")

    try:
        timezone = ZoneInfo(get("TIMEZONE", "Europe/Moscow"))
    except (ZoneInfoNotFoundError, ValueError):
        raise ConfigError("TIMEZONE: ожидается часовой пояс IANA") from None
    log_level = get("LOG_LEVEL", "INFO").upper()
    if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise ConfigError("LOG_LEVEL: допустимые значения DEBUG, INFO, WARNING, ERROR и CRITICAL")

    database_path = get("DATABASE_PATH", "/opt/krb-bot/data/krb.sqlite3")
    backup_dir = get("BACKUP_DIR", "/opt/krb-bot/data/backups")
    if not database_path:
        raise ConfigError("DATABASE_PATH: ожидается путь к файлу SQLite")
    if not backup_dir:
        raise ConfigError("BACKUP_DIR: ожидается путь к каталогу резервных копий")

    return Settings(
        bot_token=token,
        admin_ids=admin_ids,
        contact_admin_ids=contact_admin_ids,
        storage_chat_id=storage_chat_id,
        bank_materials_url=bank_materials_url or None,
        news_topic_id=news_topic_id,
        info_topic_id=info_topic_id,
        system_topic_id=system_topic_id,
        access_mode=access_mode,
        membership_chat_id=membership_chat_id,
        database_path=Path(database_path),
        backup_dir=Path(backup_dir),
        timezone=timezone,
        log_level=log_level,
        contacts_enabled=contacts_enabled,
        privacy_policy_url=policy_url or None,
        contact_consent_version=contact_version or None,
        ad_consent_version=ad_version or None,
        contact_consent_text_path=Path(contact_text) if contact_text else None,
        ad_consent_text_path=Path(ad_text) if ad_text else None,
        draft_ttl_days=_integer("DRAFT_TTL_DAYS", get("DRAFT_TTL_DAYS", "7"), 1),
        max_items_per_submission=_integer(
            "MAX_ITEMS_PER_SUBMISSION", get("MAX_ITEMS_PER_SUBMISSION", "30"), 1
        ),
        max_submissions_per_10_min=_integer(
            "MAX_SUBMISSIONS_PER_10_MIN", get("MAX_SUBMISSIONS_PER_10_MIN", "5"), 1
        ),
        max_submissions_per_day=_integer("MAX_SUBMISSIONS_PER_DAY", get("MAX_SUBMISSIONS_PER_DAY", "30"), 1),
    )
