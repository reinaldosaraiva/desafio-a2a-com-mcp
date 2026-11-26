"""A Task do A2A e a ponte para o ciclo de MRTR do servidor MCP.

O estado de uma Task vive aqui, em memória, junto do `requestState` que o
servidor MCP devolveu. O agente guarda esse valor e o ecoa no retry; nunca o
abre, nunca o interpreta e nunca o mostra ao cliente A2A.
"""

import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol

import anyio
import anyio.abc

from agente_central.mcp import ErroDeProtocolo, ErroMcp
from agente_central.rastreio import ContextoDeRastreio

logger = logging.getLogger(__name__)

SUBMITTED = "TASK_STATE_SUBMITTED"
WORKING = "TASK_STATE_WORKING"
INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
COMPLETED = "TASK_STATE_COMPLETED"
FAILED = "TASK_STATE_FAILED"
CANCELED = "TASK_STATE_CANCELED"
TERMINAIS = frozenset({COMPLETED, FAILED, CANCELED})
LIMITE_DE_TAREFAS = 10_000

URI_DA_POLITICA = "politica://uso"
CAMPOS_DA_RESERVA = ("reserva", "sala", "inicio", "fim", "responsavel")
RECUSAR = "recusar"
FORMATO_DO_PEDIDO = "reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>"

# Sem o par preguiçoso `.+?` seguido de `\s*$`: ele retrocede de forma quadrática
# e um texto com muitos espaços no fim travaria o agente inteiro.
PEDIDO = re.compile(
    r"^reservar\s+sala=(?P<sala>\S+)\s+inicio=(?P<inicio>\S+)\s+fim=(?P<fim>\S+)\s+responsavel=(?P<responsavel>.+)"
)
ESCOLHA = re.compile(r"^escolha=(?P<escolha>.+)")
VERSAO_DA_POLITICA = re.compile(r"^versao:\s*(?P<versao>\S+)")


class ErroDaTarefa(Exception):
    """Erro do endpoint A2A: vira um `error` de JSON-RPC no binding."""

    def __init__(self, mensagem: str, *, codigo: int = -32603, motivo: str = "", **detalhes: str) -> None:
        super().__init__(mensagem)
        self.mensagem = mensagem
        self.codigo = codigo
        self.motivo = motivo
        self.detalhes = detalhes


class TarefaNaoEncontrada(ErroDaTarefa):
    def __init__(self, id: str) -> None:
        super().__init__(f"Task não encontrada: {id}", codigo=-32001, motivo="TASK_NOT_FOUND", taskId=id)


class OperacaoNaoSuportada(ErroDaTarefa):
    def __init__(self, tarefa: "Tarefa") -> None:
        super().__init__(
            f"Task em estado terminal ({tarefa.estado}) não aceita novas mensagens: {tarefa.id}",
            codigo=-32004,
            motivo="TASK_IN_TERMINAL_STATE",
            taskId=tarefa.id,
        )


class AgenteSemEspaco(ErroDaTarefa):
    def __init__(self, limite: int) -> None:
        super().__init__(
            f"Agente no limite de {limite} Tasks em andamento; tente de novo depois", motivo="RESOURCE_EXHAUSTED"
        )


class ParametrosInvalidos(ErroDaTarefa):
    def __init__(self, mensagem: str, **detalhes: str) -> None:
        super().__init__(mensagem, codigo=-32602, motivo="INVALID_PARAMS", **detalhes)


class ConteudoNaoSuportado(ErroDaTarefa):
    def __init__(self, mensagem: str, **detalhes: str) -> None:
        super().__init__(mensagem, codigo=-32005, motivo="CONTENT_TYPE_NOT_SUPPORTED", **detalhes)


@dataclass(frozen=True)
class Pausa:
    """O que a Task guarda enquanto espera a escolha do cliente A2A."""

    chave: str
    """A chave que veio no `inputRequests` e volta igual no `inputResponses`."""
    campo: str
    """O nome da propriedade que a elicitation pede."""
    alternativas: list[str]
    request_state: str
    """Opaco: guardado e ecoado, nunca interpretado."""
    argumentos: dict


