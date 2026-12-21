"""EmailChannel — multi-transport email notifier (SMTP and ForwardEmail)."""

from __future__ import annotations

from email.message import EmailMessage
from email.utils import formataddr
from typing import Any, ClassVar, Protocol

import aiosmtplib
import httpx

from yas.alerts.channels.base import (
    NotifierCapability,
    NotifierMessage,
    SendResult,
)
from yas.config import Settings

_FORWARDEMAIL_API_URL = "https://api.forwardemail.net/v1/emails"

# Display name for the From header when the saved config sets none. Applied at
# send time rather than stored, so configs saved before `from_name` existed get
# it too, and mail clients show a sender name instead of the bare address.
DEFAULT_FROM_NAME = "Youth Activity Scheduler"

# httpx defaults to 5s across the board, which is too tight for a third-party
# mail API accepting a multipart digest body — a slowdown there burned all four
# delivery retries and dropped a daily digest. Connect stays comparatively
# short because a slow TCP handshake really is a dead endpoint; read/write get
# the headroom, since that is where the API actually spends its time.
_FORWARDEMAIL_TIMEOUT = httpx.Timeout(connect=10.0, read=30.0, write=30.0, pool=10.0)


# ---------------------------------------------------------------------------
# Shared builders
# ---------------------------------------------------------------------------


def _from_header(from_addr: str, from_name: str | None) -> str:
    """`Name <addr>` when a name is given, else the bare address.

    formataddr quotes names containing specials (a comma, a quote) and
    RFC 2047-encodes non-ASCII ones, so any free-text name stays a valid header.
    """
    return formataddr((from_name, from_addr)) if from_name else from_addr


def _build_email(
    subject: str,
    from_header: str,
    to_addrs: list[str],
    text: str,
    html: str | None,
) -> EmailMessage:
    """Build a multipart/alternative EmailMessage (or plain-text if no html)."""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = from_header
    msg["To"] = ", ".join(to_addrs)
    msg.set_content(text)
    if html is not None:
        msg.add_alternative(html, subtype="html")
    return msg


# ---------------------------------------------------------------------------
# Transport protocol
# ---------------------------------------------------------------------------


class _EmailTransport(Protocol):
    async def send(self, msg: NotifierMessage) -> SendResult: ...
    async def aclose(self) -> None: ...


# ---------------------------------------------------------------------------
# SMTP transport
# ---------------------------------------------------------------------------


class _SMTPTransport:
    def __init__(
        self,
        host: str,
        port: int,
        use_tls: bool,
        from_addr: str,
        to_addrs: list[str],
        username: str | None = None,
        password: str | None = None,
        from_name: str | None = None,
    ) -> None:
        self._host = host
        self._port = port
        self._use_tls = use_tls
        self._from_header = _from_header(from_addr, from_name)
        self._to_addrs = to_addrs
        if username is not None and username == "":
            raise ValueError("smtp username must be non-empty if provided")
        self._username = username
        self._password = password if password else None

    async def send(self, msg: NotifierMessage) -> SendResult:
        email = _build_email(
            subject=msg.subject,
            from_header=self._from_header,
            to_addrs=self._to_addrs,
            text=msg.body_plain,
            html=msg.body_html,
        )
        try:
            errors, response = await aiosmtplib.send(
                email,
                hostname=self._host,
                port=self._port,
                start_tls=self._use_tls,
                username=self._username,
                password=self._password,
            )
            if errors:
                return SendResult(
                    ok=False,
                    transient_failure=False,
                    detail=f"partial refusal: {errors}",
                )
            code_str = response.split()[0] if response else "250"
            return SendResult(ok=True, transient_failure=False, detail=f"smtp {code_str}")
        except aiosmtplib.SMTPResponseException as exc:
            # RFC 5321: 4xx → transient (retry later), 5xx → non-transient (permanent)
            transient = exc.code < 500
            return SendResult(
                ok=False,
                transient_failure=transient,
                detail=f"smtp {exc.code} {exc.message}",
            )
        except aiosmtplib.SMTPConnectError as exc:
            return SendResult(
                ok=False,
                transient_failure=True,
                detail=f"connection refused: {exc}",
            )
        except TimeoutError as exc:
            return SendResult(
                ok=False,
                transient_failure=True,
                detail=f"timeout: {exc}",
            )
        except aiosmtplib.SMTPException as exc:
            # Covers SMTPRecipientsRefused, SMTPServerDisconnected, and any other
            # aiosmtplib exception not already handled. Treat as transient — the
            # delivery worker will retry; if it's truly permanent (e.g. all recipients
            # invalid), the retries will exhaust and the alert gets a failed-digest note.
            return SendResult(ok=False, transient_failure=True, detail=f"smtp error: {exc}")

    async def aclose(self) -> None:
        pass


