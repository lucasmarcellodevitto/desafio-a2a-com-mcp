"""Testes do host MCP contra o servidor real, em outro processo.

Rode nesta pasta com: uv run python -m unittest
"""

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
from pathlib import Path

import rastro
from cliente_mcp import Conclusao, ErroDaTool, FalhaMcp, Pausa, Resposta, _ler_pausa, conectar
from mcp_types import InputRequiredResult

SERVIDOR = Path(__file__).resolve().parent.parent / "servidor-mcp" / "servidor.py"
TRACE_ID = "4bf92f3577b34da6a3ce929d0e0e4736"
TRACEPARENT = f"00-{TRACE_ID}-00f067aa0ba902b7-01"


def pedido(sala: str = "sala-garagem", hora: int = 14) -> dict[str, str]:
    dia = "2026-11-03T"
    return {
        "sala": sala,
        "inicio": f"{dia}{hora:02d}:00:00-03:00",
        "fim": f"{dia}{hora + 1:02d}:00:00-03:00",
        "responsavel": "Marty",
    }


class TestClienteMcp(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        with socket.socket() as livre:
            livre.bind(("127.0.0.1", 0))
            self.porta = livre.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.porta}/mcp"
        self.segredo = secrets.token_hex(32)
        self.stderr = tempfile.TemporaryFile("w+")
        self.addCleanup(self.stderr.close)
        self.processo: subprocess.Popen | None = None
        self.addCleanup(self.derrubar)

    def subir(self) -> None:
        ambiente = {**os.environ, "REQUEST_STATE_SECRET": self.segredo, "MCP_PORTA": str(self.porta)}
        self.processo = subprocess.Popen([sys.executable, str(SERVIDOR)], env=ambiente, stderr=self.stderr)
        limite = time.monotonic() + 20
        while time.monotonic() < limite:
            try:
                socket.create_connection(("127.0.0.1", self.porta), timeout=1).close()
                return
            except OSError:
                time.sleep(0.05)
        self.fail("o servidor nao subiu")

    def derrubar(self) -> None:
        if self.processo is not None:
            self.processo.terminate()
            self.processo.wait()
            self.processo = None

    def requests(self) -> list[dict]:
        """As linhas de request do stderr do servidor, na ordem de chegada."""
        self.stderr.seek(0)
        return [
            {nome: json.loads(valor) for nome, valor in re.findall(r"(\w+)=(.+?)(?= \w+=|$)", linha.strip())}
            for linha in self.stderr
            if linha.startswith("[mcp] metodo=")
        ]

    async def test_ciclo_completo_e_o_que_o_servidor_registra(self) -> None:
        self.subir()
        async with conectar(self.url) as cliente:
            self.assertIn("reservar_sala", await cliente.descobrir_tools(TRACEPARENT))
            self.assertEqual(await cliente.versao_da_politica(TRACEPARENT), "2026-11-01")
            pausa = await cliente.reservar(pedido(), TRACEPARENT)
            assert isinstance(pausa, Pausa)
            self.assertEqual(pausa.opcoes, ["sala-fusca", "sala-mirante"])
            self.assertNotIn(pausa.request_state, repr(pausa))
            fim = await cliente.reservar(pedido(), TRACEPARENT, Resposta(pausa, "sala-mirante"))
            assert isinstance(fim, Conclusao)
            self.assertEqual((fim.dados["reservado"], fim.dados["sala"]), (True, "sala-mirante"))

        requests = self.requests()
        self.assertEqual(
            [request["metodo"] for request in requests], ["tools/list", "resources/read", "tools/call", "tools/call"]
        )
        self.assertEqual([request["retry"] for request in requests], [False, False, False, True])
        self.assertEqual(len({request["id"] for request in requests}), 4)
        self.assertEqual({request["traceparent"].split("-")[1] for request in requests}, {TRACE_ID})
        self.assertEqual(len({request["traceparent"].split("-")[2] for request in requests}), 4)
        for request in requests:
            self.assertEqual(request["capabilities"], {"elicitation": {"form": {}}})

    async def test_recusa_e_erro_da_tool(self) -> None:
        self.subir()
        async with conectar(self.url) as cliente:
            pausa = await cliente.reservar(pedido(), None)
            assert isinstance(pausa, Pausa)
            recusa = await cliente.reservar(pedido(), None, Resposta(pausa, None))
            assert isinstance(recusa, Conclusao)
            self.assertFalse(recusa.dados["reservado"])
            self.assertEqual(
                await cliente.reservar(pedido("sala-delorean"), None), ErroDaTool("Sala inexistente: sala-delorean")
            )

    async def test_servidor_fora_do_ar_e_depois_de_volta(self) -> None:
        async with conectar(self.url) as cliente:
            with self.assertRaisesRegex(FalhaMcp, "indisponivel"):
                await cliente.descobrir_tools(None)
            self.subir()
            self.assertIn("reservar_sala", await cliente.descobrir_tools(None))
            pausa = await cliente.reservar(pedido(), None)
            assert isinstance(pausa, Pausa)
            self.derrubar()
            with self.assertRaises(FalhaMcp):
                await cliente.reservar(pedido(), None, Resposta(pausa, "sala-fusca"))
            self.subir()
            fim = await cliente.reservar(pedido(), None, Resposta(pausa, "sala-fusca"))
            assert isinstance(fim, Conclusao)
            self.assertEqual(fim.dados["sala"], "sala-fusca")

    async def test_estado_recusado_pelo_servidor(self) -> None:
        self.subir()
        async with conectar(self.url) as cliente:
            falso = Pausa("escolha_de_sala", "sala", ["sala-fusca"], "v1.adulterado")
            with self.assertRaisesRegex(FalhaMcp, "requestState"):
                await cliente.reservar(pedido(), None, Resposta(falso, "sala-fusca"))


class TestLeituraDaPausa(unittest.TestCase):
    def pausa(self, schema: dict) -> Pausa:
        params = {"mode": "form", "message": "?", "requestedSchema": {"type": "object", "properties": {"sala": schema}}}
        corpo = {
            "resultType": "input_required",
            "inputRequests": {"outra:chave": {"method": "elicitation/create", "params": params}},
            "requestState": "opaco",
        }
        return _ler_pausa(InputRequiredResult.model_validate(corpo))

    def test_enum_e_const(self) -> None:
        self.assertEqual(self.pausa({"type": "string", "enum": ["b", "a"]}).opcoes, ["b", "a"])
        self.assertEqual(self.pausa({"type": "string", "const": "a"}).opcoes, ["a"])
        self.assertEqual(self.pausa({"type": "string", "const": "a"}).chave, "outra:chave")

    def test_pergunta_sem_alternativas(self) -> None:
        with self.assertRaises(FalhaMcp):
            self.pausa({"type": "string"})


class TestRastro(unittest.TestCase):
    def test_deriva_com_o_mesmo_trace_id(self) -> None:
        derivado = rastro.derivar(TRACEPARENT)
        self.assertEqual(derivado.split("-")[1], TRACE_ID)
        self.assertNotEqual(derivado, TRACEPARENT)
        self.assertEqual(rastro.aceitar(derivado), derivado)

    def test_ignora_header_ausente_ou_invalido(self) -> None:
        for header in (None, "", "banana", f"00-{'0' * 32}-00f067aa0ba902b7-01", TRACEPARENT + "-x"):
            with self.subTest(header):
                self.assertIsNone(rastro.aceitar(header))


if __name__ == "__main__":
    unittest.main()
