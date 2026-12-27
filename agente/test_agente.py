"""Testes do endpoint A2A com um servidor MCP simulado.

Rode nesta pasta com: uv run python -m unittest
"""

import asyncio
import contextlib
import io
import json
import unittest
from typing import Any

from agente import EndpointA2A
from cliente_mcp import Conclusao, ErroDaTool, FalhaMcp
from ponte import Ponte
from tarefas import Estado, Tarefa, TransicaoInvalida

PEDIDO = "reservar sala=sala-porao inicio=2026-11-03T09:00:00-03:00 fim=2026-11-03T10:00:00-03:00 responsavel=Emmett Brown"


class McpSimulado:
    def __init__(self, resultado: Any = None, tools: tuple[str, ...] = ("reservar_sala",)) -> None:
        self.resultado = resultado
        self.tools = set(tools)
        self.chamadas: list[tuple] = []
        self.liberado = asyncio.Event()
        self.liberado.set()

    async def descobrir_tools(self, traceparent: str | None) -> set[str]:
        self.chamadas.append(("tools/list", traceparent))
        return self.tools

    async def versao_da_politica(self, traceparent: str | None) -> str:
        self.chamadas.append(("resources/read", traceparent))
        return "versao-do-resource"

    async def reservar(self, argumentos: dict, traceparent: str | None, resposta: Any = None) -> Any:
        self.chamadas.append(("tools/call", traceparent))
        await self.liberado.wait()
        if isinstance(self.resultado, Exception):
            raise self.resultado
        return self.resultado or Conclusao({**argumentos, "reserva": "res-0003", "reservado": True, "politica": "x"})