@dataclass
class Tarefa:
    id: str
    context_id: str
    rastreio: ContextoDeRastreio | None = None
    estado: str = SUBMITTED
    marcado_em: str = field(default_factory=lambda: _agora())
    mensagem_do_status: dict | None = None
    historico: list[dict] = field(default_factory=list)
    artifacts: list[dict] = field(default_factory=list)
    pausa: Pausa | None = None
    trava: anyio.Lock = field(default_factory=anyio.Lock)
    em_uso: int = 0
    """Mensagens aceitas e ainda não processadas; marcado antes de qualquer espera."""

    def mudar(self, estado: str, texto: str | None = None) -> None:
        """Transita de estado. Com texto, grava a mensagem do agente no status e no histórico."""
        self.estado, self.marcado_em = estado, _agora()
        self.mensagem_do_status = None
        if texto is not None:
            self.mensagem_do_status = {
                "messageId": _id("msg"),
                "role": "ROLE_AGENT",
                "parts": [{"text": texto}],
                "taskId": self.id,
                "contextId": self.context_id,
            }
            self.historico.append(self.mensagem_do_status)
        logger.info("task=%s estado=%s", self.id, estado)

    def para_wire(self, historico: int | None = None) -> dict:
        """A Task como o binding JSON-RPC a devolve. `historico` limita as mensagens (0 omite)."""
        status: dict[str, Any] = {"state": self.estado, "timestamp": self.marcado_em}
        if self.mensagem_do_status is not None:
            status["message"] = self.mensagem_do_status
        tarefa: dict[str, Any] = {"id": self.id, "contextId": self.context_id, "status": status}
        if historico != 0:
            tarefa["history"] = self.historico[-historico:] if historico else list(self.historico)
        tarefa["artifacts"] = list(self.artifacts)
        return tarefa


class PortaMcp(Protocol):
    """O que o agente precisa do cliente MCP."""

    async def listar_tools(self, traceparent: str | None = None) -> dict[str, dict]: ...

    async def ler_recurso(self, uri: str, traceparent: str | None = None) -> str: ...

    async def chamar_tool(
        self,
        nome: str,
        argumentos: dict,
        *,
        traceparent: str | None = None,
        respostas: dict | None = None,
        estado: str | None = None,
    ) -> dict: ...


