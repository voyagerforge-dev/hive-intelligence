"""Installation settings. No provider, database, or privileged group is implied."""

import re
from email.headerregistry import Address
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from cryptography.fernet import Fernet
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .cards import PROJECT_SLUG


def https_url(value: str) -> str:
    parsed = urlsplit(value)
    if (parsed.scheme != "https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.fragment or any(c.isspace() for c in value)):
        raise ValueError("expected an absolute HTTPS URL without credentials or a fragment")
    return value


def timezone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise ValueError("Enter an IANA time zone, for example Europe/London.") from exc


def mailbox(value: str) -> Address:
    try:
        address = Address(addr_spec=value)
    except (ValueError, IndexError) as exc:
        raise ValueError("Expected a single email address.") from exc
    if not address.username or not address.domain or not value.isprintable():
        raise ValueError("Expected a single email address.")
    return address


class DatabaseSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="HIVE_APP_", env_file=".env", extra="ignore",
                                     hide_input_in_errors=True)

    database_dsn: SecretStr = Field(min_length=1)


class BackupDestination(DatabaseSettings):
    backup_dir: Path | None = None

    @field_validator("backup_dir", mode="before")
    @classmethod
    def blank_backup_dir(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("backup_dir")
    @classmethod
    def absolute_backup_dir(cls, value: Path | None) -> Path | None:
        if value is not None and not value.is_absolute():
            raise ValueError("HIVE_APP_BACKUP_DIR must be an absolute path.")
        return value


class BackupSettings(BackupDestination):
    backup_key: SecretStr

    @field_validator("backup_key")
    @classmethod
    def valid_backup_key(cls, value: SecretStr) -> SecretStr:
        Fernet(value.get_secret_value())
        return value


class Settings(BackupDestination):
    public_origin: str
    # The corpus the app searches and shows. Empty CONCEPTS_DIR leaves search off.
    concepts_dir: str = ""
    clients_dir: str = ""
    records_dir: str = ""
    assets_dir: str = ""
    skills_dir: str = ""
    index_path: str = ""
    corpus_dir: str = ""
    max_cards: int = Field(default=8, ge=1)
    max_chars: int = Field(default=40_000, ge=1)
    oidc_issuer: str
    oidc_client_id: str = Field(min_length=1)
    oidc_client_secret: SecretStr = Field(min_length=1)
    oidc_group_claim: str = Field(default="groups", min_length=1)
    admin_group: str = Field(min_length=1, max_length=256)
    session_secret: SecretStr = Field(min_length=32)
    session_seconds: int = Field(default=3600, ge=300, le=86400)
    connector_proxy_secret: SecretStr | None = Field(default=None, min_length=32)
    connector_encryption_key: SecretStr | None = None
    connector_client_metadata_ids: set[str] = Field(default_factory=set)
    publication_outbox: Path | None = None
    publication_repository: str | None = None
    publication_token: SecretStr | None = Field(default=None, min_length=1)
    publication_export: Path | None = None
    legacy_project_slugs: set[str] = Field(default_factory=set)
    legacy_correction_projects: dict[str, str] = Field(default_factory=dict)
    smtp_host: str = ""
    smtp_port: int | None = Field(default=None, ge=1, le=65535)
    smtp_tls: Literal["starttls", "implicit"] = "starttls"
    smtp_username: str = ""
    smtp_password: SecretStr | None = None
    smtp_from: str = ""
    digest_timezone: str = ""

    @model_validator(mode="after")
    def digest_mail(self) -> "Settings":
        if not self.smtp_host.strip():
            self.smtp_host = ""
            return self
        if not all((self.smtp_port, self.smtp_username, self.smtp_password,
                    self.smtp_from, self.digest_timezone)):
            raise ValueError("Set HIVE_APP_SMTP_PORT, SMTP_USERNAME, SMTP_PASSWORD, SMTP_FROM "
                             "and DIGEST_TIMEZONE (all with the HIVE_APP_ prefix) to enable email.")
        if any(c.isspace() or not c.isprintable() for c in self.smtp_host):
            raise ValueError("HIVE_APP_SMTP_HOST must be a hostname without whitespace.")
        mailbox(self.smtp_from)
        timezone(self.digest_timezone)
        return self

    @model_validator(mode="after")
    def publication_destination(self) -> "Settings":
        if self.publication_repository is not None and not re.fullmatch(
                r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", self.publication_repository):
            raise ValueError("HIVE_APP_PUBLICATION_REPOSITORY must be a GitHub owner/repository.")
        if bool(self.publication_repository) != bool(self.publication_token):
            raise ValueError("Set HIVE_APP_PUBLICATION_REPOSITORY and HIVE_APP_PUBLICATION_TOKEN together.")
        if sum(bool(value) for value in (self.publication_outbox, self.publication_repository,
                                          self.publication_export)) > 1:
            raise ValueError("Choose one of a publication outbox, a hosted repository or an export folder.")
        return self

    @field_validator("publication_export", mode="before")
    @classmethod
    def blank_export(cls, value: object) -> object:
        # An empty path would read as the working directory.
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("concepts_dir", "clients_dir", "records_dir", "assets_dir", "skills_dir",
                     "index_path", "corpus_dir")
    @classmethod
    def trimmed_path(cls, value: str) -> str:
        return value.strip()

    @field_validator("connector_encryption_key")
    @classmethod
    def encryption_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None:
            Fernet(value.get_secret_value())
        return value

    @field_validator("connector_client_metadata_ids")
    @classmethod
    def metadata_ids(cls, value: set[str]) -> set[str]:
        for uri in value:
            https_url(uri)
            parsed = urlsplit(uri)
            if not parsed.path.strip('/') or '?' in uri or '#' in uri or '\\' in uri:
                raise ValueError("expected an exact HTTPS client metadata URL with a path")
        return value

    @field_validator("legacy_project_slugs", "legacy_correction_projects")
    @classmethod
    def legacy_slugs(cls, value: set[str] | dict[str, str]) -> set[str] | dict[str, str]:
        keys = set(value) | (set(value.values()) if isinstance(value, dict) else set())
        if any(len(slug) > 64 or not PROJECT_SLUG.fullmatch(slug) for slug in keys):
            raise ValueError("expected lowercase slugs for legacy projects and product routes")
        return value

    @field_validator("public_origin")
    @classmethod
    def origin_only(cls, value: str) -> str:
        https_url(value)
        if urlsplit(value).path not in ("", "/") or "?" in value or "#" in value:
            raise ValueError("expected an HTTPS origin, without a path or query")
        return value.rstrip("/")

    @field_validator("oidc_issuer")
    @classmethod
    def issuer_url(cls, value: str) -> str:
        https_url(value)
        if "?" in value or "#" in value:
            raise ValueError("expected an OIDC issuer URL without a query or fragment")
        return value
