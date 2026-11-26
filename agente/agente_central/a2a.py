"""O lado de fora: Agent Card no well-known URI e o binding JSON-RPC 2.0 em `/a2a`.

`SendMessage` responde com `{"task": ...}` e `GetTask` devolve a Task na mesma
forma, como em `exemplos/wire/`. Os erros próprios do A2A usam os códigos de
-32001 a -32009 e o detalhe do erro é uma lista de objetos com `@type`.
"""

import json
import logging
import re
from contextlib import asynccontextmanager

import anyio
import httpx2
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from agente_central.mcp import ClienteMcp
from agente_central.rastreio import ContextoDeRastreio
from agente_central.tarefas import Agente, ErroDaTarefa, ParametrosInvalidos

logger = logging.getLogger(__name__)

CAMINHO_DO_CARTAO = "/.well-known/agent-card.json"
CAMINHO_A2A = "/a2a"
DOMINIO_DOS_ERROS = "a2a-protocol.org"
LIMITE_DO_CORPO = 1024 * 1024
HOSTS_DE_LOOPBACK = ("127.0.0.1", "localhost", "::1")
_DO_LOOPBACK = re.compile(r"^(?:http://)?(?:127\.0\.0\.1|localhost|\[::1\])(?::\d+)?$")


class RespostaJson(JSONResponse):
    """JSON com caracteres fora do ASCII escapados.

    Um surrogate isolado no `id` ou numa mensagem (escape `\\ud800`, que o JSON
    aceita) não consegue virar UTF-8 e derrubaria a resposta com erro 500.
    """

    def render(self, content: object) -> bytes:
        return json.dumps(content, ensure_ascii=True, allow_nan=False, separators=(",", ":")).encode("utf-8")


