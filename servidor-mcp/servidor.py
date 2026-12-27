"""Servidor MCP das salas, em Streamable HTTP e sem sessão."""

from __future__ import annotations

import functools
import os
import sys
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

import uvicorn
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.request_state import RequestStateSecurity
from mcp_types import CallToolResult, InputRequiredResult, TextContent
from pydantic import BaseModel

from mrtr import Pedido, exigir_elicitation, pedido_selado, pedir_escolha, resposta_do_usuario
from registro import RegistroDeRequests
from revisao import SomenteRevisaoAtual
from salas import RegraViolada, Salas

HOST = os.environ.get("MCP_HOST", "127.0.0.1")
PORTA = int(os.environ.get("MCP_PORTA", "7301"))
PASTA_DE_DADOS = Path(os.environ.get("DADOS_DIR") or Path(__file__).resolve().parent.parent / "dados")

VALIDADE_DO_ESTADO_EM_SEGUNDOS = 15 * 60
MINIMO_DE_BYTES_DO_SEGREDO = 32


def ler_segredo() -> str:
    """Lê a chave de integridade do requestState. Sem ela o servidor não sobe."""
    segredo = os.environ.get("REQUEST_STATE_SECRET", "")
    try:
        tamanho = len(bytes.fromhex(segredo))  # em hexadecimal, dois caracteres valem um byte
    except ValueError:
        tamanho = len(segredo.encode())
    if tamanho < MINIMO_DE_BYTES_DO_SEGREDO:
        sys.exit(
            f"REQUEST_STATE_SECRET ausente ou com menos de {MINIMO_DE_BYTES_DO_SEGREDO} bytes. Gere e exporte com:\n"
            "  export REQUEST_STATE_SECRET=\"$(python3 -c 'import secrets; print(secrets.token_hex(32))')\""
        )
    return segredo


class Sala(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[Sala]


class Conflito(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[Conflito]


class ResultadoDaReserva(BaseModel):
    reserva: str | None = None
    reservado: bool
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


def erros_de_regra(tool: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Devolve a regra violada como erro de execução, com o texto exato.

    Uma exceção solta também viraria isError, mas o SDK prefixa a mensagem.
    """

    @functools.wraps(tool)
    async def executar(*args: Any, **kwargs: Any) -> Any:
        try:
            return await tool(*args, **kwargs)
        except RegraViolada as erro:
            return CallToolResult(content=[TextContent(type="text", text=str(erro))], is_error=True)

    return executar


def criar_servidor(dominio: Salas, segredo: str) -> MCPServer:
    mcp = MCPServer(
        "central-de-salas",
        version="1.0.0",
        request_state_security=RequestStateSecurity(keys=[segredo], ttl=VALIDADE_DO_ESTADO_EM_SEGUNDOS),
    )

    @mcp.resource("politica://uso", name="politica-de-uso", mime_type="text/markdown")
    def politica_de_uso() -> str:
        """Politica de uso das salas, com a versao na primeira linha."""
        return dominio.politica

    @mcp.tool()
    async def listar_salas() -> ListaDeSalas:
        """Lista todas as salas com capacidade e recursos."""
        return ListaDeSalas(salas=[Sala(**sala) for sala in dominio.salas])

    @mcp.tool()
    @erros_de_regra
    async def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
        """Diz se uma sala esta livre no intervalo, e quais reservas conflitam."""
        dominio.validar(sala, inicio, fim)
        conflitos = [Conflito.model_validate(asdict(reserva)) for reserva in dominio.conflitos(sala, inicio, fim)]
        return Disponibilidade(sala=sala, livre=not conflitos, conflitos=conflitos)

    def confirmar(sala: str, inicio: str, fim: str, responsavel: str) -> ResultadoDaReserva:
        reserva = dominio.reservar(sala, inicio, fim, responsavel)
        return ResultadoDaReserva(
            reserva=reserva.id,
            reservado=True,
            sala=reserva.sala,
            inicio=reserva.inicio,
            fim=reserva.fim,
            responsavel=reserva.responsavel,
            politica=dominio.versao_da_politica,
        )

    def perguntar(ctx: Context, sala: str, inicio: str, fim: str, responsavel: str) -> InputRequiredResult:
        alternativas = dominio.alternativas(sala, inicio, fim)
        if not alternativas:
            raise RegraViolada("Sem alternativas disponiveis no intervalo")
        exigir_elicitation(ctx)
        return pedir_escolha(Pedido(sala, inicio, fim, responsavel, alternativas))

    def retomar(ctx: Context, pedido: Pedido) -> ResultadoDaReserva | InputRequiredResult:
        """Conclui o pedido selado. Os argumentos reenviados no retry não são usados."""
        resposta = resposta_do_usuario(ctx)
        if resposta is not None and resposta.action != "accept":
            return ResultadoDaReserva(reservado=False, motivo="recusado")
        escolhida = (resposta.content or {}).get("sala") if resposta else None
        if escolhida in pedido.alternativas and not dominio.conflitos(escolhida, pedido.inicio, pedido.fim):
            return confirmar(escolhida, pedido.inicio, pedido.fim, pedido.responsavel)
        # Sem resposta, escolha não oferecida ou sala ocupada durante a pausa: pergunta de novo.
        return perguntar(ctx, pedido.sala, pedido.inicio, pedido.fim, pedido.responsavel)

    @mcp.tool()
    @erros_de_regra
    async def reservar_sala(
        sala: str, inicio: str, fim: str, responsavel: str, ctx: Context
    ) -> ResultadoDaReserva | InputRequiredResult:
        """Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar."""
        pedido = pedido_selado(ctx)
        if pedido is not None:
            return retomar(ctx, pedido)
        dominio.validar(sala, inicio, fim)
        if dominio.conflitos(sala, inicio, fim):
            return perguntar(ctx, sala, inicio, fim, responsavel)
        return confirmar(sala, inicio, fim, responsavel)

    return mcp


def main() -> None:
    mcp = criar_servidor(Salas(PASTA_DE_DADOS), ler_segredo())
    app = mcp.streamable_http_app(streamable_http_path="/mcp", json_response=True, stateless_http=True, host=HOST)
    print(f"[mcp] ouvindo em http://{HOST}:{PORTA}/mcp", file=sys.stderr, flush=True)
    uvicorn.run(RegistroDeRequests(SomenteRevisaoAtual(app)), host=HOST, port=PORTA, log_level="warning")


if __name__ == "__main__":
    main()
