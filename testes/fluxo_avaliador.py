#!/usr/bin/env python3
"""Fluxo do avaliador de ponta a ponta, com os dois processos reais.

Cobre o que o validador não alcança: reinício do servidor MCP, conteúdo do log
e vazamento do requestState. Só biblioteca padrão. Rode na raiz do repositório:

    python3 testes/fluxo_avaliador.py

Usa portas livres, então pode rodar com os processos da entrega no ar. O Python
de cada processo é o do `.venv` da pasta dele; para usar outro, defina
PYTHON_MCP e PYTHON_AGENTE.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
WIRE = RAIZ / "exemplos" / "wire"
PYTHON_MCP = os.environ.get("PYTHON_MCP", str(RAIZ / "servidor-mcp" / ".venv" / "bin" / "python"))
PYTHON_AGENTE = os.environ.get("PYTHON_AGENTE", str(RAIZ / "agente" / ".venv" / "bin" / "python"))

# Qualquer requestState selado pelo servidor tem esta forma.
ESTADO_SELADO = re.compile(r"v1\.[A-Za-z0-9_-]{40,}")
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
TRACEPARENT = f"00-{TRACE_ID}-00f067aa0ba902b7-01"


def porta_livre() -> int:
    with socket.socket() as livre:
        livre.bind(("127.0.0.1", 0))
        return livre.getsockname()[1]


def ler(url: str, corpo: dict | None = None, cabecalhos: dict | None = None) -> tuple[int, str]:
    dados = None if corpo is None else json.dumps(corpo).encode()
    request = urllib.request.Request(url, dados, {"Content-Type": "application/json", **(cabecalhos or {})})
    try:
        with urllib.request.urlopen(request, timeout=30) as resposta:
            return resposta.status, resposta.read().decode()
    except urllib.error.HTTPError as erro:
        with erro:
            return erro.code, erro.read().decode()


def exemplo(nome: str) -> dict:
    return json.loads((WIRE / nome).read_text(encoding="utf-8"))["request"]


def pedido(sala: str, hora: int, responsavel: str = "Marty") -> str:
    inicio, fim = (f"2026-11-03T{h:02d}:00:00-03:00" for h in (hora, hora + 1))
    return f"reservar sala={sala} inicio={inicio} fim={fim} responsavel={responsavel}"


class Processo:
    def __init__(self, python: str, script: Path, porta: int, ambiente: dict[str, str]) -> None:
        self._comando = [python, str(script)]
        self._porta = porta
        self._ambiente = {**os.environ, **ambiente}
        self._stderr = tempfile.TemporaryFile("w+")
        self._processo: subprocess.Popen | None = None

    def subir(self) -> None:
        self._processo = subprocess.Popen(self._comando, env=self._ambiente, stderr=self._stderr)
        limite = time.monotonic() + 20
        while time.monotonic() < limite and self._processo.poll() is None:
            try:
                socket.create_connection(("127.0.0.1", self._porta), timeout=1).close()
                return
            except OSError:
                time.sleep(0.05)
        raise AssertionError(f"nao subiu: {self._comando}\n{self.log()}")

    def derrubar(self) -> None:
        if self._processo is not None:
            self._processo.terminate()
            self._processo.wait()
            self._processo = None

    def fechar(self) -> None:
        self.derrubar()
        self._stderr.close()

    def log(self) -> str:
        self._stderr.seek(0)
        return self._stderr.read()


class Fluxo(unittest.TestCase):
    def setUp(self) -> None:
        porta_mcp, porta_agente = porta_livre(), porta_livre()
        self.url_mcp = f"http://127.0.0.1:{porta_mcp}"
        self.url_agente = f"http://127.0.0.1:{porta_agente}"
        self.mcp = Processo(
            PYTHON_MCP,
            RAIZ / "servidor-mcp" / "servidor.py",
            porta_mcp,
            {"MCP_PORTA": str(porta_mcp), "REQUEST_STATE_SECRET": secrets.token_hex(32)},
        )
        self.agente = Processo(
            PYTHON_AGENTE,
            RAIZ / "agente" / "agente.py",
            porta_agente,
            {"AGENTE_PORTA": str(porta_agente), "MCP_URL": f"{self.url_mcp}/mcp"},
        )
        self.respostas_a2a: list[str] = []
        for processo in (self.mcp, self.agente):
            self.addCleanup(processo.fechar)
            processo.subir()

    def tearDown(self) -> None:
        """Em todo cenário: nada do requestState sai do agente, nem pelo log."""
        saidas = [*self.respostas_a2a, self.agente.log(), self.mcp.log()]
        for saida in saidas:
            self.assertNotRegex(saida, ESTADO_SELADO)
            self.assertNotIn("Traceback", saida)

    def a2a(self, metodo: str, params: dict) -> dict:
        corpo = {"jsonrpc": "2.0", "id": 1, "method": metodo, "params": params}
        _, texto = ler(f"{self.url_agente}/a2a", corpo, {"traceparent": TRACEPARENT})
        self.respostas_a2a.append(texto)
        return json.loads(texto)

    def enviar(self, texto: str, tarefa: dict | None = None) -> dict:
        mensagem = {"messageId": secrets.token_hex(4), "role": "ROLE_USER", "parts": [{"text": texto}]}
        if tarefa is not None:
            mensagem["taskId"] = tarefa["id"]
        return self.a2a("SendMessage", {"message": mensagem})["result"]["task"]

    def assert_tarefa(self, tarefa: dict, estado: str, texto: str | None = None) -> None:
        self.assertEqual(tarefa["status"]["state"], f"TASK_STATE_{estado}", tarefa["status"])
        if texto is not None:
            self.assertEqual(tarefa["status"]["message"]["parts"], [{"text": texto}])

    def assert_reserva(self, tarefa: dict, sala: str) -> dict:
        self.assert_tarefa(tarefa, "COMPLETED")
        reserva = json.loads(tarefa["artifacts"][0]["parts"][0]["text"])
        self.assertEqual((reserva["sala"], reserva["politica"]), (sala, "2026-11-01"))
        return reserva

    def requests_no_mcp(self) -> list[dict]:
        return [
            {nome: json.loads(valor) for nome, valor in re.findall(r"(\w+)=(.+?)(?= \w+=|$)", linha)}
            for linha in self.mcp.log().splitlines()
            if linha.startswith("[mcp] metodo=")
        ]

    def test_passos_4_a_6_validador_e_log(self) -> None:
        validador = subprocess.run(
            [sys.executable, "-B", str(RAIZ / "validador" / "validar.py"), "--agente", self.url_agente, "--mcp", self.url_mcp],
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(validador.returncode, 0, validador.stdout)
        trace_id = validador.stdout.splitlines()[0].rpartition(" ")[2]

        # O validador usa ids de texto e o agente, inteiros: dá para separar os dois no log.
        do_agente = [request for request in self.requests_no_mcp() if isinstance(request["id"], int)]
        metodos = [request["metodo"] for request in do_agente]
        self.assertLess(metodos.index("tools/list"), metodos.index("tools/call"))
        self.assertEqual(len({request["id"] for request in do_agente}), len(do_agente))
        self.assertTrue(any(request["retry"] for request in do_agente))
        for request in do_agente:
            self.assertEqual(request["capabilities"], {"elicitation": {"form": {}}})
        rastreados = [r for r in do_agente if r["traceparent"] and r["traceparent"].split("-")[1] == trace_id]
        self.assertEqual({r["metodo"] for r in rastreados}, {"tools/list", "resources/read", "tools/call"})

    def test_passos_7_a_10_pausa_escolha_recusa_e_erro(self) -> None:
        corpo = exemplo("08-a2a-send-message.json")["body"]
        pausada = self.a2a("SendMessage", corpo["params"])["result"]["task"]
        self.assert_tarefa(pausada, "INPUT_REQUIRED", "alternativas: sala-fusca, sala-mirante")
        self.enviar("escolha=sala-mirante", pausada)
        concluida = self.a2a("GetTask", {"id": pausada["id"]})["result"]["task"]
        self.assert_reserva(concluida, "sala-mirante")

        # Com a Mirante reservada, resta uma alternativa só.
        segunda = self.a2a("SendMessage", corpo["params"])["result"]["task"]
        self.assert_tarefa(segunda, "INPUT_REQUIRED", "alternativas: sala-fusca")
        self.assert_tarefa(self.enviar("escolha=recusar", segunda), "CANCELED")

        falha = self.enviar(pedido("sala-inexistente", 14))
        self.assert_tarefa(falha, "FAILED", "Sala inexistente: sala-inexistente")
        self.assertEqual(falha["history"][-1], falha["status"]["message"])

        for request in self.requests_no_mcp():
            self.assertEqual(request["traceparent"].split("-")[1], TRACE_ID)

    def test_passos_11_a_13_direto_no_servidor_mcp(self) -> None:
        def chamar(request: dict) -> tuple[int, dict]:
            status, texto = ler(f"{self.url_mcp}/mcp", request["body"], request["headers"])
            return status, json.loads(texto)

        _, conflito = chamar(exemplo("03-tools-call-conflito-input-required.json"))
        (chave,) = conflito["result"]["inputRequests"]
        estado = conflito["result"]["requestState"]
        retry = exemplo("04-tools-call-retry.json")
        params = retry["body"]["params"]
        params["inputResponses"] = {chave: {"action": "accept", "content": {"sala": "sala-fusca"}}}

        meio = len(estado) // 2
        params["requestState"] = estado[:meio] + ("A" if estado[meio] != "A" else "B") + estado[meio + 1 :]
        self.assertEqual(chamar(retry)[1]["error"]["code"], -32602)

        self.mcp.derrubar()
        self.mcp.subir()
        params["requestState"] = estado
        resultado = chamar(retry)[1]["result"]
        self.assertEqual((resultado["resultType"], resultado["structuredContent"]["sala"]), ("complete", "sala-fusca"))

        status, recusa = chamar(exemplo("06-erro-32021-sem-elicitation.json"))
        self.assertEqual((status, recusa["error"]["code"]), (400, -32021))
        self.assertIn("requiredCapabilities", recusa["error"]["data"])

    def test_task_pausada_sobrevive_ao_reinicio_do_servidor_mcp(self) -> None:
        # A reserva que causa o conflito some no reinício, e a escolha continua valendo.
        self.enviar(pedido("sala-porao", 9, "Ocupante"))
        pausada = self.enviar(pedido("sala-porao", 9))
        self.assert_tarefa(pausada, "INPUT_REQUIRED", "alternativas: sala-fusca, sala-garagem, sala-mirante")
        self.mcp.derrubar()
        self.mcp.subir()
        self.assert_reserva(self.enviar("escolha=sala-garagem", pausada), "sala-garagem")

    def test_duas_tasks_disputam_a_mesma_sala(self) -> None:
        marty = self.enviar(pedido("sala-garagem", 14, "Marty"))
        doc = self.enviar(pedido("sala-garagem", 14, "Doc"))
        self.assertEqual(self.assert_reserva(self.enviar("escolha=sala-fusca", marty), "sala-fusca")["responsavel"], "Marty")
        doc = self.enviar("escolha=sala-fusca", doc)
        self.assert_tarefa(doc, "INPUT_REQUIRED", "alternativas: sala-mirante")
        self.assertEqual(self.assert_reserva(self.enviar("escolha=sala-mirante", doc), "sala-mirante")["responsavel"], "Doc")

    def test_servidor_mcp_fora_do_ar(self) -> None:
        self.mcp.derrubar()
        self.assert_tarefa(self.enviar(pedido("sala-porao", 9)), "FAILED", "servidor MCP indisponivel")
        self.mcp.subir()
        self.assert_reserva(self.enviar(pedido("sala-porao", 9)), "sala-porao")

    def test_agent_card(self) -> None:
        status, texto = ler(f"{self.url_agente}/.well-known/agent-card.json")
        self.respostas_a2a.append(texto)
        card = json.loads(texto)
        esperado = json.loads((WIRE / "07-a2a-agent-card.json").read_text(encoding="utf-8"))["response"]["body"]
        self.assertEqual(status, 200)
        self.assertTrue(card["supportedInterfaces"][0].pop("url").endswith("/a2a"))
        esperado["supportedInterfaces"][0].pop("url")
        self.assertEqual(card, esperado)


if __name__ == "__main__":
    unittest.main()
