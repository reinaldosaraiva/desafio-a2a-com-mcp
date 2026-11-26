"""Registro de cada request recebido, no stderr.

O SDK oferece um middleware de contexto, mas a escada de validação do
transporte (campos de `_meta` ausentes, header que não bate com o corpo)
rejeita o request antes de esse middleware rodar. Um middleware ASGI vê tudo,
inclusive o que o servidor recusa antes de interpretar.

Como lê o corpo inteiro antes de entregar à aplicação, aplica aqui mesmo o
teto de tamanho que o SDK aplica depois: um corpo grande não chega a ocupar
memória sem limite.
"""

import json
import re
import sys
from datetime import datetime
from typing import Any, TextIO

from starlette.types import ASGIApp, Message, Receive, Scope, Send

CHAVE_DAS_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
AUSENTE = "-"
_CONTROLE = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029\u202a-\u202e\u2066-\u2069]")
LIMITE_DO_CORPO = 4 * 1024 * 1024
TAMANHO_MAXIMO_NO_REGISTRO = 200


class RegistroDeRequests:
    """Envolve a aplicação e escreve uma linha por request HTTP no stderr."""

    def __init__(self, app: ASGIApp, saida: TextIO | None = None) -> None:
        self.app = app
        self.saida = sys.stderr if saida is None else saida

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        corpo, receber, excedeu = await _ler_corpo(receive)
        pedido = _resumir(corpo)
        resposta: dict[str, Any] = {"corpo": bytearray(), "status": AUSENTE}

        async def encaminhar(mensagem: Message) -> None:
            if mensagem["type"] == "http.response.start":
                resposta["status"] = mensagem["status"]
            elif mensagem["type"] == "http.response.body":
                resposta["corpo"].extend(mensagem.get("body", b""))
            await send(mensagem)

        try:
            if excedeu:
                resposta["status"] = 413
                await send({"type": "http.response.start", "status": 413, "headers": []})
                await send({"type": "http.response.body", "body": b"Request body too large", "more_body": False})
            else:
                await self.app(scope, receber, encaminhar)
        finally:
            print(_linha(scope, pedido, resposta), file=self.saida, flush=True)


async def _ler_corpo(receive: Receive) -> tuple[bytes, Receive, bool]:
    """Lê o corpo até o limite e devolve um `receive` que o repete para a aplicação.

    O terceiro valor diz se o corpo passou do limite; nesse caso ele não é
    repassado e a aplicação não roda.
    """
    corpo = bytearray()
    depois_do_corpo: list[Message] = []
    while True:
        mensagem = await receive()
        if mensagem["type"] != "http.request":
            depois_do_corpo.append(mensagem)
            break
        pedaco = mensagem.get("body", b"")
        if len(corpo) + len(pedaco) > LIMITE_DO_CORPO:
            return bytes(corpo), receive, True
        corpo.extend(pedaco)
        if not mensagem.get("more_body", False):
            break
    reenviado = False

    async def repetir() -> Message:
        nonlocal reenviado
        if not reenviado:
            reenviado = True
            return {"type": "http.request", "body": bytes(corpo), "more_body": False}
        if depois_do_corpo:
            return depois_do_corpo.pop(0)
        return await receive()

    return bytes(corpo), repetir, False


def _resumir(corpo: bytes) -> dict[str, Any]:
    """Método, id, traceparent, capabilities e se é retry, de um corpo JSON-RPC."""
    try:
        pedido = json.loads(corpo)
    except (ValueError, RecursionError):
        return {}
    if not isinstance(pedido, dict):
        return {}
    params = pedido.get("params")
    params = params if isinstance(params, dict) else {}
    meta = params.get("_meta")
    meta = meta if isinstance(meta, dict) else {}
    capabilities = meta.get(CHAVE_DAS_CAPABILITIES)
    return {
        "method": pedido.get("method"),
        "id": pedido.get("id"),
        "traceparent": meta.get("traceparent") or AUSENTE,
        "capabilities": json.dumps(capabilities, separators=(",", ":")) if capabilities is not None else AUSENTE,
        "retry": "sim" if "requestState" in params else "não",
    }


def _desfecho(corpo: bytes) -> str:
    """`resultType` do resultado, ou o código do erro de JSON-RPC."""
    try:
        resposta = json.loads(corpo)
    except (ValueError, RecursionError):
        return AUSENTE
    if not isinstance(resposta, dict):
        return AUSENTE
    erro = resposta.get("error")
    if isinstance(erro, dict):
        return f"erro {erro.get('code')}"
    resultado = resposta.get("result")
    if isinstance(resultado, dict) and "resultType" in resultado:
        if resultado.get("isError") is True:
            return "erro_de_tool"
        return str(resultado["resultType"])
    return AUSENTE


def _seguro(valor: object) -> str:
    """Um campo vindo do cliente, para o registro: curto e sem caracteres de controle.

    Sem isso, um `id` de megabytes inunda o log, e um U+2028 ou um controle
    bidi forja linha ou embaralça o que quem lê o stderr enxerga.
    """
    texto = _CONTROLE.sub(lambda achado: _escapar(ord(achado[0])), str(valor))
    return texto if len(texto) <= TAMANHO_MAXIMO_NO_REGISTRO else texto[:TAMANHO_MAXIMO_NO_REGISTRO] + "…"


def _escapar(codigo: int) -> str:
    return f"\\x{codigo:02x}" if codigo < 0x100 else f"\\u{codigo:04x}"


def _linha(scope: Scope, pedido: dict[str, Any], resposta: dict[str, Any]) -> str:
    agora = datetime.now().astimezone().isoformat(timespec="milliseconds")
    rota = pedido.get("method") or f"{scope.get('method')} {scope.get('path')}"
    campos = {
        "method": _seguro(rota),
        "id": _seguro(pedido.get("id", AUSENTE)),
        "traceparent": _seguro(pedido.get("traceparent", AUSENTE)),
        "capabilities": pedido.get("capabilities", AUSENTE),
        "retry": pedido.get("retry", AUSENTE),
        "status": resposta["status"],
        "resultado": _desfecho(bytes(resposta["corpo"])),
    }
    detalhes = " ".join(f"{nome}={valor}" for nome, valor in campos.items())
    return f"{agora} mcp {detalhes}"
