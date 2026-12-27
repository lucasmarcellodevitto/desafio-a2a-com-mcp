"""Propagação do trace context (W3C) do cliente A2A até o servidor MCP."""

from __future__ import annotations

import re
import secrets

FORMATO = re.compile(r"(?!ff)[0-9a-f]{2}-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})")


def aceitar(header: str | None) -> str | None:
    """Devolve o traceparent recebido, ou None se ele falta ou é inválido."""
    partes = FORMATO.fullmatch(header.strip()) if header else None
    if partes is None or not int(partes[1], 16) or not int(partes[2], 16):
        return None
    return partes[0]


def derivar(traceparent: str) -> str:
    """Mesmo trace-id, com um span-id novo para o request que sai do agente."""
    _, trace_id, _, flags = traceparent.split("-")
    return f"00-{trace_id}-{secrets.token_hex(8)}-{flags}"