class Agente:
    """Recebe as mensagens A2A, guarda as Tasks e traduz o ciclo de MRTR do servidor MCP."""

    ferramenta = "reservar_sala"

    def __init__(
        self,
        mcp: PortaMcp,
        *,
        segundo_plano: anyio.abc.TaskGroup | None = None,
        limite_de_tarefas: int = LIMITE_DE_TAREFAS,
    ) -> None:
        self._mcp = mcp
        self._segundo_plano = segundo_plano
        if limite_de_tarefas < 1:
            raise ValueError("limite_de_tarefas precisa ser positivo")
        self._limite_de_tarefas = limite_de_tarefas
        self._tarefas: dict[str, Tarefa] = {}
        self._terminais: dict[str, None] = {}
        """Ids das Tasks terminais, na ordem em que terminaram."""
        self._catalogo: dict[str, dict] | None = None

    async def enviar_mensagem(
        self,
        mensagem: Any,
        rastreio: ContextoDeRastreio | None = None,
        retornar_imediatamente: bool = False,
    ) -> dict:
        """Atende um `SendMessage`: abre ou retoma uma Task e devolve o estado corrente.

        Espera a Task chegar a um estado terminal ou pausado, salvo
        `retornar_imediatamente`, quando o processamento segue em segundo plano.
        """
        texto = _checar_mensagem(mensagem)
        if "taskId" in mensagem:
            tarefa = self._tarefa(mensagem["taskId"])
            _checar_contexto(mensagem, tarefa)
            if tarefa.estado in TERMINAIS:
                raise OperacaoNaoSuportada(tarefa)
        else:
            tarefa = self._abrir_tarefa(mensagem)
        guardada = _mensagem_do_cliente(mensagem)
        tarefa.em_uso += 1
        if retornar_imediatamente and self._segundo_plano is not None:
            self._segundo_plano.start_soon(self._atender_em_segundo_plano, tarefa, guardada, texto, rastreio)
        else:
            await self._atender(tarefa, guardada, texto, rastreio)
        return tarefa.para_wire()

    def obter_tarefa(self, id: str, historico: int | None = None) -> dict:
        """Atende um `GetTask`: o estado corrente, com o artifact quando existir."""
        return self._tarefa(id).para_wire(historico)

    def _tarefa(self, id: str) -> Tarefa:
        try:
            return self._tarefas[id]
        except KeyError:
            raise TarefaNaoEncontrada(id) from None

    def _abrir_tarefa(self, mensagem: dict) -> Tarefa:
        self._abrir_espaco()
        tarefa = Tarefa(_id("task"), mensagem.get("contextId") or _id("ctx"))
        self._tarefas[tarefa.id] = tarefa
        return tarefa

    def _abrir_espaco(self) -> None:
        """No limite, esquece a Task que terminou há mais tempo ou, sem nenhuma, a pausada criada há mais tempo.

        Uma Task com mensagem aceita e ainda não processada nunca sai: se só
        houver delas, a nova é recusada.
        """
        while len(self._tarefas) >= self._limite_de_tarefas:
            if self._terminais:
                esquecida = next(iter(self._terminais))
                del self._terminais[esquecida]
            else:
                pausada = next(
                    (t for t in self._tarefas.values() if t.estado == INPUT_REQUIRED and t.em_uso == 0), None
                )
                if pausada is None:
                    raise AgenteSemEspaco(self._limite_de_tarefas)
                esquecida = pausada.id
            del self._tarefas[esquecida]

    async def _atender_em_segundo_plano(self, tarefa: Tarefa, mensagem: dict, texto: str, rastreio) -> None:
        """Processa sem quem chamou esperar; um erro aqui não tem quem o receba."""
        try:
            await self._atender(tarefa, mensagem, texto, rastreio)
        except ErroDaTarefa as erro:
            logger.warning("task=%s recebida em segundo plano e recusada: %s", tarefa.id, erro.mensagem)

    async def _atender(self, tarefa: Tarefa, mensagem: dict, texto: str, rastreio) -> None:
        """Processa uma mensagem, uma de cada vez por Task."""
        try:
            await self._atender_com_a_trava(tarefa, mensagem, texto, rastreio)
        finally:
            tarefa.em_uso -= 1
            if tarefa.estado in TERMINAIS and tarefa.id in self._tarefas:
                self._terminais[tarefa.id] = None

    async def _atender_com_a_trava(self, tarefa: Tarefa, mensagem: dict, texto: str, rastreio) -> None:
        async with tarefa.trava:
            if tarefa.estado in TERMINAIS:
                raise OperacaoNaoSuportada(tarefa)
            tarefa.rastreio = rastreio or tarefa.rastreio
            tarefa.historico.append(mensagem)
            tarefa.mudar(WORKING)
            try:
                await self._processar(tarefa, texto)
            except ErroMcp as erro:
                tarefa.pausa = None
                tarefa.mudar(FAILED, _motivo_do_erro(erro))
            except Exception:
                logger.exception("task=%s falhou por erro interno", tarefa.id)
                tarefa.pausa = None
                tarefa.mudar(FAILED, "Erro interno do agente ao processar o pedido.")

    async def _processar(self, tarefa: Tarefa, texto: str) -> None:
        if tarefa.pausa is not None:
            await self._retomar(tarefa, tarefa.pausa, texto)
            return
        pedido = _ler_pedido(texto)
        if pedido is None:
            tarefa.mudar(FAILED, f"Formato inválido. Use: {FORMATO_DO_PEDIDO}")
            return
        argumentos = await self._argumentos(tarefa.rastreio, pedido)
        versao = await self._versao_da_politica(tarefa.rastreio)
        resultado = await self._mcp.chamar_tool(self.ferramenta, argumentos, traceparent=_traceparent(tarefa))
        self._aplicar(tarefa, resultado, argumentos, versao)

    async def _retomar(self, tarefa: Tarefa, pausa: Pausa, texto: str) -> None:
        """A ponte de volta: a escolha do cliente A2A vira a resposta da elicitation."""
        escolha = _ler_escolha(texto)
        if escolha == RECUSAR:
            resposta = {"action": "decline"}
        elif escolha in pausa.alternativas:
            resposta = {"action": "accept", "content": {pausa.campo: escolha}}
        else:
            tarefa.mudar(INPUT_REQUIRED, _linha_de_alternativas(pausa.alternativas))
            return
        versao = await self._versao_da_politica(tarefa.rastreio)
        resultado = await self._mcp.chamar_tool(
            self.ferramenta,
            pausa.argumentos,
            traceparent=_traceparent(tarefa),
            respostas={pausa.chave: resposta},
            estado=pausa.request_state,
        )
        self._aplicar(tarefa, resultado, pausa.argumentos, versao)

    def _aplicar(self, tarefa: Tarefa, resultado: dict, argumentos: dict, versao: str) -> None:
        """Traduz o resultado do servidor MCP para o estado da Task."""
        if resultado.get("resultType") == "input_required":
            self._pausar(tarefa, resultado, argumentos)
            return
        tarefa.pausa = None
        dados = resultado.get("structuredContent")
        if resultado.get("isError") is True:
            tarefa.mudar(FAILED, _texto_da_tool(resultado))
        elif isinstance(dados, dict) and dados.get("reservado") is True:
            tarefa.artifacts.append(_artifact(dados, versao))
            tarefa.mudar(COMPLETED, f"Reserva {dados['reserva']} confirmada na {dados['sala']}.")
        elif isinstance(dados, dict) and dados.get("reservado") is False:
            tarefa.mudar(CANCELED, f"Reserva não concluída. Motivo: {dados.get('motivo')}.")
        else:
            raise ErroMcp("o resultado da ferramenta veio sem structuredContent utilizável")

    def _pausar(self, tarefa: Tarefa, resultado: dict, argumentos: dict) -> None:
        """A ponte de ida: o `input_required` do MCP vira TASK_STATE_INPUT_REQUIRED."""
        pedidos, estado = resultado.get("inputRequests"), resultado.get("requestState")
        if not isinstance(pedidos, dict) or len(pedidos) != 1 or not isinstance(estado, str) or not estado:
            raise ErroMcp("input_required sem um único pedido de input e um requestState")
        chave, pedido = next(iter(pedidos.items()))
        propriedades = _propriedades_da_elicitation(pedido)
        if len(propriedades) != 1:
            raise ErroMcp("a elicitation pede mais de uma propriedade")
        campo, especificacao = next(iter(propriedades.items()))
        alternativas = especificacao.get("enum") if isinstance(especificacao, dict) else None
        if alternativas is None and isinstance(especificacao, dict) and "const" in especificacao:
            alternativas = [especificacao["const"]]
        if not isinstance(alternativas, list) or not alternativas:
            raise ErroMcp("a elicitation não restringe a escolha a um enum nem a um const")
        if not all(isinstance(item, str) for item in alternativas):
            raise ErroMcp("a elicitation oferece alternativas que não são texto")
        tarefa.pausa = Pausa(chave, campo, alternativas, estado, argumentos)
        tarefa.mudar(INPUT_REQUIRED, _linha_de_alternativas(alternativas))

    async def _versao_da_politica(self, rastreio: ContextoDeRastreio | None) -> str:
        """A versão declarada na primeira linha do resource, lida a cada pedido."""
        texto = await self._mcp.ler_recurso(URI_DA_POLITICA, _traceparent_de(rastreio))
        declarada = VERSAO_DA_POLITICA.match(texto)
        if declarada is None:
            raise ErroMcp(f"o resource {URI_DA_POLITICA} não declara a versao na primeira linha")
        return declarada["versao"]

    async def _argumentos(self, rastreio: ContextoDeRastreio | None, pedido: dict) -> dict:
        """Os campos do pedido que o schema da ferramenta declara, lido do servidor em runtime."""
        if self._catalogo is None or self.ferramenta not in self._catalogo:
            self._catalogo = await self._mcp.listar_tools(_traceparent_de(rastreio))
        if self.ferramenta not in self._catalogo:
            raise ErroMcp(f"o servidor MCP não oferece a ferramenta {self.ferramenta}")
        declaradas = self._catalogo[self.ferramenta].get("inputSchema", {}).get("properties") or {}
        return {nome: valor for nome, valor in pedido.items() if nome in declaradas}


