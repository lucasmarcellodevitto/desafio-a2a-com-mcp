"""Liga a Task do A2A ao ciclo de MRTR do servidor MCP.

A ponte tem dois pontos. Em `_pausar`, o input_required vira
TASK_STATE_INPUT_REQUIRED e o requestState fica guardado, ligado à Task. Em
`continuar`, a resposta do cliente A2A leva o requestState de volta ao servidor
em um tools/call novo.

Aqui só há tradução de protocolo. Conflito, política e alternativas são decisão
do servidor MCP.
"""

from __future__ import annotations

import json
import re
import sys
import traceback
from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Any

import rastro
from cliente_mcp import TOOL_DE_RESERVA, ClienteMcp, ErroDaTool, FalhaMcp, Pausa, Resposta
from tarefas import Estado, Tarefa, novo_id

FORMATO = "reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"
PEDIDO = re.compile(
    r"reservar\s+sala=(?P<sala>\S+)\s+inicio=(?P<inicio>\S+)\s+fim=(?P<fim>\S+)\s+responsavel=(?P<responsavel>\S.*)"
)
ESCOLHA = re.compile(r"escolha=(\S+)")
RECUSA = "recusar"
CAMPOS_DO_ARTIFACT = ("reserva", "sala", "inicio", "fim", "responsavel")


class TarefaNaoAceitaMensagem(Exception):
    """A Task não está pausada: já terminou ou ainda está em execução."""


@dataclass(frozen=True)
class Chamada:
    """O que se repete no retry e no artifact, fixado na abertura da Task."""

    argumentos: dict[str, str]
    politica: str
    traceparent: str | None


class Ponte:
    def __init__(self, cliente: ClienteMcp) -> None:
        self._cliente = cliente
        self._tarefas: dict[str, Tarefa] = {}
        # Fora da Tarefa de propósito: nada daqui pode aparecer em uma resposta A2A.
        self._pausas: dict[str, tuple[Chamada, Pausa]] = {}

    def buscar(self, id_da_tarefa: str) -> Tarefa | None:
        return self._tarefas.get(id_da_tarefa)

    async def abrir(self, texto: str, mensagem: dict[str, Any], traceparent: str | None) -> Tarefa:
        """Cria a Task e a conduz até terminar ou pausar."""
        tarefa = Tarefa(historico=[mensagem])
        self._tarefas[tarefa.id] = tarefa
        tarefa.registrar()
        tarefa.mudar(Estado.WORKING)
        await self._conduzir(tarefa, self._reservar(tarefa, texto, rastro.aceitar(traceparent)))
        return tarefa

    async def continuar(self, tarefa: Tarefa, texto: str, mensagem: dict[str, Any], traceparent: str | None) -> None:
        """Leva a resposta do cliente A2A para a pergunta que pausou a Task."""
        if tarefa.estado is not Estado.INPUT_REQUIRED:
            raise TarefaNaoAceitaMensagem(f"a Task esta em {tarefa.estado.value} e nao aceita mensagens")
        tarefa.historico.append(mensagem)
        chamada, pausa = self._pausas[tarefa.id]
        partes = ESCOLHA.fullmatch(texto.strip())
        escolha = partes[1] if partes else None
        if escolha != RECUSA and escolha not in pausa.opcoes:
            self._perguntar(tarefa, pausa)
            return
        # Sem await até aqui: uma segunda resposta simultânea já encontra a Task em WORKING.
        del self._pausas[tarefa.id]
        tarefa.mudar(Estado.WORKING)
        resposta = Resposta(pausa, None if escolha == RECUSA else escolha)
        traceparent = rastro.aceitar(traceparent) or chamada.traceparent
        await self._conduzir(tarefa, self._chamar(tarefa, chamada, traceparent, resposta))

    async def _conduzir(self, tarefa: Tarefa, execucao: Awaitable[None]) -> None:
        """Garante que nenhuma Task fique presa em WORKING."""
        try:
            await execucao
        except FalhaMcp as falha:
            tarefa.mudar(Estado.FAILED, str(falha))
        except Exception:
            # O detalhe vai só para o log.
            traceback.print_exc(file=sys.stderr)
            tarefa.mudar(Estado.FAILED, "erro interno do agente")

    async def _reservar(self, tarefa: Tarefa, texto: str, traceparent: str | None) -> None:
        pedido = PEDIDO.fullmatch(texto.strip())
        if pedido is None:
            tarefa.mudar(Estado.FAILED, f"Pedido fora do formato. Use: {FORMATO}")
            return
        if TOOL_DE_RESERVA not in await self._cliente.descobrir_tools(traceparent):
            raise FalhaMcp(f"o servidor MCP nao oferece a tool {TOOL_DE_RESERVA}")
        politica = await self._cliente.versao_da_politica(traceparent)
        await self._chamar(tarefa, Chamada(pedido.groupdict(), politica, traceparent), traceparent)

    async def _chamar(
        self, tarefa: Tarefa, chamada: Chamada, traceparent: str | None, resposta: Resposta | None = None
    ) -> None:
        resultado = await self._cliente.reservar(chamada.argumentos, traceparent, resposta)
        if isinstance(resultado, ErroDaTool):
            tarefa.mudar(Estado.FAILED, resultado.mensagem)
        elif isinstance(resultado, Pausa):
            # Também vale para o retry: o servidor pode perguntar de novo.
            self._pausar(tarefa, chamada, resultado)
        elif resultado.dados.get("reservado") is False:
            tarefa.mudar(Estado.CANCELED, "Reserva cancelada: nenhuma alternativa foi aceita.")
        else:
            self._concluir(tarefa, resultado.dados, chamada.politica)

    def _pausar(self, tarefa: Tarefa, chamada: Chamada, pausa: Pausa) -> None:
        """O input_required do MCP vira TASK_STATE_INPUT_REQUIRED."""
        self._pausas[tarefa.id] = (chamada, pausa)
        self._perguntar(tarefa, pausa)

    def _perguntar(self, tarefa: Tarefa, pausa: Pausa) -> None:
        tarefa.mudar(Estado.INPUT_REQUIRED, "alternativas: " + ", ".join(pausa.opcoes))

    def _concluir(self, tarefa: Tarefa, dados: dict[str, Any], politica: str) -> None:
        if not all(dados.get(campo) for campo in CAMPOS_DO_ARTIFACT):
            raise FalhaMcp("o servidor MCP devolveu uma reserva incompleta")
        reserva = {campo: dados[campo] for campo in CAMPOS_DO_ARTIFACT} | {"politica": politica}
        tarefa.artifacts.append(
            {
                "artifactId": novo_id("art"),
                "name": "reserva",
                "parts": [{"text": json.dumps(reserva, ensure_ascii=False)}],
            }
        )
        tarefa.mudar(Estado.COMPLETED, f"Reserva {reserva['reserva']} confirmada na {reserva['sala']}.")
