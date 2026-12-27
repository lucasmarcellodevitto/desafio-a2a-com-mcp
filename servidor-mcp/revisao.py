"""Fecha o caminho das revisões antigas do MCP, que dependem de handshake.

O SDK decide entre o caminho antigo e o atual só pelo header
MCP-Protocol-Version. Sem o header, ou com uma versão antiga nele, um request
sem `_meta` seria atendido, contrariando a regra de não inferir versão nem
capabilities. Aqui esse header é trocado por um valor que o SDK não reconhece
como antigo, e a validação atual do próprio SDK faz a recusa: -32602 quando
falta `_meta`, -32020 quando o header não bate com o corpo.
"""

from __future__ import annotations

from typing import Any

from mcp_types.version import HANDSHAKE_PROTOCOL_VERSIONS

HEADER = b"mcp-protocol-version"
VALOR_NAO_ACEITO = b"ausente-ou-antiga"


class SomenteRevisaoAtual:
    def __init__(self, app: Any) -> None:
        self._app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            versao = dict(scope["headers"]).get(HEADER)
            if versao is None or versao.decode("latin-1").strip() in HANDSHAKE_PROTOCOL_VERSIONS:
                outros = [(nome, valor) for nome, valor in scope["headers"] if nome != HEADER]
                scope = {**scope, "headers": [*outros, (HEADER, VALOR_NAO_ACEITO)]}
        await self._app(scope, receive, send)
