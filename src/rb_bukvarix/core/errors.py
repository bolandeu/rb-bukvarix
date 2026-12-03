"""Every error a command raises, with its exit code and error code, and the table of exit codes the Standard defines."""

from __future__ import annotations

from .._distribution import DIST_NAME
from .version import cli_name

# The real command (may differ from the package name) for `action` hints;
# `uv tool upgrade` takes the distribution name, which is the package's.
_CLI = cli_name()
_DIST = DIST_NAME

# Every exit code a generated CLI uses and what it means — the same table as in
# the Standard, Errors, and `describe --json`'s `exitCodes`. tests/test_describe.py
# fails when a CliError below uses a code that isn't listed here.
EXIT_CODES: dict[int, str] = {
    0: "Success",
    1: "General error (incl. UNEXPECTED and ABORTED)",
    2: "Invalid arguments",
    3: "Authentication error",
    4: "Project not initialized",
    5: "Provider error (external service: network, timeout, 5xx, 429, bad body)",
    6: "CLI too old for this project or database",
}


class CliError(Exception):
    """Base error for all expected, user-facing CLI failures.

    Every raise carries a stable `code`, a human `message`, an optional
    `action` telling the caller (human or agent) how to recover, and the
    process exit code to use. Only named, expected failure modes get a
    subclass here; anything else that escapes a command is turned into an
    `UNEXPECTED` envelope by `output.guard`, so `--json` callers always get
    JSON back.
    """

    def __init__(self, code: str, message: str, *, action: str | None = None, exit_code: int = 1) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.action = action
        self.exit_code = exit_code

    def to_dict(self) -> dict:
        payload: dict = {"code": self.code, "message": self.message}
        if self.action:
            payload["action"] = self.action
        return payload


class ProjectNotInitialized(CliError):
    def __init__(self, path: str) -> None:
        super().__init__(
            "PROJECT_NOT_INITIALIZED",
            f"No project found at or above '{path}'.",
            action=f"Run '{_CLI} init' in the project directory.",
            exit_code=4,
        )


class AuthRequired(CliError):
    def __init__(self, provider: str) -> None:
        super().__init__(
            "AUTH_REQUIRED",
            f"Authentication is required for provider '{provider}'.",
            action=f"Run '{_CLI} auth login --provider {provider}'.",
            exit_code=3,
        )


class CredentialsUnhealthy(CliError):
    def __init__(self, problems: dict[str, str]) -> None:
        listed = ", ".join(f"{provider} ({status})" for provider, status in problems.items())
        super().__init__(
            "CREDENTIALS_UNHEALTHY",
            f"{len(problems)} credential(s) need attention: {listed}.",
            action=f"See each entry's `message`; store a credential with '{_CLI} auth login --provider <name>'.",
            exit_code=3,
        )


class DependencyTooOld(CliError):
    """Another CLI this one calls is missing or older than required (core/deps.py).

    `dist` is its distribution name — what `uv tool` knows it by (`rb-serp`
    for the `serp` command). With `install_url` the action is a
    pinned, runnable install; without it, what to install and no fake URL.
    """

    def __init__(
        self,
        name: str,
        installed: str | None,
        required: str | None,
        *,
        install_url: str | None = None,
        dist: str | None = None,
    ) -> None:
        dist = dist or name
        found = "is not installed" if installed is None else f"is {installed}"
        need = f"{name} >= {required}" if required else name
        if install_url:
            repo = install_url.removesuffix(".git")
            tag = f"v{required}" if required else "<latest release tag>"
            action = f"Run 'uv tool install \"{dist} @ git+{repo}.git@{tag}\" --force', then retry."
        elif installed is not None:
            action = f"Run 'uv tool upgrade {dist}', then retry."
        else:
            action = f"Install {need} (distribution {dist}; see its README for the install command), then retry."
        super().__init__(
            "DEPENDENCY_TOO_OLD",
            f"'{name}' {found}; {_CLI} needs {need}.",
            action=action,
            exit_code=1,
        )


class InvalidArguments(CliError):
    def __init__(self, message: str) -> None:
        super().__init__("INVALID_ARGUMENTS", message, exit_code=2)


class CredentialStoreUnavailable(CliError):
    def __init__(self, provider: str, reason: str) -> None:
        super().__init__(
            "CREDENTIAL_STORE_UNAVAILABLE",
            f"Could not access the OS credential store for provider '{provider}': {reason}",
            action="Set the credential via an environment variable instead of 'auth login' (see 'auth login --help').",
            exit_code=1,
        )


class ProviderError(CliError):
    """An external service failed: network, timeout, HTTP 5xx/429, malformed response.

    `status` is the HTTP status when there was one. Raised by
    `providers.HttpProvider` after its retries are exhausted — commands and
    services normally don't construct this themselves.
    """

    def __init__(self, provider: str, message: str, *, status: int | None = None, action: str | None = None) -> None:
        super().__init__(
            "PROVIDER_ERROR",
            f"Provider '{provider}': {message}",
            action=action or "Retry later; if it keeps failing, check the provider's status page.",
            exit_code=5,
        )
        self.provider = provider
        self.status = status

    def to_dict(self) -> dict:
        payload = super().to_dict()
        payload["provider"] = self.provider
        if self.status is not None:
            payload["status"] = self.status
        return payload


class CliTooOld(CliError):
    def __init__(self, installed: str, required: str) -> None:
        super().__init__(
            "CLI_TOO_OLD",
            f"This project requires {_CLI} >= {required}, but {installed} is installed.",
            action=f"Run 'uv tool upgrade {_DIST}' (or lower cli.min_version in the project's config.toml).",
            exit_code=6,
        )


