"""Domínio das salas: dados, política de uso e conflitos de horário."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path

SAO_PAULO = timezone(timedelta(hours=-3))
ABERTURA = time(8)
FECHAMENTO = time(20)
DURACAO_MAXIMA = timedelta(hours=2)
MAXIMO_DE_ALTERNATIVAS = 3


class RegraViolada(Exception):
    """Pedido recusado pelo domínio. A mensagem vai para o cliente sem alteração."""


@dataclass(frozen=True)
class Reserva:
    id: str
    sala: str
    inicio: str
    fim: str
    responsavel: str


def ler_horario(texto: str) -> datetime:
    """Converte ISO 8601 para o horário de São Paulo. Sem fuso, assume São Paulo."""
    try:
        # O fromisoformat do Python 3.10 ainda não aceita o sufixo Z.
        horario = datetime.fromisoformat(texto[:-1] + "+00:00" if texto.endswith(("Z", "z")) else texto)
        if horario.tzinfo is None:
            return horario.replace(tzinfo=SAO_PAULO)
        return horario.astimezone(SAO_PAULO)
    except (ValueError, OverflowError):
        raise RegraViolada(f"Data invalida: {texto} (use ISO 8601, como 2026-11-03T14:00:00-03:00)") from None


class Salas:
    def __init__(self, pasta: Path) -> None:
        self.salas: list[dict] = json.loads((pasta / "salas.json").read_text(encoding="utf-8"))
        self.politica: str = (pasta / "politica-de-uso.md").read_bytes().decode("utf-8")
        self.versao_da_politica = self.politica.splitlines()[0].removeprefix("versao:").strip()
        self.reservas = [
            Reserva(**reserva) for reserva in json.loads((pasta / "reservas.json").read_text(encoding="utf-8"))
        ]

    def validar(self, sala: str, inicio: str, fim: str) -> None:
        """Aplica a política de uso. Consulta e reserva passam por aqui."""
        if all(existente["id"] != sala for existente in self.salas):
            raise RegraViolada(f"Sala inexistente: {sala}")
        comeco, termino = ler_horario(inicio), ler_horario(fim)
        if termino <= comeco:
            raise RegraViolada("Intervalo invalido: fim deve ser posterior a inicio")
        if not all(ABERTURA <= horario.time() <= FECHAMENTO for horario in (comeco, termino)):
            raise RegraViolada("Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00")
        if termino - comeco > DURACAO_MAXIMA:
            raise RegraViolada("Duracao acima do limite: a politica permite no maximo 2 horas")

    def conflitos(self, sala: str, inicio: str, fim: str) -> list[Reserva]:
        """Reservas da sala que se sobrepõem ao intervalo. Encostar não é sobrepor."""
        comeco, termino = ler_horario(inicio), ler_horario(fim)
        return [
            reserva
            for reserva in self.reservas
            if reserva.sala == sala and ler_horario(reserva.inicio) < termino and comeco < ler_horario(reserva.fim)
        ]

    def alternativas(self, sala: str, inicio: str, fim: str) -> list[str]:
        """Outras salas livres no intervalo que comportam o mesmo público, da menor para a maior."""
        capacidade = next(existente["capacidade"] for existente in self.salas if existente["id"] == sala)
        candidatas = sorted(
            (outra["capacidade"], outra["id"])
            for outra in self.salas
            if outra["id"] != sala
            and outra["capacidade"] >= capacidade
            and not self.conflitos(outra["id"], inicio, fim)
        )
        return [id_da_sala for _, id_da_sala in candidatas[:MAXIMO_DE_ALTERNATIVAS]]

    def reservar(self, sala: str, inicio: str, fim: str, responsavel: str) -> Reserva:
        """Grava a reserva em memória. Quem chama já validou o pedido e os conflitos."""
        ultimo = max((int(reserva.id.removeprefix("res-")) for reserva in self.reservas), default=0)
        reserva = Reserva(f"res-{ultimo + 1:04d}", sala, inicio, fim, responsavel)
        self.reservas.append(reserva)
        return reserva
