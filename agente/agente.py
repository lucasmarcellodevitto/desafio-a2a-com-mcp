"""O lado servidor A2A do agente: Agent Card e endpoint JSON-RPC.

Escrito direto em Starlette porque o a2a-sdk 1.4.1 lê a falta do header
A2A-Version como versão 0.3 e recusa o request.
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from cliente_mcp import conectar
from ponte import Ponte, TarefaNaoAceitaMensagem
from tarefas import Tarefa

HOST = os.environ.get("AGENTE_HOST", "127.0.0.1")
PORTA = int(os.environ.get("AGENTE_PORTA", "7300"))
URL_A2A = os.environ.get("AGENTE_URL", f"http://localhost:{PORTA}/a2a")
MCP_URL = os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp")

ERRO_DE_JSON = -32700
REQUEST_INVALIDO = -32600
METODO_INEXISTENTE = -32601
PARAMETROS_INVALIDOS = -32602
TASK_INEXISTENTE = -32001
OPERACAO_NAO_SUPORTADA = -32004
VERSAO_NAO_SUPORTADA = -32009

AGENT_CARD = {
    "name": "Central de Salas",
    "description": "Reserva salas de reuniao da Hill Valley Tech.",
    "provider": {"organization": "Hill Valley Tech", "url": "https://hillvalley.example"},
    "version": "1.0.0",
    "supportedInterfaces": [{"url": URL_A2A, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
    "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
    "defaultInputModes": ["text/plain"],
    "defaultOutputModes": ["text/plain"],
    "skills": [
        {
            "id": "reservar-sala",
            "name": "Reservar sala",
            "description": "Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar.",
            "tags": ["salas", "agenda"],
            "inputModes": ["text/plain"],
            "outputModes": ["text/plain"],
            "examples": [
                "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00"
                " fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
            ],
        }
    ],
}


class ErroA2A(Exception):
    def __init__(self, codigo: int, mensagem: str) -> None:
        super().__init__(mensagem)
        self.codigo = codigo


class EndpointA2A:
    def __init__(self, ponte: Ponte) -> None:
        self._ponte = ponte
        self._metodos = {"SendMessage": self._send_message, "GetTask": self._get_task}

    async def tratar(self, bruto: bytes, versao: str | None, traceparent: str | None) -> dict[str, Any]:
        """Recebe o corpo do POST e devolve a resposta JSON-RPC."""
        id_do_request = None
        try:
            try:
                corpo = json.loads(bruto)
            except (ValueError, RecursionError):
                raise ErroA2A(ERRO_DE_JSON, "JSON invalido") from None
            if not isinstance(corpo, dict):
                raise ErroA2A(REQUEST_INVALIDO, "o request precisa ser um objeto JSON-RPC 2.0")
            candidato = corpo.get("id")
            if isinstance(candidato, (str, int)) and not isinstance(candidato, bool):
                id_do_request = candidato
            if corpo.get("jsonrpc") != "2.0" or id_do_request is None or not isinstance(corpo.get("method"), str):
                raise ErroA2A(REQUEST_INVALIDO, "jsonrpc, id e method sao obrigatorios")
            if versao and versao.strip().split(".")[:2] != ["1", "0"]:
                raise ErroA2A(VERSAO_NAO_SUPORTADA, f"versao do A2A nao suportada: {versao}")
            metodo = self._metodos.get(corpo["method"])
            if metodo is None:
                raise ErroA2A(METODO_INEXISTENTE, f"metodo nao suportado: {corpo['method']}")
            params = corpo.get("params")
            if not isinstance(params, dict):
                raise ErroA2A(PARAMETROS_INVALIDOS, "params precisa ser um objeto")
            tarefa = await metodo(params, traceparent)
        except ErroA2A as erro:
            return {"jsonrpc": "2.0", "id": id_do_request, "error": {"code": erro.codigo, "message": str(erro)}}
        return {"jsonrpc": "2.0", "id": id_do_request, "result": {"task": tarefa.para_json()}}

    async def _get_task(self, params: dict[str, Any], _: str | None) -> Tarefa:
        return self._buscar(params.get("id"))

    async def _send_message(self, params: dict[str, Any], traceparent: str | None) -> Tarefa:
        mensagem, texto = ler_mensagem(params.get("message"))
        if "taskId" not in mensagem:
            return await self._ponte.abrir(texto, mensagem, traceparent)
        tarefa = self._buscar(mensagem["taskId"])
        if mensagem.get("contextId", tarefa.context_id) != tarefa.context_id:
            raise ErroA2A(PARAMETROS_INVALIDOS, "contextId nao corresponde ao da Task")
        try:
            await self._ponte.continuar(tarefa, texto, mensagem, traceparent)
        except TarefaNaoAceitaMensagem as recusa:
            raise ErroA2A(OPERACAO_NAO_SUPORTADA, str(recusa)) from None
        return tarefa

    def _buscar(self, id_da_tarefa: Any) -> Tarefa:
        if not isinstance(id_da_tarefa, str):
            raise ErroA2A(PARAMETROS_INVALIDOS, "o id da Task precisa ser um texto")
        tarefa = self._ponte.buscar(id_da_tarefa)
        if tarefa is None:
            raise ErroA2A(TASK_INEXISTENTE, f"Task inexistente: {id_da_tarefa}")
        return tarefa


def ler_mensagem(bruta: Any) -> tuple[dict[str, Any], str]:
    """Valida a mensagem do cliente e devolve o que vai para o histórico e o texto dela."""
    if not isinstance(bruta, dict) or not isinstance(bruta.get("messageId"), str):
        raise ErroA2A(PARAMETROS_INVALIDOS, "message precisa ser um objeto com messageId")
    if bruta.get("role") != "ROLE_USER":
        raise ErroA2A(PARAMETROS_INVALIDOS, "message.role precisa ser ROLE_USER")
    partes = bruta.get("parts")
    if not isinstance(partes, list) or not partes:
        raise ErroA2A(PARAMETROS_INVALIDOS, "message.parts precisa ter ao menos uma parte")
    if not all(isinstance(parte, dict) and isinstance(parte.get("text"), str) for parte in partes):
        raise ErroA2A(PARAMETROS_INVALIDOS, "este agente so aceita partes de texto")
    textos = [parte["text"] for parte in partes]
    mensagem = {
        "messageId": bruta["messageId"],
        "role": "ROLE_USER",
        "parts": [{"text": texto} for texto in textos],
    }
    if bruta.get("taskId"):
        mensagem["taskId"] = bruta["taskId"]
        if bruta.get("contextId"):
            mensagem["contextId"] = bruta["contextId"]
    return mensagem, " ".join(textos)


async def agent_card(_: Request) -> JSONResponse:
    return JSONResponse(AGENT_CARD)


async def a2a(request: Request) -> JSONResponse:
    endpoint: EndpointA2A = request.app.state.endpoint
    resposta = await endpoint.tratar(
        await request.body(), request.headers.get("a2a-version"), request.headers.get("traceparent")
    )
    return JSONResponse(resposta)


@asynccontextmanager
async def ciclo_de_vida(app: Starlette) -> AsyncIterator[None]:
    async with conectar(MCP_URL) as cliente:
        app.state.endpoint = EndpointA2A(Ponte(cliente))
        print(f"[a2a] ouvindo em http://{HOST}:{PORTA}/a2a, MCP em {MCP_URL}", file=sys.stderr, flush=True)
        yield


app = Starlette(
    routes=[
        Route("/.well-known/agent-card.json", agent_card, methods=["GET"]),
        Route("/a2a", a2a, methods=["POST"]),
    ],
    lifespan=ciclo_de_vida,
)


if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORTA, log_level="warning")
