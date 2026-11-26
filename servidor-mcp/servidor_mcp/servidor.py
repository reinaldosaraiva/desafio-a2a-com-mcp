"""As tools, o resource e o ciclo de MRTR do servidor MCP.

O pedido de escolha é um resolver do SDK: quando a sala pedida conflita, o
resolver devolve `Elicit` e o SDK encerra a resposta com `resultType:
input_required`. No retry o resolver roda de novo, recalcula as alternativas e
recebe a resposta do cliente. O `requestState` é selado e verificado pelo
`RequestStateBoundary`, que o `MCPServer` instala a partir de
`request_state_security`: nada do pedido fica na memória do servidor entre uma
rodada e outra.
"""

import re
from dataclasses import asdict
from pathlib import Path
from typing import Annotated, Literal

from mcp.server.mcpserver import Context, Elicit, ElicitationResult, MCPServer, RequestStateSecurity, Resolve
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ElicitResult
from pydantic import BaseModel, Field, create_model

from servidor_mcp.regras import Agenda, RegraViolada, Reserva, ler_intervalo

NOME = "central-de-salas"
VERSAO = "1.0.0"
URI_DA_POLITICA = "politica://uso"
VALIDADE_DO_REQUEST_STATE_EM_SEGUNDOS = 600.0
MENSAGEM_DE_ESCOLHA = "A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa."


def localizar_dados() -> Path:
    """A pasta `dados/` do starter, que fica na raiz do clone, ao lado de `servidor-mcp/`.

    Procura acima do próprio arquivo (instalação editável ou código fonte) e
    no diretório corrente, que é a raiz do clone quando o comando sobe dali
    (instalação comum, em que o pacote vai para `site-packages`). Não sobe
    pelos ancestrais: um `dados/` plantado acima do clone não pode valer.
    """
    for candidato in (Path(__file__).resolve().parents[2], Path.cwd()):
        if (candidato / "dados" / "salas.json").is_file():
            return candidato / "dados"
    raise RuntimeError("pasta dados/ do starter não encontrada: suba o servidor a partir do clone")


DADOS = localizar_dados()
POLITICA = DADOS / "politica-de-uso.md"


class SalaOut(BaseModel):
    id: str
    nome: str
    capacidade: int
    recursos: list[str]


class ListaDeSalas(BaseModel):
    salas: list[SalaOut]


class ConflitoOut(BaseModel):
    id: str
    inicio: str
    fim: str
    responsavel: str


class Disponibilidade(BaseModel):
    sala: str
    livre: bool
    conflitos: list[ConflitoOut]


class ReservaOut(BaseModel):
    reserva: str | None = None
    reservado: bool = True
    sala: str | None = None
    inicio: str | None = None
    fim: str | None = None
    responsavel: str | None = None
    politica: str | None = None
    motivo: str | None = None


class EscolhaDeSala(BaseModel):
    """Base do schema da elicitation; as alternativas de cada pedido viram um `Literal`."""

    sala: str


def schema_de_escolha(alternativas: list[str]) -> type[EscolhaDeSala]:
    return create_model(
        "EscolhaDeSala",
        __base__=EscolhaDeSala,
        sala=(Literal[tuple(alternativas)], Field(description="Sala alternativa escolhida")),
    )


def ler_politica() -> str:
    """O texto de `dados/politica-de-uso.md`, que o resource expõe."""
    return POLITICA.read_text(encoding="utf-8")


def versao_da_politica(texto: str) -> str:
    """A versão declarada na primeira linha, no formato `versao: <valor>`."""
    declarada = re.search(r"^versao:\s*(\S+)", texto, flags=re.MULTILINE)
    if declarada is None:
        raise RuntimeError(f"{POLITICA} não declara `versao:` na primeira linha")
    return declarada.group(1)


def _sem_violacao(acao, *argumentos):
    """Executa uma operação da agenda, convertendo violação de regra em erro de tool."""
    try:
        return acao(*argumentos)
    except RegraViolada as erro:
        raise ToolError(str(erro)) from erro