def cartao_do_agente(url_base: str) -> dict:
    """O Agent Card na forma da v1.0, com os campos de `exemplos/wire/07-a2a-agent-card.json`."""
    return {
        "name": "Central de Salas",
        "description": "Reserva salas de reunião da Hill Valley Tech.",
        "provider": {"organization": "Hill Valley Tech", "url": "https://hillvalley.example"},
        "version": "1.0.0",
        "supportedInterfaces": [
            {"url": f"{url_base.rstrip('/')}/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}
        ],
        "capabilities": {"streaming": False, "pushNotifications": False, "extendedAgentCard": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [
            {
                "id": "reservar-sala",
                "name": "Reservar sala",
                "description": (
                    "Reserva uma sala em um intervalo. Se houver conflito, pergunta qual alternativa usar."
                ),
                "tags": ["salas", "agenda"],
                "inputModes": ["text/plain"],
                "outputModes": ["text/plain"],
                "examples": [
                    "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 "
                    "fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
                ],
            }
        ],
    }


def criar_aplicacao(url_do_mcp: str, url_base: str, host: str = "127.0.0.1") -> Starlette:
    @asynccontextmanager
    async def lifespan(app: Starlette):
        async with httpx2.AsyncClient() as http, anyio.create_task_group() as segundo_plano:
            app.state.agente = Agente(ClienteMcp(url_do_mcp, http), segundo_plano=segundo_plano)
            yield

    async def cartao(request: Request) -> Response:
        return RespostaJson(cartao_do_agente(url_base))

    async def a2a(request: Request) -> Response:
        recusa = _recusar_fora_do_padrao(request, host)
        if recusa is not None:
            return recusa
        rastreio = ContextoDeRastreio.do_header(request.headers.get("traceparent"))
        return await atender_jsonrpc(request, request.app.state.agente, rastreio)

    return Starlette(
        routes=[
            Route(CAMINHO_DO_CARTAO, cartao, methods=["GET"]),
            Route(CAMINHO_A2A, a2a, methods=["POST"]),
        ],
        lifespan=lifespan,
    )


def _recusar_fora_do_padrao(request: Request, host_de_escuta: str) -> Response | None:
    """Dá a um pedido de outra página e ao DNS rebinding o mesmo tratamento que o servidor MCP tem.

    Só quando o agente escuta em loopback: dali o Host tem de ser loopback e a
    origem, se vier, também. Exigir `application/json` obriga o navegador a
    pedir autorização antes (CORS), e aqui ninguém concede.
    """
    tipo = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if tipo != "application/json":
        return Response("Content-Type deve ser application/json", status_code=415, media_type="text/plain")
    if host_de_escuta not in HOSTS_DE_LOOPBACK:
        return None
    if not _e_do_loopback(request.headers.get("host")):
        return Response("Host precisa ser um nome de loopback", status_code=421, media_type="text/plain")
    origem = request.headers.get("origin")
    if origem is not None and not _e_do_loopback(origem):
        return Response("Origin precisa ser de loopback", status_code=403, media_type="text/plain")
    return None


def _e_do_loopback(valor: str | None) -> bool:
    return bool(valor) and _DO_LOOPBACK.fullmatch(valor) is not None


async def atender_jsonrpc(request: Request, agente: Agente, rastreio: ContextoDeRastreio | None) -> Response:
    """Um request JSON-RPC por POST, respondido com `result` ou com `error`."""
    corpo_bruto = await _ler_corpo_ate_o_limite(request)
    if corpo_bruto is None:
        return Response("Request body too large", status_code=413, media_type="text/plain")
    try:
        corpo = json.loads(corpo_bruto)
    except (ValueError, RecursionError):
        return _erro(None, -32700, "Invalid JSON payload", status=400)
    if not isinstance(corpo, dict) or corpo.get("jsonrpc") != "2.0" or not isinstance(corpo.get("method"), str):
        return _erro(None, -32600, "Request payload validation error", status=400)
    if "id" not in corpo:
        return Response(status_code=204)
    try:
        resultado = await _despachar(agente, corpo["method"], corpo.get("params"), rastreio)
    except ErroDaTarefa as erro:
        return _erro(corpo["id"], erro.codigo, erro.mensagem, _detalhes(erro))
    except Exception:
        logger.exception("erro interno ao atender %s", corpo["method"])
        return _erro(corpo["id"], -32603, "Internal error")
    return RespostaJson({"jsonrpc": "2.0", "id": corpo["id"], "result": resultado})


async def _ler_corpo_ate_o_limite(request: Request) -> bytes | None:
    """O corpo do request, ou None se passou do limite (sem carregá-lo inteiro na memória)."""
    tamanho = request.headers.get("content-length", "")
    if tamanho.isdigit() and int(tamanho) > LIMITE_DO_CORPO:
        return None
    recebido = bytearray()
    async for pedaco in request.stream():
        recebido.extend(pedaco)
        if len(recebido) > LIMITE_DO_CORPO:
            return None
    return bytes(recebido)


async def _despachar(agente: Agente, metodo: str, params: object, rastreio: ContextoDeRastreio | None) -> dict:
    params = params if isinstance(params, dict) else {}
    match metodo:
        case "SendMessage":
            configuracao = params.get("configuration")
            imediato = isinstance(configuracao, dict) and configuracao.get("returnImmediately") is True
            tarefa = await agente.enviar_mensagem(params.get("message"), rastreio, retornar_imediatamente=imediato)
            return {"task": tarefa}
        case "GetTask":
            id, historico = params.get("id"), params.get("historyLength")
            if not isinstance(id, str) or not id:
                raise ParametrosInvalidos("GetTask exige params.id")
            historico_valido = isinstance(historico, int) and not isinstance(historico, bool) and historico >= 0
            if historico is not None and not historico_valido:
                raise ParametrosInvalidos("historyLength deve ser um inteiro maior ou igual a zero")
            return {"task": agente.obter_tarefa(id, historico)}
        case _:
            raise ErroDaTarefa("Method not found", codigo=-32601)


def _erro(id: object, codigo: int, mensagem: str, data: list[dict] | None = None, status: int = 200) -> Response:
    erro: dict = {"code": codigo, "message": mensagem}
    if data is not None:
        erro["data"] = data
    return RespostaJson({"jsonrpc": "2.0", "id": id, "error": erro}, status_code=status)


def _detalhes(erro: ErroDaTarefa) -> list[dict] | None:
    if not erro.motivo:
        return None
    informacao: dict = {
        "@type": "type.googleapis.com/google.rpc.ErrorInfo",
        "reason": erro.motivo,
        "domain": DOMINIO_DOS_ERROS,
    }
    if erro.detalhes:
        informacao["metadata"] = erro.detalhes
    return [informacao]
