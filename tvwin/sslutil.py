"""TLS en Windows: usar el almacén del sistema (antivirus / proxy corporativo)."""

from __future__ import annotations

import ssl
import urllib.error
import urllib.request
from typing import Any


def configure_system_trust() -> bool:
    """
    Hace que ssl/urllib/requests confíen en los CA de Windows.
    Necesario cuando un antivirus inspecciona HTTPS (certificado 'self signed in chain').
    """
    try:
        import truststore

        truststore.inject_into_ssl()
        return True
    except Exception:  # noqa: BLE001
        return False


def _ssl_context(*, insecure: bool = False) -> ssl.SSLContext:
    if insecure:
        return ssl._create_unverified_context()
    try:
        import truststore

        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:  # noqa: BLE001
        return ssl.create_default_context()


def is_ssl_verify_error(exc: BaseException) -> bool:
    text = str(exc)
    reason = getattr(exc, "reason", None)
    if reason is not None:
        text = f"{text} {reason}"
    upper = text.upper()
    return (
        "CERTIFICATE_VERIFY_FAILED" in upper
        or "SSL:" in upper
        or "SELF SIGNED CERTIFICATE" in upper
    )


def urlopen(
    request: urllib.request.Request,
    *,
    timeout: float = 30,
    allow_insecure_fallback: bool = False,
) -> Any:
    """urlopen con truststore; opcionalmente reintenta sin verificar si el SO bloquea el CA."""
    try:
        return urllib.request.urlopen(
            request,
            timeout=timeout,
            context=_ssl_context(insecure=False),
        )
    except urllib.error.URLError as exc:
        if not allow_insecure_fallback or not is_ssl_verify_error(exc):
            raise
        return urllib.request.urlopen(
            request,
            timeout=timeout,
            context=_ssl_context(insecure=True),
        )
