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
from cliente_mcp import Conclusao, ErroDaTool, FalhaMcp, Pausa, Resposta
from ponte import Ponte
from tarefas import Estado, Tarefa, TransicaoInvalida

PEDIDO = "reservar sala=sala-porao inicio=2026-11-03T09:00:00-03:00 fim=2026-11-03T10:00:00-03:00 responsavel=Emmett Brown"

PAUSA = Pausa("chave", "sala", ["sala-b", "sala-a"], "estado-secreto")


class McpSimulado:
    def __init__(self, resultado: Any = None, tools: tuple[str, ...] = ("reservar_sala",)) -> None:
        self.resultado = resultado
        self.tools = set(tools)
        self.chamadas: list[tuple] = []
        self.reservas: list[tuple[dict, Resposta | None]] = []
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
        self.reservas.append((argumentos, resposta))
        await self.liberado.wait()
        resultado = self.resultado.pop(0) if isinstance(self.resultado, list) else self.resultado
        if isinstance(resultado, Exception):
            raise resultado
        return resultado or Conclusao({**argumentos, "reserva": "res-0003", "reservado": True, "politica": "x"})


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

    async def pausar(self, *resultados: Any, traceparent: str | None = None) -> dict:
        self.montar(McpSimulado([PAUSA, *resultados]))
        tarefa = (await self.enviar(PEDIDO, traceparent))["result"]["task"]
        self.assertEqual(tarefa["status"]["state"], "TASK_STATE_INPUT_REQUIRED")
        return tarefa

    async def test_pausa_mostra_so_as_alternativas(self) -> None:
        tarefa = await self.pausar()
        self.assertEqual(tarefa["status"]["message"]["parts"], [{"text": "alternativas: sala-b, sala-a"}])
        self.assertEqual(tarefa["artifacts"], [])
        self.assertNotIn(PAUSA.request_state, json.dumps(tarefa) + self.stderr.getvalue())

    async def test_escolha_vira_retry_com_a_mesma_pausa(self) -> None:
        pausada = await self.pausar(None)
        tarefa = (await self.enviar("escolha=sala-a", taskId=pausada["id"], contextId=pausada["contextId"]))["result"]["task"]
        self.assertEqual((tarefa["id"], tarefa["status"]["state"]), (pausada["id"], "TASK_STATE_COMPLETED"))
        (inicial, _), (argumentos, resposta) = self.mcp.reservas
        self.assertEqual(argumentos, inicial)
        assert resposta is not None
        self.assertIs(resposta.pausa, PAUSA)
        self.assertEqual(resposta.escolha, "sala-a")
        self.assertEqual(
            [m["parts"][0]["text"] for m in tarefa["history"]][:3], [PEDIDO, "alternativas: sala-b, sala-a", "escolha=sala-a"]
        )

    async def test_recusa_termina_em_canceled(self) -> None:
        pausada = await self.pausar(Conclusao({"reservado": False, "motivo": "recusado"}))
        tarefa = (await self.enviar("escolha=recusar", taskId=pausada["id"]))["result"]["task"]
        self.assertEqual((tarefa["status"]["state"], tarefa["artifacts"]), ("TASK_STATE_CANCELED", []))
        resposta = self.mcp.reservas[-1][1]
        assert resposta is not None
        self.assertIsNone(resposta.escolha)

    async def test_resposta_invalida_repete_a_pergunta_sem_chamar_o_mcp(self) -> None:
        pausada = await self.pausar(None)
        for texto in ("escolha=sala-c", "sala-a", "escolha=", "escolha=sala-a escolha=sala-b", PEDIDO):
            with self.subTest(texto):
                status = (await self.enviar(texto, taskId=pausada["id"]))["result"]["task"]["status"]
                self.assertEqual(status["state"], "TASK_STATE_INPUT_REQUIRED")
                self.assertEqual(status["message"]["parts"], [{"text": "alternativas: sala-b, sala-a"}])
        self.assertEqual(len(self.mcp.reservas), 1)
        fim = (await self.enviar("escolha=sala-b", taskId=pausada["id"]))["result"]["task"]
        self.assertEqual(fim["status"]["state"], "TASK_STATE_COMPLETED")

    async def test_servidor_pergunta_de_novo_no_retry(self) -> None:
        nova = Pausa("chave", "sala", ["sala-b"], "outro-estado-secreto")
        pausada = await self.pausar(nova, None)
        tarefa = (await self.enviar("escolha=sala-a", taskId=pausada["id"]))["result"]["task"]
        self.assertEqual(tarefa["status"]["message"]["parts"], [{"text": "alternativas: sala-b"}])
        await self.enviar("escolha=sala-b", taskId=pausada["id"])
        resposta = self.mcp.reservas[-1][1]
        assert resposta is not None
        self.assertIs(resposta.pausa, nova)

    async def test_respostas_simultaneas_fazem_um_so_retry(self) -> None:
        pausada = await self.pausar(None)
        self.mcp.liberado.clear()
        primeira = asyncio.create_task(self.enviar("escolha=sala-a", taskId=pausada["id"]))
        await asyncio.sleep(0)
        self.assertEqual((await self.enviar("escolha=sala-b", taskId=pausada["id"]))["error"]["code"], -32004)
        self.mcp.liberado.set()
        self.assertEqual((await primeira)["result"]["task"]["status"]["state"], "TASK_STATE_COMPLETED")
        self.assertEqual(len(self.mcp.reservas), 2)

    async def test_trace_da_continuacao(self) -> None:
        abertura, continuacao = (f"00-{letra * 32}-{'b' * 16}-01" for letra in "ac")
        for enviado, esperado in ((None, abertura), (continuacao, continuacao)):
            with self.subTest(enviado):
                pausada = await self.pausar(None, traceparent=abertura)
                await self.enviar("escolha=sala-a", enviado, taskId=pausada["id"])
                self.assertEqual(self.mcp.chamadas[-1], ("tools/call", esperado))

    async def test_falha_no_retry_e_contexto_errado(self) -> None:
        pausada = await self.pausar(FalhaMcp("Invalid or expired requestState"))
        errada = await self.enviar("escolha=sala-a", taskId=pausada["id"], contextId="outro")
        self.assertEqual(errada["error"]["code"], -32602)
        tarefa = (await self.enviar("escolha=sala-a", taskId=pausada["id"]))["result"]["task"]
        self.assertEqual(tarefa["status"]["state"], "TASK_STATE_FAILED")

    def test_estado_terminal_nao_volta(self) -> None:
        for terminal in (Estado.COMPLETED, Estado.CANCELED, Estado.FAILED):
            for destino in Estado:
                with self.subTest(terminal=terminal, destino=destino), self.assertRaises(TransicaoInvalida):
                    Tarefa(estado=terminal).mudar(destino)


if __name__ == "__main__":
    unittest.main()
