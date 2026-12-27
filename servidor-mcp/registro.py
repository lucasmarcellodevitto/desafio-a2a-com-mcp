"""Registro no stderr de cada request MCP recebido.

Fica na camada ASGI, antes do SDK, para que os requests recusados pelo próprio
protocolo (por exemplo, com `_meta` incompleto) também apareçam.
"""

from __future__ import annotations

import json
import sys
from typing import Any


def _objeto(valor: Any) -> dict:
    return valor if isinstance(valor, dict) else {}


def linha_de_registro(corpo: bytes) -> str:
    """Monta a linha de log. O requestState nunca é escrito, só se ele veio."""
    try:
        mensagem = _objeto(json.loads(corpo))
    except (ValueError, RecursionError):
        return "[mcp] metodo=null id=null corpo=invalido traceparent=null"
    params = _objeto(mensagem.get("params"))
    meta = _objeto(params.get("_meta"))
    capabilities = meta.get("io.modelcontextprotocol/clientCapabilities")
    campos = {
        "metodo": mensagem.get("method"),
        "id": mensagem.get("id"),
        "alvo": params.get("name") or params.get("uri"),
        "retry": params.get("requestState") is not None,
        "traceparent": meta.get("traceparent"),
        "capabilities": capabilities,
    }
    # json.dumps escapa quebras de linha: o cliente não consegue forjar linhas de log.
    return "[mcp] " + " ".join(f"{nome}={json.dumps(valor)}" for nome, valor in campos.items())


class RegistroDeRequests:
    def __init__(self, app: Any) -> None:
        self._app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http" or scope["method"] != "POST":
            await self._app(scope, receive, send)
            return

        corpo = b""
        while True:
            evento = await receive()
            if evento["type"] != "http.request":
                return  # o cliente desconectou antes de terminar o envio
            corpo += evento.get("body", b"")
            if not evento.get("more_body", False):
                break
        print(linha_de_registro(corpo), file=sys.stderr, flush=True)

        entregue = False

        async def reentregar() -> Any:
            nonlocal entregue
            if entregue:
                return await receive()
            entregue = True
            return {"type": "http.request", "body": corpo, "more_body": False}

        await self._app(scope, reentregar, send)
