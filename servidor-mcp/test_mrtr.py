"""Testes do ciclo de MRTR por HTTP, com o servidor em um processo real.

Rode nesta pasta com: uv run python -m unittest
"""

import json
import os
import secrets
import socket
import subprocess
import sys
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from mcp.server.request_state import AESGCMRequestStateCodec

PASTA = Path(__file__).resolve().parent
COM_FORM = {"elicitation": {"form": {}}}


def h(hora: str) -> str:
    return f"2026-11-03T{hora}:00-03:00"


def pedido(sala: str, inicio: str, fim: str, responsavel: str = "Marty") -> dict:
    return {"sala": sala, "inicio": h(inicio), "fim": h(fim), "responsavel": responsavel}


GARAGEM = pedido("sala-garagem", "14:00", "15:00")


class TestMrtr(unittest.TestCase):
    def setUp(self) -> None:
        with socket.socket() as livre:
            livre.bind(("127.0.0.1", 0))
            self.porta = livre.getsockname()[1]
        self.segredo = secrets.token_hex(32)
        self.subir()
        self.addCleanup(self.derrubar)

    def subir(self) -> None:
        ambiente = {**os.environ, "REQUEST_STATE_SECRET": self.segredo, "MCP_PORTA": str(self.porta)}
        self.processo = subprocess.Popen(
            [sys.executable, str(PASTA / "servidor.py")], env=ambiente, stderr=subprocess.DEVNULL
        )
        limite = time.monotonic() + 20
        while time.monotonic() < limite:
            try:
                socket.create_connection(("127.0.0.1", self.porta), timeout=1).close()
                return
            except OSError:
                time.sleep(0.05)
        self.fail("o servidor nao subiu")

    def derrubar(self) -> None:
        self.processo.terminate()
        self.processo.wait()

    def reiniciar(self) -> None:
        self.derrubar()
        self.subir()

    def chamar(self, argumentos: dict, capabilities: dict = COM_FORM, **extras: object) -> tuple[int, dict]:
        meta = {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": capabilities,
        }
        params = {"name": "reservar_sala", "arguments": argumentos, "_meta": meta, **extras}
        corpo = {"jsonrpc": "2.0", "id": secrets.token_hex(4), "method": "tools/call", "params": params}
        cabecalhos = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": "2026-07-28",
            "Mcp-Method": "tools/call",
            "Mcp-Name": "reservar_sala",
        }
        url = f"http://127.0.0.1:{self.porta}/mcp"
        request = urllib.request.Request(url, json.dumps(corpo).encode(), cabecalhos)
        try:
            with urllib.request.urlopen(request, timeout=10) as resposta:
                return resposta.status, json.load(resposta)
        except urllib.error.HTTPError as erro:
            with erro:
                return erro.code, json.load(erro)

    def pausar(self, argumentos: dict) -> tuple[str, list[str], str]:
        """Provoca o conflito e devolve a chave, as alternativas e o requestState."""
        return self.ler_pausa(self.chamar(argumentos)[1])

    def ler_pausa(self, resposta: dict) -> tuple[str, list[str], str]:
        resultado = resposta["result"]
        self.assertEqual(resultado["resultType"], "input_required")
        ((chave, pergunta),) = resultado["inputRequests"].items()
        self.assertEqual((pergunta["method"], pergunta["params"]["mode"]), ("elicitation/create", "form"))
        return chave, pergunta["params"]["requestedSchema"]["properties"]["sala"]["enum"], resultado["requestState"]

    def retomar(self, argumentos: dict, chave: str, estado: str, action: str = "accept", sala: str = "") -> dict:
        resposta: dict = {"action": action}
        if action == "accept":
            resposta["content"] = {"sala": sala}
        return self.chamar(argumentos, inputResponses={chave: resposta}, requestState=estado)[1]

    def assert_reservou(self, resposta: dict, sala: str, responsavel: str = "Marty") -> None:
        dados = resposta["result"]["structuredContent"]
        self.assertEqual((dados["reservado"], dados["sala"], dados["responsavel"]), (True, sala, responsavel))

    def test_retry_depois_de_reiniciar(self) -> None:
        chave, alternativas, estado = self.pausar(GARAGEM)
        self.assertEqual(alternativas, ["sala-fusca", "sala-mirante"])
        self.reiniciar()
        self.assert_reservou(self.retomar(GARAGEM, chave, estado, sala="sala-fusca"), "sala-fusca")

    def test_escolha_vale_mesmo_se_o_conflito_sumiu_no_reinicio(self) -> None:
        porao = pedido("sala-porao", "09:00", "10:00")
        self.chamar({**porao, "responsavel": "Ocupante"})
        chave, _, estado = self.pausar(porao)
        self.reiniciar()
        self.assert_reservou(self.retomar(porao, chave, estado, sala="sala-garagem"), "sala-garagem")

    def test_estado_adulterado_ou_de_outra_chave(self) -> None:
        chave, _, estado = self.pausar(GARAGEM)
        for posicao in range(0, len(estado), 25):
            trocado = "A" if estado[posicao] != "A" else "B"
            adulterado = estado[:posicao] + trocado + estado[posicao + 1 :]
            with self.subTest(posicao=posicao):
                resposta = self.retomar(GARAGEM, chave, adulterado, sala="sala-fusca")
                self.assertEqual(resposta["error"]["code"], -32602)
        self.segredo = secrets.token_hex(32)
        self.reiniciar()
        self.assertEqual(self.retomar(GARAGEM, chave, estado, sala="sala-fusca")["error"]["code"], -32602)

    def test_validade_de_15_minutos(self) -> None:
        chave, _, estado = self.pausar(GARAGEM)
        codec = AESGCMRequestStateCodec([self.segredo])
        envelope = json.loads(codec.unseal(estado))
        self.assertAlmostEqual(envelope["exp"] - envelope["iat"], 15 * 60, places=3)
        envelope["exp"] = time.time() - 1
        vencido = codec.seal(json.dumps(envelope).encode())
        self.assertEqual(self.retomar(GARAGEM, chave, vencido, sala="sala-fusca")["error"]["code"], -32602)

    def test_argumentos_trocados_no_retry(self) -> None:
        chave, _, estado = self.pausar(GARAGEM)
        resposta = self.retomar({**GARAGEM, "responsavel": "Biff"}, chave, estado, sala="sala-fusca")
        self.assertEqual(resposta["error"]["code"], -32602)

    def test_recusa_e_cancelamento(self) -> None:
        chave, _, estado = self.pausar(GARAGEM)
        for action in ("decline", "cancel"):
            with self.subTest(action):
                resultado = self.retomar(GARAGEM, chave, estado, action)["result"]
                self.assertEqual(resultado["resultType"], "complete")
                self.assertFalse(resultado.get("isError"))
                self.assertFalse(resultado["structuredContent"]["reservado"])
                self.assertTrue(resultado["structuredContent"]["motivo"])

    def test_sala_nao_oferecida_repete_a_pergunta(self) -> None:
        chave, alternativas, estado = self.pausar(GARAGEM)
        for sala in ("sala-aquario", "sala-garagem", "sala-delorean"):
            with self.subTest(sala):
                self.assertEqual(self.ler_pausa(self.retomar(GARAGEM, chave, estado, sala=sala))[1], alternativas)

    def test_retry_sem_a_resposta_repete_a_pergunta(self) -> None:
        _, alternativas, estado = self.pausar(GARAGEM)
        self.assertEqual(self.ler_pausa(self.chamar(GARAGEM, requestState=estado)[1])[1], alternativas)

    def test_sala_ocupada_durante_a_pausa(self) -> None:
        doc = {**GARAGEM, "responsavel": "Doc"}
        primeira, segunda = self.pausar(GARAGEM), self.pausar(doc)
        self.assert_reservou(self.retomar(GARAGEM, primeira[0], primeira[2], sala="sala-fusca"), "sala-fusca")
        chave, alternativas, estado = self.ler_pausa(self.retomar(doc, segunda[0], segunda[2], sala="sala-fusca"))
        self.assertEqual(alternativas, ["sala-mirante"])
        self.assert_reservou(self.retomar(doc, chave, estado, sala="sala-mirante"), "sala-mirante", "Doc")

    def test_estado_usado_duas_vezes_nao_duplica_a_reserva(self) -> None:
        chave, _, estado = self.pausar(GARAGEM)
        self.assert_reservou(self.retomar(GARAGEM, chave, estado, sala="sala-fusca"), "sala-fusca")
        self.ler_pausa(self.retomar(GARAGEM, chave, estado, sala="sala-fusca"))

    def test_sem_elicitation_em_form_mode(self) -> None:
        for capabilities in ({}, {"elicitation": {}}, {"elicitation": {"url": {}}}):
            with self.subTest(capabilities):
                status, resposta = self.chamar(GARAGEM, capabilities)
                self.assertEqual((status, resposta["error"]["code"]), (400, -32021))
                self.assertEqual(resposta["error"]["data"], {"requiredCapabilities": COM_FORM})

    def test_sem_alternativa_nao_depende_de_elicitation(self) -> None:
        mirante = pedido("sala-mirante", "11:00", "12:00")
        self.chamar(mirante)
        for capabilities in (COM_FORM, {}):
            with self.subTest(capabilities):
                resultado = self.chamar(mirante, capabilities)[1]["result"]
                self.assertTrue(resultado["isError"])
                self.assertEqual(resultado["content"][0]["text"], "Sem alternativas disponiveis no intervalo")


if __name__ == "__main__":
    unittest.main()