def _agora() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _id(prefixo: str) -> str:
    return f"{prefixo}-{uuid.uuid4().hex}"


def _traceparent(tarefa: Tarefa) -> str | None:
    return _traceparent_de(tarefa.rastreio)


def _traceparent_de(rastreio: ContextoDeRastreio | None) -> str | None:
    return rastreio.traceparent() if rastreio is not None else None


def _checar_mensagem(mensagem: Any) -> str:
    """Valida a mensagem do cliente A2A e devolve o texto dela."""
    if not isinstance(mensagem, dict):
        raise ParametrosInvalidos("SendMessage exige params.message")
    for campo in ("messageId", "taskId", "contextId"):
        if campo in mensagem and (not isinstance(mensagem[campo], str) or not mensagem[campo]):
            raise ParametrosInvalidos(f"message.{campo} deve ser uma string não vazia")
    if "messageId" not in mensagem:
        raise ParametrosInvalidos("message.messageId é obrigatório")
    if mensagem.get("role") not in ("ROLE_USER", "ROLE_AGENT"):
        raise ParametrosInvalidos("message.role deve ser ROLE_USER ou ROLE_AGENT")
    return _texto_das_partes(mensagem.get("parts"))


def _texto_das_partes(partes: Any) -> str:
    if not isinstance(partes, list) or not partes:
        raise ParametrosInvalidos("message.parts deve ter ao menos uma parte")
    if not all(isinstance(parte, dict) and isinstance(parte.get("text"), str) for parte in partes):
        raise ConteudoNaoSuportado("só são aceitas partes de texto em message.parts")
    return " ".join(parte["text"] for parte in partes)


