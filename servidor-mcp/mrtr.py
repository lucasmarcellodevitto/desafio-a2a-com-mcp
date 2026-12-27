"""A pergunta da reserva em conflito, no formato MRTR.

O servidor não chama o cliente: ele termina a resposta com `input_required` e
recebe a escolha em um request novo. Nada fica em memória nesse intervalo. O
pedido viaja dentro do requestState, que o SDK sela na saída e verifica na
volta (ver `request_state_security` em servidor.py).
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass

from mcp.server.mcpserver import Context
from mcp.shared.exceptions import MCPError
from mcp_types import (
    MISSING_REQUIRED_CLIENT_CAPABILITY,
    ElicitRequest,
    ElicitRequestFormParams,
    ElicitResult,
    InputRequiredResult,
)

CHAVE = "escolha_de_sala"


@dataclass(frozen=True)
class Pedido:
    """O pedido original e as salas oferecidas, como foram selados."""

    sala: str
    inicio: str
    fim: str
    responsavel: str
    alternativas: list[str]


def pedido_selado(ctx: Context) -> Pedido | None:
    """O pedido trazido por um retry, ou None se este é o primeiro request."""
    if ctx.request_state is None:
        return None
    return Pedido(**json.loads(ctx.request_state))


def resposta_do_usuario(ctx: Context) -> ElicitResult | None:
    resposta = (ctx.input_responses or {}).get(CHAVE)
    return resposta if isinstance(resposta, ElicitResult) else None


def exigir_elicitation(ctx: Context) -> None:
    """Recusa com -32021 o cliente que não declarou elicitation em form mode."""
    capabilities = ctx.client_capabilities
    elicitation = capabilities.elicitation if capabilities else None
    if elicitation is None or elicitation.form is None:
        raise MCPError(
            code=MISSING_REQUIRED_CLIENT_CAPABILITY,
            message="O cliente nao declarou a capability de elicitation em form mode",
            data={"requiredCapabilities": {"elicitation": {"form": {}}}},
        )


def pedir_escolha(pedido: Pedido) -> InputRequiredResult:
    pergunta = ElicitRequestFormParams(
        message="A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa.",
        requested_schema={
            "type": "object",
            "properties": {
                "sala": {
                    "type": "string",
                    "title": "Sala",
                    "description": "Sala alternativa escolhida",
                    "enum": pedido.alternativas,
                }
            },
            "required": ["sala"],
        },
    )
    return InputRequiredResult(
        input_requests={CHAVE: ElicitRequest(params=pergunta)},
        request_state=json.dumps(asdict(pedido)),
    )
