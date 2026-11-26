"""Cliente MCP mínimo: JSON-RPC 2.0 sobre HTTP, na revisão 2026-07-28 do protocolo.

O agente precisa de três coisas que o `Client` do SDK não entrega sem ajuste:
a capability de elicitation declarada só em form mode, o `input_required` cru e
um id de JSON-RPC visível e novo a cada request. Cada request leva o envelope
em `_meta` e os headers que o transporte espelha do corpo.
"""

import itertools
import json
import logging
from typing import Any

import httpx2

logger = logging.getLogger(__name__)

PROTOCOLO = "2026-07-28"
CHAVE_DA_VERSAO = "io.modelcontextprotocol/protocolVersion"
CHAVE_DO_CLIENTE = "io.modelcontextprotocol/clientInfo"
CHAVE_DAS_CAPABILITIES = "io.modelcontextprotocol/clientCapabilities"
CAPABILITIES = {"elicitation": {"form": {}}}
CLIENTE = {"name": "agente-central-de-salas", "version": "1.0.0"}


class ErroMcp(Exception):
    """O servidor MCP não devolveu um resultado utilizável."""


class ErroDeProtocolo(ErroMcp):
    """O servidor respondeu com um `error` de JSON-RPC."""

    def __init__(self, codigo: int, mensagem: str, dados: Any = None) -> None:
        super().__init__(mensagem)
        self.codigo = codigo
        self.mensagem = mensagem
        self.dados = dados


class ClienteMcp:
    def __init__(self, url: str, http: httpx2.AsyncClient) -> None:
        self._url = url
        self._http = http
        self._ids = itertools.count(1)

    async def chamar(
        self, metodo: str, params: dict[str, Any], *, nome: str | None = None, traceparent: str | None = None
    ) -> dict[str, Any]:
        """Envia um request e devolve o `result`. Um `error` vira `ErroDeProtocolo`."""
        id_do_request = next(self._ids)
        meta: dict[str, Any] = {
            CHAVE_DA_VERSAO: PROTOCOLO,
            CHAVE_DO_CLIENTE: CLIENTE,
            CHAVE_DAS_CAPABILITIES: CAPABILITIES,
        }
        if traceparent is not None:
            meta["traceparent"] = traceparent
        headers = {
            "MCP-Protocol-Version": PROTOCOLO,
            "Mcp-Method": metodo,
            "Accept": "application/json, text/event-stream",
        }
        if nome is not None:
            headers["Mcp-Name"] = nome
        corpo = {"jsonrpc": "2.0", "id": id_do_request, "method": metodo, "params": {**params, "_meta": meta}}
        resposta = await self._postar(corpo, headers)
        logger.info(
            "mcp method=%s id=%s http=%s traceparent=%s", metodo, id_do_request, resposta.status_code, traceparent
        )
        return self._resultado(resposta)

    async def listar_tools(self, traceparent: str | None = None) -> dict[str, dict]:
        resultado = await self.chamar("tools/list", {}, traceparent=traceparent)
        ferramentas = resultado.get("tools")
        if not isinstance(ferramentas, list) or not all(
            isinstance(item, dict) and isinstance(item.get("name"), str) for item in ferramentas
        ):
            raise ErroMcp("tools/list sem a lista de ferramentas")
        return {item["name"]: item for item in ferramentas}

    async def ler_recurso(self, uri: str, traceparent: str | None = None) -> str:
        resultado = await self.chamar("resources/read", {"uri": uri}, nome=uri, traceparent=traceparent)
        conteudos = resultado.get("contents")
        legivel = isinstance(conteudos, list) and all(
            isinstance(item, dict) and isinstance(item.get("text"), str) for item in conteudos
        )
        if not legivel or not conteudos:
            raise ErroMcp(f"o resource {uri} veio sem conteúdo de texto")
        return conteudos[0]["text"]

    async def chamar_tool(
        self,
        nome: str,
        argumentos: dict[str, Any],
        *,
        traceparent: str | None = None,
        respostas: dict[str, dict] | None = None,
        estado: str | None = None,
    ) -> dict[str, Any]:
        """Chama uma tool. O retry leva `inputResponses` e o `requestState` ecoado."""
        params: dict[str, Any] = {"name": nome, "arguments": argumentos}
        if respostas is not None and estado is not None:
            params["inputResponses"] = respostas
            params["requestState"] = estado
        return await self.chamar("tools/call", params, nome=nome, traceparent=traceparent)

    async def _postar(self, corpo: dict[str, Any], headers: dict[str, str]) -> httpx2.Response:
        try:
            return await self._http.post(self._url, json=corpo, headers=headers)
        except httpx2.HTTPError as erro:
            raise ErroMcp(f"sem resposta do servidor MCP: {erro}") from erro

    @staticmethod
    def _resultado(resposta: httpx2.Response) -> dict[str, Any]:
        try:
            mensagem = resposta.json()
        except ValueError:
            raise ErroMcp(f"o servidor MCP respondeu HTTP {resposta.status_code} sem JSON") from None
        erro = mensagem.get("error") if isinstance(mensagem, dict) else None
        if isinstance(erro, dict):
            raise ErroDeProtocolo(erro.get("code"), erro.get("message"), erro.get("data"))
        resultado = mensagem.get("result") if isinstance(mensagem, dict) else None
        if not isinstance(resultado, dict):
            raise ErroMcp(f"resposta inesperada do servidor MCP: {json.dumps(mensagem)[:200]}")
        return resultado
