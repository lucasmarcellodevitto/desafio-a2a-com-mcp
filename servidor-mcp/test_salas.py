"""Testes das regras de domínio. Rode nesta pasta com: uv run python -m unittest"""

import unittest
from pathlib import Path

from salas import RegraViolada, Salas

DADOS = Path(__file__).resolve().parent.parent / "dados"
INTERVALO = "Intervalo invalido: fim deve ser posterior a inicio"
JANELA = "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"
DURACAO = "Duracao acima do limite: a politica permite no maximo 2 horas"


def h(hora: str, dia: str = "2026-11-03") -> str:
    return f"{dia}T{hora}:00-03:00"


class TestValidar(unittest.TestCase):
    def setUp(self) -> None:
        self.salas = Salas(DADOS)

    def recusa(self, mensagem: str, inicio: str, fim: str, sala: str = "sala-aquario") -> None:
        with self.assertRaises(RegraViolada) as erro:
            self.salas.validar(sala, inicio, fim)
        self.assertEqual(str(erro.exception), mensagem)

    def test_sala_inexistente_vem_antes_das_outras_regras(self) -> None:
        self.recusa("Sala inexistente: sala-delorean", h("10:00"), h("09:00"), "sala-delorean")

    def test_intervalo_invertido_ou_vazio(self) -> None:
        self.recusa(INTERVALO, h("10:00"), h("09:00"))
        self.recusa(INTERVALO, h("10:00"), h("10:00"))

    def test_fora_da_janela(self) -> None:
        self.recusa(JANELA, h("07:59"), h("09:00"))
        self.recusa(JANELA, h("19:00"), h("20:01"))
        self.recusa(JANELA, h("19:30"), h("00:30", "2026-11-04"))

    def test_duracao_acima_do_limite(self) -> None:
        self.recusa(DURACAO, h("09:00"), h("11:01"))
        self.recusa(DURACAO, h("09:00"), h("10:00", "2026-11-04"))

    def test_limites_sao_inclusivos(self) -> None:
        self.salas.validar("sala-aquario", h("08:00"), h("10:00"))
        self.salas.validar("sala-aquario", h("18:00"), h("20:00"))

    def test_data_no_passado_e_permitida(self) -> None:
        self.salas.validar("sala-aquario", h("09:00", "1985-10-26"), h("10:00", "1985-10-26"))

    def test_janela_vale_no_horario_de_sao_paulo(self) -> None:
        self.salas.validar("sala-aquario", "2026-11-03T22:00:00Z", "2026-11-03T23:00:00Z")
        self.recusa(JANELA, "2026-11-03T09:00:00Z", "2026-11-03T10:00:00Z")

    def test_data_invalida(self) -> None:
        for texto in ("banana", "", "2026-13-01T09:00:00-03:00", "0001-01-01T00:00:00+14:00"):
            with self.subTest(texto), self.assertRaisesRegex(RegraViolada, "^Data invalida: "):
                self.salas.validar("sala-aquario", texto, h("10:00"))


class TestConflitos(unittest.TestCase):
    def setUp(self) -> None:
        self.salas = Salas(DADOS)

    def ids(self, sala: str, inicio: str, fim: str) -> list[str]:
        return [reserva.id for reserva in self.salas.conflitos(sala, inicio, fim)]

    def test_sobreposicao(self) -> None:
        for inicio, fim in (("14:00", "15:00"), ("14:30", "15:30"), ("13:30", "14:30"), ("13:30", "15:30"), ("14:15", "14:45")):
            with self.subTest(inicio=inicio, fim=fim):
                self.assertEqual(self.ids("sala-garagem", h(inicio), h(fim)), ["res-0001"])

    def test_encostar_nao_e_conflito(self) -> None:
        self.assertEqual(self.ids("sala-garagem", h("13:00"), h("14:00")), [])
        self.assertEqual(self.ids("sala-garagem", h("15:00"), h("16:00")), [])

    def test_so_olha_a_propria_sala(self) -> None:
        self.assertEqual(self.ids("sala-mirante", h("14:00"), h("15:00")), [])

    def test_conflito_em_outro_fuso(self) -> None:
        self.assertEqual(self.ids("sala-garagem", "2026-11-03T17:00:00Z", "2026-11-03T18:00:00Z"), ["res-0001"])


class TestAlternativas(unittest.TestCase):
    def setUp(self) -> None:
        self.salas = Salas(DADOS)

    def test_capacidade_suficiente_em_ordem_crescente(self) -> None:
        self.assertEqual(self.salas.alternativas("sala-garagem", h("14:00"), h("15:00")), ["sala-fusca", "sala-mirante"])

    def test_no_maximo_tres_com_empate_por_id(self) -> None:
        self.assertEqual(
            self.salas.alternativas("sala-aquario", h("09:00"), h("10:00")), ["sala-porao", "sala-fusca", "sala-garagem"]
        )

    def test_ignora_salas_ocupadas(self) -> None:
        self.assertEqual(self.salas.alternativas("sala-fusca", h("14:00"), h("15:00")), ["sala-mirante"])

    def test_maior_sala_nao_tem_alternativa(self) -> None:
        self.assertEqual(self.salas.alternativas("sala-mirante", h("09:00"), h("10:00")), [])


class TestReservar(unittest.TestCase):
    def test_ids_em_sequencia_e_reserva_visivel_nos_conflitos(self) -> None:
        salas = Salas(DADOS)
        primeira = salas.reservar("sala-aquario", h("09:00"), h("10:00"), "Doc")
        segunda = salas.reservar("sala-porao", h("09:00"), h("10:00"), "Doc")
        self.assertEqual([primeira.id, segunda.id], ["res-0003", "res-0004"])
        self.assertEqual(salas.conflitos("sala-aquario", h("09:30"), h("10:30")), [primeira])

    def test_versao_da_politica(self) -> None:
        self.assertEqual(Salas(DADOS).versao_da_politica, "2026-11-01")


if __name__ == "__main__":
    unittest.main()
