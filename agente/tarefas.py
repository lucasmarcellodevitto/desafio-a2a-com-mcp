"""A Task do A2A: identidade, estado, histórico e produto. Tudo em memória."""

from __future__ import annotations

import sys
from dataclasses import dataclass, field
from enum import Enum
from typing import Any
from uuid import uuid4


class Estado(str, Enum):
    SUBMITTED = "TASK_STATE_SUBMITTED"
    WORKING = "TASK_STATE_WORKING"
    INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
    COMPLETED = "TASK_STATE_COMPLETED"
    CANCELED = "TASK_STATE_CANCELED"
    FAILED = "TASK_STATE_FAILED"


# Estado sem saída é terminal.
TRANSICOES: dict[Estado, set[Estado]] = {
    Estado.SUBMITTED: {Estado.WORKING},
    Estado.WORKING: {Estado.INPUT_REQUIRED, Estado.COMPLETED, Estado.CANCELED, Estado.FAILED},
    # Uma resposta inválida mantém a Task pausada e repete a pergunta.
    Estado.INPUT_REQUIRED: {Estado.INPUT_REQUIRED, Estado.WORKING},
    Estado.COMPLETED: set(),
    Estado.CANCELED: set(),
    Estado.FAILED: set(),
}


class TransicaoInvalida(Exception):
    pass


def novo_id(prefixo: str) -> str:
    return f"{prefixo}-{uuid4().hex}"


@dataclass
class Tarefa:
    id: str = field(default_factory=lambda: novo_id("task"))
    context_id: str = field(default_factory=lambda: novo_id("ctx"))
    estado: Estado = Estado.SUBMITTED
    mensagem: dict[str, Any] | None = None
    historico: list[dict[str, Any]] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)

    @property
    def terminal(self) -> bool:
        return not TRANSICOES[self.estado]

    def mudar(self, estado: Estado, texto: str | None = None) -> None:
        """Muda de estado. O texto vira a mensagem do estado e entra no histórico."""
        if estado not in TRANSICOES[self.estado]:
            raise TransicaoInvalida(f"{self.estado.value} nao pode ir para {estado.value}")
        self.estado = estado
        self.mensagem = None
        if texto is not None:
            self.mensagem = {
                "messageId": novo_id("msg"),
                "role": "ROLE_AGENT",
                "parts": [{"text": texto}],
                "taskId": self.id,
                "contextId": self.context_id,
            }
            self.historico.append(self.mensagem)
        self.registrar()

    def registrar(self) -> None:
        print(f"[a2a] task={self.id} estado={self.estado.value}", file=sys.stderr, flush=True)

    def para_json(self) -> dict[str, Any]:
        """A visão pública da Task. Só entra aqui o que o cliente A2A pode ver."""
        status: dict[str, Any] = {"state": self.estado.value}
        if self.mensagem is not None:
            status["message"] = self.mensagem
        return {
            "id": self.id,
            "contextId": self.context_id,
            "status": status,
            "history": self.historico,
            "artifacts": self.artifacts,
        }
