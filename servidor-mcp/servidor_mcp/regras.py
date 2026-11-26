"""Regras de uso das salas: validação do pedido, conflitos, alternativas e reservas.

Domínio puro: sem MCP, sem HTTP e sem relógio. As mensagens de `RegraViolada`
chegam literais ao cliente, então são exatamente as do enunciado.
"""

import json
import threading
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

FUSO_HORARIO = ZoneInfo("America/Sao_Paulo")
ABERTURA = time(8, 0)
FECHAMENTO = time(20, 0)
DURACAO_MAXIMA = timedelta(hours=2)
MAXIMO_ALTERNATIVAS = 3


class RegraViolada(Exception):
    """Erro de execução de uma tool: a mensagem vai literal para o cliente."""


@dataclass(frozen=True)
class Sala:
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


@dataclass(frozen=True)
class Intervalo:
    """Um pedido de horário: os textos recebidos e as datas correspondentes."""

    inicio: str
    fim: str
    inicio_em: datetime
    fim_em: datetime

    @property
    def duracao(self) -> timedelta:
        return self.fim_em - self.inicio_em


@dataclass(frozen=True)
class Reserva:
    id: str
    sala: str
    responsavel: str
    intervalo: Intervalo

    @property
    def inicio(self) -> str:
        return self.intervalo.inicio

    @property
    def fim(self) -> str:
        return self.intervalo.fim


def ler_data(texto: str) -> datetime:
    """Lê uma data ISO 8601 e a traz para o fuso de São Paulo. Sem fuso, vale esse fuso."""
    if texto.endswith(("Z", "z")):
        texto = texto[:-1] + "+00:00"
    try:
        data = datetime.fromisoformat(texto)
        if data.tzinfo is None:
            data = data.replace(tzinfo=FUSO_HORARIO)
        return data.astimezone(FUSO_HORARIO)
    except (ValueError, OverflowError):
        # OverflowError: uma data no fim do calendário não cabe no fuso de São Paulo.
        raise RegraViolada(f"Data invalida: {texto}") from None


def ler_intervalo(inicio: str, fim: str) -> Intervalo:
    inicio_em, fim_em = ler_data(inicio), ler_data(fim)
    if fim_em <= inicio_em:
        raise RegraViolada("Intervalo invalido: fim deve ser posterior a inicio")
    return Intervalo(inicio, fim, inicio_em, fim_em)


def checar_janela(intervalo: Intervalo) -> None:
    inicio, fim = intervalo.inicio_em, intervalo.fim_em
    fora = inicio.date() != fim.date() or inicio.time() < ABERTURA or fim.time() > FECHAMENTO
    if fora:
        raise RegraViolada("Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00")


def checar_duracao(intervalo: Intervalo) -> None:
    if intervalo.duracao > DURACAO_MAXIMA:
        raise RegraViolada("Duracao acima do limite: a politica permite no maximo 2 horas")


def sobrepoe(primeiro: Intervalo, segundo: Intervalo) -> bool:
    """Intervalos fechados no início e abertos no fim: encostados não se sobrepõem."""
    return primeiro.inicio_em < segundo.fim_em and segundo.inicio_em < primeiro.fim_em


def _ler_json(caminho: Path) -> list[dict]:
    with caminho.open(encoding="utf-8") as arquivo:
        return json.load(arquivo)


class Agenda:
    """As salas e as reservas, em memória. Não sobrevive a um restart, e não precisa."""

    def __init__(self, salas: list[Sala], reservas: list[Reserva]) -> None:
        self._salas = {sala.id: sala for sala in salas}
        self._reservas = list(reservas)
        self._trava = threading.Lock()

    @classmethod
    def carregar(cls, pasta: Path) -> "Agenda":
        salas = [Sala(**item) for item in _ler_json(pasta / "salas.json")]
        reservas = [
            Reserva(
                item["id"],
                item["sala"],
                item["responsavel"],
                Intervalo(item["inicio"], item["fim"], ler_data(item["inicio"]), ler_data(item["fim"])),
            )
            for item in _ler_json(pasta / "reservas.json")
        ]
        return cls(salas, reservas)

    def salas(self) -> list[Sala]:
        return list(self._salas.values())

    def reservas(self) -> list[Reserva]:
        return list(self._reservas)

    def consultar(self, sala: str, inicio: str, fim: str) -> tuple[Sala, Intervalo, list[Reserva]]:
        """Valida o pedido e devolve a sala, o intervalo e as reservas que conflitam."""
        try:
            pedida = self._salas[sala]
        except KeyError:
            raise RegraViolada(f"Sala inexistente: {sala}") from None
        intervalo = ler_intervalo(inicio, fim)
        checar_janela(intervalo)
        checar_duracao(intervalo)
        return pedida, intervalo, self.conflitos(sala, intervalo)

    def conflitos(self, sala: str, intervalo: Intervalo) -> list[Reserva]:
        return [
            reserva for reserva in self._reservas if reserva.sala == sala and sobrepoe(reserva.intervalo, intervalo)
        ]

    def alternativas(self, pedida: Sala, intervalo: Intervalo, limite: int | None = MAXIMO_ALTERNATIVAS) -> list[Sala]:
        """Salas livres no intervalo, com capacidade igual ou maior, até `limite` (None traz todas).

        Ordenadas por capacidade crescente e, em empate, por id.
        """
        livres = [
            sala
            for sala in self._salas.values()
            if sala.id != pedida.id and sala.capacidade >= pedida.capacidade and not self.conflitos(sala.id, intervalo)
        ]
        return sorted(livres, key=lambda sala: (sala.capacidade, sala.id))[:limite]

    def reservar(self, sala: str, intervalo: Intervalo, responsavel: str) -> Reserva:
        """Cria a reserva, se a sala existir e seguir livre no intervalo."""
        with self._trava:
            if sala not in self._salas:
                raise RegraViolada(f"Sala inexistente: {sala}")
            if self.conflitos(sala, intervalo):
                raise RegraViolada(f"Sala ocupada nesse intervalo: {sala}")
            numero = max((int(reserva.id.removeprefix("res-")) for reserva in self._reservas), default=0) + 1
            reserva = Reserva(f"res-{numero:04d}", sala, responsavel, intervalo)
            self._reservas.append(reserva)
        return reserva