class Aborted(CliError):
    def __init__(self, description: str) -> None:
        super().__init__("ABORTED", f"{description}: aborted by user.", exit_code=1)


class DatabaseNotReady(CliError):
    """Raised by a query command (search/freq/stats) when no keywords.duckdb
    exists yet at the resolved db path — e.g. a fresh machine before
    `db import-keywords` has ever run.
    """

    def __init__(self, path: str) -> None:
        super().__init__(
            "DATABASE_NOT_READY",
            f"No bukvarix database found at '{path}'.",
            action=(
                f"Run '{_CLI} db import-keywords <path.tsv>' to build one, "
                f"or '{_CLI} db set-path <path>' to point at an existing .duckdb file."
            ),
            exit_code=1,
        )


class ApiError(CliError):
    """The Bukvarix web API (core/api.py) answered with an error status not mapped below (400, 500, ...)."""

    def __init__(self, status: int) -> None:
        super().__init__(
            "API_ERROR",
            f"Bukvarix API answered HTTP {status}.",
            action="Check the query/domain; on 500 retry later or use the local database (--source local).",
            exit_code=1,
        )


class ApiCredentialsInvalid(CliError):
    def __init__(self) -> None:
        super().__init__(
            "CREDENTIALS_INVALID",
            "Bukvarix API rejected the API key (HTTP 401).",
            action="Fix or unset BUKVARIX_API_KEY (without it the free key 'free' is used).",
            exit_code=3,
        )


class ApiQuotaExceeded(CliError):
    def __init__(self) -> None:
        super().__init__(
            "QUOTA_EXCEEDED",
            "Bukvarix API limit exceeded (HTTP 402): too many requests or rows, or a paid-only parameter.",
            action="Lower --limit, wait before retrying, or set a paid key in BUKVARIX_API_KEY.",
            exit_code=1,
        )


class ApiRateLimited(CliError):
    def __init__(self, status: int) -> None:
        super().__init__(
            "RATE_LIMITED",
            f"Bukvarix API still answers HTTP {status} after 3 retries (rate limit or maintenance).",
            action="Wait a few minutes and retry.",
            exit_code=1,
        )


class ApiNetworkError(CliError):
    def __init__(self, reason: str) -> None:
        super().__init__(
            "NETWORK_ERROR",
            f"Cannot reach the Bukvarix API: {reason}.",
            action="Check the network connection, or use the local database (--source local).",
            exit_code=1,
        )


class DatabaseUnavailable(CliError):
    """`<TOOL>_DATABASE_URL` is set but unusable: unreachable, wrong credentials, not PostgreSQL (core/db.py).

    Exit 5 like any external service. Never answered by falling back to the
    local SQLite file — data written there would silently miss the shared base.
    """

    def __init__(self, message: str, *, action: str | None = None) -> None:
        super().__init__(
            "DATABASE_UNAVAILABLE",
            message,
            action=action or "Check the database URL and that the server is reachable; then retry.",
            exit_code=5,
        )


class DatabaseNotMigrated(CliError):
    """The shared database's schema is behind this CLI's migrations (core/db.py)."""

    def __init__(self, current: str | None, head: str) -> None:
        super().__init__(
            "DATABASE_NOT_MIGRATED",
            f"The database schema is at revision {current or 'none'}, this {_CLI} needs {head}.",
            action=f"Run '{_CLI} db upgrade' (it changes the shared database — run the released version).",
            exit_code=1,
        )


class DatabaseTooNew(CliError):
    """The database was migrated by a newer release than this one: the CLI is the one to update.

    The same `CLI_TOO_OLD` code and exit 6 as `CliTooOld` — the cure is the same.
    """

    def __init__(self, current: str) -> None:
        super().__init__(
            "CLI_TOO_OLD",
            f"The database schema is at revision {current}, which this {_CLI} doesn't know: a newer release migrated it.",
            action=f"Run 'uv tool upgrade {_DIST}', then retry.",
            exit_code=6,
        )


class ClickHouseNotConfigured(CliError):
    """A ClickHouse-only command or `--source clickhouse` was requested without a configured ClickHouse URL."""

    def __init__(self, detail: str | None = None) -> None:
        msg = detail or "ClickHouse backend is not configured."
        super().__init__(
            "CLICKHOUSE_NOT_CONFIGURED",
            msg,
            action=f"Set BUKVARIX_CH_URL or run '{_CLI} db set-clickhouse <url>'.",
            exit_code=1,
        )


class ClickHouseUnreachable(CliError):
    """The configured ClickHouse server could not be reached or returned a server/query error."""

    def __init__(self, reason: str, *, status: int | None = None) -> None:
        msg = (
            f"ClickHouse error (HTTP {status}): {reason}"
            if status is not None
            else f"Cannot reach ClickHouse: {reason}"
        )
        super().__init__(
            "CLICKHOUSE_UNREACHABLE",
            msg,
            action="Check BUKVARIX_CH_URL and that the ClickHouse server is running and reachable.",
            exit_code=5,
        )
        self.status = status


class ClickHouseAuthError(CliError):
    """ClickHouse rejected the configured username or password (HTTP 401/403)."""

    def __init__(self) -> None:
        super().__init__(
            "CREDENTIALS_INVALID",
            "ClickHouse rejected the credentials (HTTP 401/403).",
            action="Check BUKVARIX_CH_USER and BUKVARIX_CH_PASSWORD (or keychain 'bukvarix:clickhouse').",
            exit_code=3,
        )
