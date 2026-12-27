"""Domínio das salas: dados carregados de dados/ na subida do processo."""

from __future__ import annotations

import json
from pathlib import Path


class Salas:
    def __init__(self, pasta: Path) -> None:
        self.salas: list[dict] = json.loads((pasta / "salas.json").read_text(encoding="utf-8"))
        self.politica: str = (pasta / "politica-de-uso.md").read_bytes().decode("utf-8")