def _checar_contexto(mensagem: dict, tarefa: Tarefa) -> None:
    if "contextId" in mensagem and mensagem["contextId"] != tarefa.context_id:
        raise ParametrosInvalidos("message.contextId não é o da task", taskId=tarefa.id)


def _mensagem_do_cliente(mensagem: dict) -> dict:
    """O que fica no histórico: só os campos validados, sem o que o cliente tiver mandado a mais."""
    guardada = {
        "messageId": mensagem["messageId"],
        "role": mensagem["role"],
        "parts": [{"text": parte["text"]} for parte in mensagem["parts"]],
    }
    for campo in ("taskId", "contextId"):
        if campo in mensagem:
            guardada[campo] = mensagem[campo]
    return guardada


def _ler_pedido(texto: str) -> dict | None:
    """Lê `reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>`."""
    achado = PEDIDO.fullmatch(texto.strip())
    return achado.groupdict() if achado else None


def _ler_escolha(texto: str) -> str | None:
    achado = ESCOLHA.fullmatch(texto.strip())
    return achado["escolha"] if achado else None


def _linha_de_alternativas(alternativas: list[str]) -> str:
    return f"alternativas: {', '.join(alternativas)}"


def _texto_da_tool(resultado: dict) -> str:
    textos = [parte["text"] for parte in resultado.get("content") or [] if isinstance(parte, dict) and "text" in parte]
    return " ".join(textos) or "erro de execução sem texto"


def _motivo_do_erro(erro: ErroMcp) -> str:
    if isinstance(erro, ErroDeProtocolo):
        return f"Servidor MCP recusou o pedido ({erro.codigo}): {erro.mensagem}"
    return f"Falha ao falar com o servidor MCP: {erro}"


def _propriedades_da_elicitation(pedido: object) -> dict:
    params = pedido.get("params") if isinstance(pedido, dict) else None
    if not isinstance(params, dict) or pedido.get("method") != "elicitation/create" or params.get("mode") != "form":
        raise ErroMcp("input_required com um pedido que não é elicitation em form mode")
    schema = params.get("requestedSchema")
    propriedades = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(propriedades, dict):
        raise ErroMcp("a elicitation veio sem requestedSchema.properties")
    return propriedades


def _artifact(dados: dict, politica: str) -> dict:
    """O JSON da reserva criada, com a versão da política lida do resource nesta Task."""
    ausentes = [campo for campo in CAMPOS_DA_RESERVA if campo not in dados]
    if ausentes:
        raise ErroMcp(f"o resultado da reserva veio sem os campos {', '.join(ausentes)}")
    reserva = {campo: dados[campo] for campo in CAMPOS_DA_RESERVA}
    reserva["politica"] = politica
    return {"artifactId": _id("art"), "name": "reserva", "parts": [{"text": json.dumps(reserva, ensure_ascii=False)}]}