class TestAgente(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.stderr = io.StringIO()
        silencio = contextlib.redirect_stderr(self.stderr)
        silencio.__enter__()
        self.addCleanup(silencio.__exit__, None, None, None)

    def montar(self, mcp: McpSimulado) -> None:
        self.mcp = mcp
        self.ponte = Ponte(mcp)  # type: ignore[arg-type]
        self.endpoint = EndpointA2A(self.ponte)

    async def chamar(self, metodo: str, params: Any, traceparent: str | None = None, versao: str | None = None) -> dict:
        corpo = {"jsonrpc": "2.0", "id": 1, "method": metodo, "params": params}
        return await self.endpoint.tratar(json.dumps(corpo).encode(), versao, traceparent)

    async def enviar(self, texto: str, traceparent: str | None = None, **extras: Any) -> dict:
        mensagem = {"messageId": "m1", "role": "ROLE_USER", "parts": [{"text": texto}], **extras}
        return await self.chamar("SendMessage", {"message": mensagem}, traceparent)

    async def test_reserva_concluida(self) -> None:
        self.montar(McpSimulado())
        tarefa = (await self.enviar(PEDIDO))["result"]["task"]
        self.assertEqual(tarefa["status"]["state"], "TASK_STATE_COMPLETED")
        (artifact,) = tarefa["artifacts"]
        self.assertEqual(artifact["name"], "reserva")
        self.assertEqual(
            json.loads(artifact["parts"][0]["text"]),
            {
                "reserva": "res-0003",
                "sala": "sala-porao",
                "inicio": "2026-11-03T09:00:00-03:00",
                "fim": "2026-11-03T10:00:00-03:00",
                "responsavel": "Emmett Brown",
                "politica": "versao-do-resource",
            },
        )
        self.assertEqual((await self.chamar("GetTask", {"id": tarefa["id"]}))["result"]["task"], tarefa)
        estados = [linha.rpartition("=")[2] for linha in self.stderr.getvalue().splitlines()]
        self.assertEqual(estados, ["TASK_STATE_SUBMITTED", "TASK_STATE_WORKING", "TASK_STATE_COMPLETED"])

    async def test_get_task_durante_a_execucao(self) -> None:
        self.montar(McpSimulado())
        self.mcp.liberado.clear()
        envio = asyncio.create_task(self.enviar(PEDIDO))
        while ("tools/call", None) not in self.mcp.chamadas:
            await asyncio.sleep(0)
        (id_da_tarefa,) = self.ponte._tarefas
        tarefa = (await self.chamar("GetTask", {"id": id_da_tarefa}))["result"]["task"]
        self.assertEqual(tarefa["status"], {"state": "TASK_STATE_WORKING"})
        self.mcp.liberado.set()
        self.assertEqual((await envio)["result"]["task"]["status"]["state"], "TASK_STATE_COMPLETED")

    async def test_descobre_antes_de_chamar_e_repassa_o_trace(self) -> None:
        self.montar(McpSimulado())
        rastro = f"00-{'a' * 32}-{'b' * 16}-01"
        await self.enviar(PEDIDO, rastro)
        await self.enviar(PEDIDO, "invalido")
        nomes = ["tools/list", "resources/read", "tools/call"]
        self.assertEqual(self.mcp.chamadas, [(n, rastro) for n in nomes] + [(n, None) for n in nomes])

    async def test_falhas_terminam_em_failed(self) -> None:
        casos = {
            "Sala inexistente: sala-x": McpSimulado(ErroDaTool("Sala inexistente: sala-x")),
            "servidor MCP indisponivel": McpSimulado(FalhaMcp("servidor MCP indisponivel")),
            "erro interno do agente": McpSimulado(RuntimeError("detalhe")),
            "o servidor MCP nao oferece a tool reservar_sala": McpSimulado(tools=("outra",)),
            "o servidor MCP devolveu uma reserva incompleta": McpSimulado(Conclusao({"reservado": True})),
        }
        for mensagem, mcp in casos.items():
            with self.subTest(mensagem):
                self.montar(mcp)
                tarefa = (await self.enviar(PEDIDO))["result"]["task"]
                self.assertEqual(tarefa["status"]["state"], "TASK_STATE_FAILED")
                self.assertEqual(tarefa["status"]["message"]["parts"], [{"text": mensagem}])
                self.assertEqual(tarefa["history"][-1], tarefa["status"]["message"])
                self.assertEqual(tarefa["artifacts"], [])

    async def test_pedido_fora_do_formato_nao_chama_o_mcp(self) -> None:
        self.montar(McpSimulado())
        for texto in ("quero uma sala", "", PEDIDO.replace(" fim=", " ate="), "escolha=sala-fusca"):
            with self.subTest(texto):
                tarefa = (await self.enviar(texto))["result"]["task"]
                self.assertEqual(tarefa["status"]["state"], "TASK_STATE_FAILED")
                self.assertIn("reservar sala=<id>", tarefa["status"]["message"]["parts"][0]["text"])
        self.assertEqual(self.mcp.chamadas, [])

    async def test_task_terminal_recusa_mensagens(self) -> None:
        self.montar(McpSimulado())
        antes = (await self.enviar(PEDIDO))["result"]["task"]
        self.assertEqual((await self.enviar(PEDIDO, taskId=antes["id"]))["error"]["code"], -32004)
        self.assertEqual((await self.chamar("GetTask", {"id": antes["id"]}))["result"]["task"], antes)

    async def test_erros_de_protocolo(self) -> None:
        self.montar(McpSimulado())
        mensagem = {"messageId": "m", "role": "ROLE_USER", "parts": [{"text": PEDIDO}]}
        casos = [
            (await self.enviar(PEDIDO, taskId="nao-existe"), -32001),
            (await self.chamar("GetTask", {"id": "nao-existe"}), -32001),
            (await self.chamar("GetTask", {}), -32602),
            (await self.chamar("SendMessage", []), -32602),
            (await self.chamar("SendMessage", {}), -32602),
            (await self.chamar("SendMessage", {"message": {**mensagem, "parts": []}}), -32602),
            (await self.chamar("SendMessage", {"message": {**mensagem, "parts": [{"data": {}}]}}), -32602),
            (await self.chamar("SendMessage", {"message": {**mensagem, "role": "ROLE_AGENT"}}), -32602),
            (await self.chamar("SendMessage", {"message": {**mensagem, "taskId": 7}}), -32602),
            (await self.chamar("message/send", {"message": mensagem}), -32601),
            (await self.chamar("SendMessage", {"message": mensagem}, versao="0.3"), -32009),
            (await self.endpoint.tratar(b"{", None, None), -32700),
            (await self.endpoint.tratar(b"[]", None, None), -32600),
            (await self.endpoint.tratar(b'{"jsonrpc":"2.0","method":"GetTask"}', None, None), -32600),
        ]
        for indice, (resposta, codigo) in enumerate(casos):
            with self.subTest(indice):
                self.assertEqual(resposta["error"]["code"], codigo)
        self.assertIn("result", await self.chamar("SendMessage", {"message": mensagem}, versao="1.0"))

    def test_estado_terminal_nao_volta(self) -> None:
        for terminal in (Estado.COMPLETED, Estado.CANCELED, Estado.FAILED):
            for destino in Estado:
                with self.subTest(terminal=terminal, destino=destino), self.assertRaises(TransicaoInvalida):
                    Tarefa(estado=terminal).mudar(destino)


if __name__ == "__main__":
    unittest.main()