# ---------------------------------------------------------------------------
# ForwardEmail transport
# ---------------------------------------------------------------------------


class _ForwardEmailTransport:
    def __init__(
        self,
        api_token: str,
        from_addr: str,
        to_addrs: list[str],
        from_name: str | None = None,
    ) -> None:
        if not api_token:
            raise ValueError(
                "channel disabled: forwardemail api token not set "
                "(form override or YAS_FORWARDEMAIL_API_TOKEN env var)"
            )
        self._token = api_token
        self._from_header = _from_header(from_addr, from_name)
        self._to_addrs = to_addrs
        self._client = httpx.AsyncClient(timeout=_FORWARDEMAIL_TIMEOUT)

    async def send(self, msg: NotifierMessage) -> SendResult:
        data: dict[str, str] = {
            "from": self._from_header,
            "to": ", ".join(self._to_addrs),
            "subject": msg.subject,
            "text": msg.body_plain,
        }
        if msg.body_html is not None:
            data["html"] = msg.body_html

        try:
            response = await self._client.post(
                _FORWARDEMAIL_API_URL,
                data=data,
                auth=(self._token, ""),
            )
        except httpx.TimeoutException as exc:
            return SendResult(
                ok=False,
                transient_failure=True,
                detail=f"timeout: {exc}",
            )
        except httpx.TransportError as exc:
            return SendResult(
                ok=False,
                transient_failure=True,
                detail=f"network error: {exc}",
            )

        code = response.status_code
        if code < 400:
            return SendResult(ok=True, transient_failure=False, detail=f"http {code}")
        if code == 429 or code >= 500:
            return SendResult(
                ok=False,
                transient_failure=True,
                detail=f"http {code}",
            )
        return SendResult(ok=False, transient_failure=False, detail=f"http {code}")

    async def aclose(self) -> None:
        await self._client.aclose()


# ---------------------------------------------------------------------------
# EmailChannel
# ---------------------------------------------------------------------------


class EmailChannel:
    name: str = "email"
    capabilities: ClassVar[set[NotifierCapability]] = {NotifierCapability.email}

    def __init__(self, config: dict[str, Any], settings: Settings) -> None:
        # The household PATCH stores any dict, so a required field can be absent
        # or null. Raise ValueError (the "config unusable" contract callers
        # catch), not KeyError/TypeError, which escaped build_notifiers and
        # failed every delivery tick until the worker exited.
        try:
            self._transport = _transport_from_config(config, settings)
        except KeyError as exc:
            raise ValueError(f"channel disabled: email config missing {exc.args[0]!r}") from exc
        except TypeError as exc:
            raise ValueError(f"channel disabled: email config invalid: {exc}") from exc

    async def send(self, msg: NotifierMessage) -> SendResult:
        return await self._transport.send(msg)

    async def aclose(self) -> None:
        await self._transport.aclose()


def _required_str(config: dict[str, Any], key: str) -> str:
    """config[key] as text; a null or blank value counts as missing, since
    str(None) would otherwise address mail to or from the literal "None"."""
    value = config[key]
    if value is None or value == "":
        raise KeyError(key)
    return str(value)


def _transport_from_config(config: dict[str, Any], settings: Settings) -> _EmailTransport:
    """Build the transport a saved email config names. A malformed config raises
    KeyError or TypeError, which EmailChannel turns into ValueError."""
    transport_name = config.get("transport")
    from_addr = _required_str(config, "from_addr")
    # Fold all whitespace, CR/LF included: a line break in a header value makes
    # EmailMessage raise mid-delivery (and would otherwise inject a header).
    from_name = " ".join(str(config.get("from_name") or "").split()) or DEFAULT_FROM_NAME
    to_addrs = [str(a) for a in config["to_addrs"]]

    if transport_name == "smtp":
        # Resolution: form-stored value → conventional env var. SMTP
        # password is optional (some servers use IP-based auth).
        password = config.get("password_value") or settings.smtp_password
        return _SMTPTransport(
            host=_required_str(config, "host"),
            port=int(config["port"]),
            use_tls=bool(config.get("use_tls", True)),
            from_addr=from_addr,
            from_name=from_name,
            to_addrs=to_addrs,
            username=str(config["username"]) if "username" in config else None,
            password=password if password else None,
        )
    elif transport_name == "forwardemail":
        api_token = config.get("api_token_value") or settings.forwardemail_api_token or ""
        return _ForwardEmailTransport(
            api_token=api_token,
            from_addr=from_addr,
            from_name=from_name,
            to_addrs=to_addrs,
        )
    else:
        raise ValueError(
            f"EmailChannel: unknown transport {transport_name!r}; expected 'smtp' or 'forwardemail'"
        )
