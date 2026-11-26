"""Duplos e leitores compartilhados dos testes do agente."""

import json

POLITICA = "versao: 2026-11-01\n\n- Reservas somente entre 08:00 e 20:00."
PEDIDO = "reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty"
ARGUMENTOS = {
    "sala": "sala-garagem",
    "inicio": "2026-11-03T14:00:00-03:00",
    "fim": "2026-11-03T15:00:00-03:00",
    "responsavel": "Marty",
}


class McpFalso:
    """Fala a interface de `ClienteMcp` com respostas ensaiadas, gravando cada chamada."""

    def __init__(self, *resultados_da_tool: dict | Exception) -> None:
        self.respostas = list(resultados_da_tool)
        self.chamadas: list[tuple] = []
        self.catalogo = {
            "reservar_sala": {"name": "reservar_sala", "inputSchema": {"properties": dict.fromkeys(ARGUMENTOS)}}
        }

    async def listar_tools(self, traceparent: str | None = None) -> dict[str, dict]:
        self.chamadas.append(("tools/list", traceparent))
        return self.catalogo

    async def ler_recurso(self, uri: str, traceparent: str | None = None) -> str:
        self.chamadas.append(("resources/read", uri, traceparent))
        return POLITICA

    async def chamar_tool(self, nome, argumentos, *, traceparent=None, respostas=None, estado=None) -> dict:
        self.chamadas.append(("tools/call", nome, argumentos, traceparent, respostas, estado))
        resposta = self.respostas.pop(0)
        if isinstance(resposta, Exception):
            raise resposta
        reservado = resposta.get("structuredContent") or {}
        if reservado.get("reservado") is True:
            # Como o servidor real: devolve o pedido recebido, mas na sala escolhida.
            eco = {campo: valor for campo, valor in argumentos.items() if campo != "sala"}
            resposta = {**resposta, "structuredContent": {**reservado, **eco}}
        return resposta

    def chamadas_de_tool(self) -> list[tuple]:
        return [chamada for chamada in self.chamadas if chamada[0] == "tools/call"]


def pedindo_escolha(alternativas: list[str], estado: str, chave: str = "servidor:escolha") -> dict:
    espec = {"type": "string", "title": "Sala"}
    if len(alternativas) > 1:
        espec["enum"] = alternativas
    else:
        espec["const"] = alternativas[0]
    pedido = {
        "method": "elicitation/create",
        "params": {
            "mode": "form",
            "message": ("A sala pedida esta ocupada nesse intervalo. Escolha uma alternativa."),
            "requestedSchema": {"type": "object", "properties": {"sala": espec}, "required": ["sala"]},
        },
    }
    return {"resultType": "input_required", "inputRequests": {chave: pedido}, "requestState": estado}


def reserva_feita(sala: str = "sala-fusca", reserva: str = "res-0003") -> dict:
    dados = {
        "reserva": reserva,
        "reservado": True,
        "sala": sala,
        "inicio": ARGUMENTOS["inicio"],
        "fim": ARGUMENTOS["fim"],
        "responsavel": ARGUMENTOS["responsavel"],
        "politica": "2026-11-01",
        "motivo": None,
    }
    return {
        "resultType": "complete",
        "isError": False,
        "content": [{"type": "text", "text": "ok"}],
        "structuredContent": dados,
    }


def recusada() -> dict:
    campos = ("reserva", "sala", "inicio", "fim", "responsavel", "politica")
    dados = {campo: None for campo in campos}
    dados.update(reservado=False, motivo="recusado")
    return {
        "resultType": "complete",
        "isError": False,
        "content": [{"type": "text", "text": "ok"}],
        "structuredContent": dados,
    }


def erro_de_tool(texto: str) -> dict:
    return {"resultType": "complete", "isError": True, "content": [{"type": "text", "text": texto}]}


def mensagem(texto: str, task_id: str | None = None, context_id: str | None = None, message_id: str = "msg-1") -> dict:
    corpo = {"messageId": message_id, "role": "ROLE_USER", "parts": [{"text": texto}]}
    if task_id is not None:
        corpo["taskId"] = task_id
    if context_id is not None:
        corpo["contextId"] = context_id
    return corpo


def estado(tarefa: dict) -> str:
    return tarefa["status"]["state"]


def texto(tarefa: dict) -> str:
    return " ".join(parte["text"] for parte in tarefa["status"].get("message", {}).get("parts", []))


def artifact(tarefa: dict) -> dict:
    return json.loads(tarefa["artifacts"][0]["parts"][0]["text"])


def traceparents(mcp: McpFalso) -> list[str | None]:
    return [chamada[3] if chamada[0] == "tools/call" else chamada[-1] for chamada in mcp.chamadas]
