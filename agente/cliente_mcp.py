"""O lado host MCP do agente: descobre, lê e chama o servidor das salas.

O `input_required` sai daqui cru, como uma `Pausa`. O SDK também sabe responder
à elicitation por um callback, mas aí o ciclo fecharia aqui dentro e a pergunta
nunca chegaria ao cliente A2A.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx2
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from mcp_types import (
    INTERNAL_ERROR,
    CallToolResult,
    ClientCapabilities,
    DiscoverResult,
    ElicitationCapability,
    ElicitRequest,
    ElicitRequestFormParams,
    ElicitResult,
    FormElicitationCapability,
    Implementation,
    InputRequiredResult,
    PaginatedRequestParams,
    ServerCapabilities,
    TextContent,
    TextResourceContents,
)

import rastro

REVISAO = "2026-07-28"
TOOL_DE_RESERVA = "reservar_sala"
URI_DA_POLITICA = "politica://uso"
LIMITE_DE_ESPERA_EM_SEGUNDOS = 20


class FalhaMcp(Exception):
    """O servidor MCP recusou o request, respondeu fora do contrato ou está fora do ar."""


@dataclass(frozen=True)
class Pausa:
    """Pergunta do servidor, com o que é preciso devolver no retry."""

    chave: str
    campo: str
    opcoes: list[str]
    # Opaco: guardar e ecoar. Fora do repr para não vazar em log.
    request_state: str = field(repr=False)


@dataclass(frozen=True)
class Resposta:
    """O que o usuário decidiu sobre uma `Pausa`. Sem escolha, ele recusou."""

    pausa: Pausa
    escolha: str | None


@dataclass(frozen=True)
class Conclusao:
    dados: dict[str, Any]


@dataclass(frozen=True)
class ErroDaTool:
    mensagem: str


class TransporteResiliente(httpx2.AsyncHTTPTransport):
    """Transforma falha de rede em HTTP 503.

    Uma exceção de conexão encerraria a sessão do SDK e, com ela, o agente. Como
    resposta de erro, ela atinge só o request que falhou.
    """

    async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
        try:
            resposta = await super().handle_async_request(request)
            await resposta.aread()  # a conexão também pode cair no meio do corpo
            return resposta
        except httpx2.TransportError:
            erro = {"code": INTERNAL_ERROR, "message": "servidor MCP indisponivel"}
            return httpx2.Response(503, json={"jsonrpc": "2.0", "id": None, "error": erro})


class SessaoDoAgente(ClientSession):
    def _build_capabilities(self, version: str) -> ClientCapabilities:
        # O SDK só declara elicitation se houver callback e, nesse caso, inclui o modo url,
        # que este agente não atende.
        return ClientCapabilities(elicitation=ElicitationCapability(form=FormElicitationCapability()))


class ClienteMcp:
    """Uma sessão do SDK para a vida toda do processo.

    Isso não é sessão de protocolo: cada request leva versão e capabilities
    próprias. O que se ganha é um contador de ids único, então o retry nunca
    repete o id do request inicial.
    """

    def __init__(self, sessao: ClientSession) -> None:
        self._sessao = sessao

    async def descobrir_tools(self, traceparent: str | None) -> set[str]:
        nomes: set[str] = set()
        cursor: str | None = None
        while True:
            params = PaginatedRequestParams.model_validate({"cursor": cursor, "_meta": _meta(traceparent)})
            with _falhas_do_mcp():
                pagina = await self._sessao.list_tools(params=params)
            nomes.update(tool.name for tool in pagina.tools)
            cursor = pagina.next_cursor
            if cursor is None:
                return nomes

    async def versao_da_politica(self, traceparent: str | None) -> str:
        with _falhas_do_mcp():
            resultado = await self._sessao.read_resource(URI_DA_POLITICA, meta=_meta(traceparent))
        texto = next((c.text for c in resultado.contents if isinstance(c, TextResourceContents)), "")
        rotulo, _, versao = texto.partition("\n")[0].partition(":")
        if rotulo.strip() != "versao" or not versao.strip():
            raise FalhaMcp(f"{URI_DA_POLITICA} nao declara a versao na primeira linha")
        return versao.strip()

    async def reservar(
        self, argumentos: dict[str, str], traceparent: str | None, resposta: Resposta | None = None
    ) -> Pausa | Conclusao | ErroDaTool:
        """Chama a tool de reserva. Com `resposta`, é o retry de uma pausa."""
        extras: dict[str, Any] = {}
        if resposta is not None:
            extras["input_responses"] = {resposta.pausa.chave: _resultado_da_elicitation(resposta)}
            extras["request_state"] = resposta.pausa.request_state
        with _falhas_do_mcp():
            resultado = await self._sessao.call_tool(
                TOOL_DE_RESERVA, argumentos, meta=_meta(traceparent), allow_input_required=True, **extras
            )
        if isinstance(resultado, InputRequiredResult):
            return _ler_pausa(resultado)
        if resultado.is_error:
            return ErroDaTool(_texto(resultado))
        return Conclusao(resultado.structured_content or {})


@asynccontextmanager
async def conectar(url: str) -> AsyncIterator[ClienteMcp]:
    """Prepara o cliente sem falar com o servidor, que pode subir depois do agente."""
    http = httpx2.AsyncClient(transport=TransporteResiliente(), timeout=LIMITE_DE_ESPERA_EM_SEGUNDOS)
    async with http, streamable_http_client(url, http_client=http) as (leitura, escrita):
        sessao = SessaoDoAgente(
            leitura,
            escrita,
            read_timeout_seconds=LIMITE_DE_ESPERA_EM_SEGUNDOS,
            client_info=Implementation(name="agente-central-de-salas", version="1.0.0"),
        )
        async with sessao:
            sessao.adopt(
                DiscoverResult(
                    supported_versions=[REVISAO],
                    capabilities=ServerCapabilities(),
                    result_type="complete",
                    ttl_ms=0,
                    cache_scope="private",
                )
            )
            yield ClienteMcp(sessao)


class _falhas_do_mcp:
    """Traduz as falhas do SDK. O texto do erro JSON-RPC é mantido."""

    def __enter__(self) -> None:
        return None

    def __exit__(self, tipo: Any, erro: BaseException | None, rastreio: Any) -> None:
        if isinstance(erro, MCPError):
            raise FalhaMcp(erro.error.message) from erro
        if isinstance(erro, Exception):
            raise FalhaMcp("falha ao falar com o servidor MCP") from erro


def _meta(traceparent: str | None) -> Any:
    return {"traceparent": rastro.derivar(traceparent)} if traceparent else {}


def _texto(resultado: CallToolResult) -> str:
    return "\n".join(bloco.text for bloco in resultado.content if isinstance(bloco, TextContent))


def _resultado_da_elicitation(resposta: Resposta) -> ElicitResult:
    if resposta.escolha is None:
        return ElicitResult(action="decline")
    return ElicitResult(action="accept", content={resposta.pausa.campo: resposta.escolha})


def _ler_pausa(resultado: InputRequiredResult) -> Pausa:
    """Lê a pergunta pelo schema dela, sem supor a chave nem recalcular as opções."""
    pedidos = resultado.input_requests or {}
    if len(pedidos) != 1 or not resultado.request_state:
        raise FalhaMcp("o servidor MCP pediu algo que o agente nao sabe responder")
    ((chave, pedido),) = pedidos.items()
    params = pedido.params if isinstance(pedido, ElicitRequest) else None
    propriedades = params.requested_schema.get("properties", {}) if isinstance(params, ElicitRequestFormParams) else {}
    if len(propriedades) != 1:
        raise FalhaMcp("o servidor MCP pediu algo que o agente nao sabe responder")
    ((campo, schema),) = propriedades.items()
    # Com uma alternativa só, alguns geradores de schema emitem const no lugar de enum.
    opcoes = schema.get("enum") or ([schema["const"]] if "const" in schema else [])
    if not opcoes:
        raise FalhaMcp("o servidor MCP nao informou as alternativas")
    return Pausa(chave, campo, opcoes, resultado.request_state)