def criar_servidor(agenda: Agenda, politica: str, chave_do_request_state: str) -> MCPServer:
    politica_vigente = versao_da_politica(politica)
    mcp = MCPServer(
        name=NOME,
        version=VERSAO,
        request_state_security=RequestStateSecurity(
            keys=[chave_do_request_state], ttl=VALIDADE_DO_REQUEST_STATE_EM_SEGUNDOS
        ),
    )

    @mcp.tool(name="listar_salas", description="Lista todas as salas com capacidade e recursos.")
    def listar_salas() -> ListaDeSalas:
        return ListaDeSalas(salas=[SalaOut(**asdict(sala)) for sala in agenda.salas()])

    @mcp.tool(
        name="consultar_disponibilidade",
        description="Diz se uma sala está livre no intervalo, e quais reservas conflitam.",
    )
    def consultar_disponibilidade(sala: str, inicio: str, fim: str) -> Disponibilidade:
        pedida, _, conflitos = _sem_violacao(agenda.consultar, sala, inicio, fim)
        return Disponibilidade(
            sala=pedida.id,
            livre=not conflitos,
            conflitos=[
                ConflitoOut(id=reserva.id, inicio=reserva.inicio, fim=reserva.fim, responsavel=reserva.responsavel)
                for reserva in conflitos
            ],
        )

    def escolher_sala(sala: str, inicio: str, fim: str) -> EscolhaDeSala | Elicit:
        """Resolver da reserva: sem conflito resolve sozinho; com conflito pergunta ao cliente."""
        pedida, intervalo, conflitos = _sem_violacao(agenda.consultar, sala, inicio, fim)
        if not conflitos:
            return EscolhaDeSala(sala=pedida.id)
        alternativas = agenda.alternativas(pedida, intervalo)
        if not alternativas:
            raise ToolError("Sem alternativas disponiveis no intervalo")
        return Elicit(MENSAGEM_DE_ESCOLHA, schema_de_escolha([outra.id for outra in alternativas]))

    @mcp.tool(
        name="reservar_sala",
        description="Reserva uma sala. Se o intervalo estiver ocupado, pergunta qual alternativa usar.",
    )
    def reservar_sala(
        sala: str,
        inicio: str,
        fim: str,
        responsavel: str,
        escolha: Annotated[ElicitationResult[EscolhaDeSala], Resolve(escolher_sala)],
        ctx: Context,
    ) -> ReservaOut:
        """Reserva na sala que o cliente escolheu, ou não reserva nada se ele recusou."""
        resposta = _resposta_do_cliente(ctx)
        acao = escolha.action if resposta is None else resposta.action
        if acao != "accept":
            return ReservaOut(reservado=False, motivo="recusado" if acao == "decline" else "cancelado")
        escolhida = _sala_da_resposta(resposta) if resposta is not None else escolha.data.sala
        reserva = _sem_violacao(agenda.reservar, escolhida, ler_intervalo(inicio, fim), responsavel)
        return _reserva_out(reserva, politica_vigente)

    @mcp.resource(
        URI_DA_POLITICA,
        name="politica-de-uso",
        description="Política de uso das salas de reunião.",
        mime_type="text/markdown",
    )
    def politica_de_uso() -> str:
        return politica

    return mcp


def _resposta_do_cliente(ctx: Context) -> ElicitResult | None:
    """A resposta que o cliente deu nesta rodada à única elicitation da tool.

    Ela vale mesmo quando o servidor, ao recalcular, já não precisa perguntar:
    se o conflito sumiu entre a pausa e o retry (um restart apaga as reservas
    feitas em memória), quem ainda decide é o que o cliente respondeu. Sem
    isso, um `escolha=recusar` reservaria a sala pedida.
    """
    respostas = ctx.input_responses or {}
    return next(iter(respostas.values())) if respostas else None


def _sala_da_resposta(resposta: ElicitResult) -> str:
    sala = (resposta.content or {}).get("sala")
    if not isinstance(sala, str):
        raise ToolError("Resposta de escolha sem a sala")
    return sala


def _reserva_out(reserva: Reserva, politica: str) -> ReservaOut:
    return ReservaOut(
        reserva=reserva.id,
        reservado=True,
        sala=reserva.sala,
        inicio=reserva.inicio,
        fim=reserva.fim,
        responsavel=reserva.responsavel,
        politica=politica,
    )
