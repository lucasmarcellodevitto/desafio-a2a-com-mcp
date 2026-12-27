"""Liga a Task do A2A à chamada da tool no servidor MCP.

Aqui só há tradução de protocolo. Conflito, política e alternativas são decisão
do servidor MCP.
"""

from __future__ import annotations

import json
import re
import sys
import traceback
from typing import Any

import rastro
from cliente_mcp import TOOL_DE_RESERVA, ClienteMcp, Conclusao, ErroDaTool, FalhaMcp, Pausa
from tarefas import Estado, Tarefa, novo_id

FORMATO = "reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"
PEDIDO = re.compile(
    r"reservar\s+sala=(?P<sala>\S+)\s+inicio=(?P<inicio>\S+)\s+fim=(?P<fim>\S+)\s+responsavel=(?P<responsavel>\S.*)"
)
CAMPOS_DO_ARTIFACT = ("reserva", "sala", "inicio", "fim", "responsavel")


class Ponte:
    def __init__(self, cliente: ClienteMcp) -> None:
        self._cliente = cliente
        self._tarefas: dict[str, Tarefa] = {}

    def buscar(self, id_da_tarefa: str) -> Tarefa | None:
        return self._tarefas.get(id_da_tarefa)

    async def abrir(self, texto: str, mensagem: dict[str, Any], traceparent: str | None) -> Tarefa:
        """Cria a Task e a conduz até um estado terminal."""
        tarefa = Tarefa(historico=[mensagem])
        self._tarefas[tarefa.id] = tarefa
        tarefa.registrar()
        tarefa.mudar(Estado.WORKING)
        try:
            await self._executar(tarefa, texto, rastro.aceitar(traceparent))
        except FalhaMcp as falha:
            tarefa.mudar(Estado.FAILED, str(falha))
        except Exception:
            # Nenhuma Task pode ficar presa em WORKING. O detalhe vai só para o log.
            traceback.print_exc(file=sys.stderr)
            tarefa.mudar(Estado.FAILED, "erro interno do agente")
        return tarefa

    async def _executar(self, tarefa: Tarefa, texto: str, traceparent: str | None) -> None:
        pedido = PEDIDO.fullmatch(texto.strip())
        if pedido is None:
            tarefa.mudar(Estado.FAILED, f"Pedido fora do formato. Use: {FORMATO}")
            return
        if TOOL_DE_RESERVA not in await self._cliente.descobrir_tools(traceparent):
            raise FalhaMcp(f"o servidor MCP nao oferece a tool {TOOL_DE_RESERVA}")
        politica = await self._cliente.versao_da_politica(traceparent)
        resultado = await self._cliente.reservar(pedido.groupdict(), traceparent)
        self._aplicar(tarefa, resultado, politica)

    def _aplicar(self, tarefa: Tarefa, resultado: Pausa | Conclusao | ErroDaTool, politica: str) -> None:
        if isinstance(resultado, ErroDaTool):
            tarefa.mudar(Estado.FAILED, resultado.mensagem)
        elif isinstance(resultado, Pausa):
            # Provisório: a pausa da Task entra na próxima etapa.
            tarefa.mudar(Estado.FAILED, "Sala ocupada no intervalo")
        else:
            self._concluir(tarefa, resultado.dados, politica)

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
