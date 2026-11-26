"""O cliente MCP mínimo: envelope em `_meta`, headers espelhados, id novo por request."""

import json

import httpx2
import pytest

from agente_central.mcp import CAPABILITIES, CLIENTE, PROTOCOLO, ClienteMcp, ErroDeProtocolo, ErroMcp

URL = "http://127.0.0.1:7301/mcp"
TRACEPARENT = "00-" + "a" * 32 + "-" + "b" * 16 + "-01"


class ServidorFalso:
    """Grava cada request recebido e devolve, na ordem, as respostas ensaiadas."""

    def __init__(self) -> None:
        self.recebidos: list[httpx2.Request] = []
        self.respostas: list[httpx2.Response | Exception] = []

    def __call__(self, request: httpx2.Request) -> httpx2.Response:
        self.recebidos.append(request)
        resposta = self.respostas.pop(0)
        if isinstance(resposta, Exception):
            raise resposta
        return resposta


def resultado(result: dict) -> httpx2.Response:
    return httpx2.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})


def erro(status: int, code: int, message: str) -> httpx2.Response:
    return httpx2.Response(status, json={"jsonrpc": "2.0", "id": 1, "error": {"code": code, "message": message}})


def corpos(servidor: ServidorFalso) -> list[dict]:
    return [json.loads(request.content) for request in servidor.recebidos]


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def servidor() -> ServidorFalso:
    return ServidorFalso()


@pytest.fixture
async def cliente(servidor: ServidorFalso, anyio_backend: str) -> ClienteMcp:
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(servidor)) as http:
        yield ClienteMcp(URL, http)


async def test_envelope_e_headers_de_um_tools_list(cliente: ClienteMcp, servidor: ServidorFalso) -> None:
    servidor.respostas.append(resultado({"tools": [], "resultType": "complete"}))
    await cliente.listar_tools(traceparent=TRACEPARENT)

    request = servidor.recebidos[0]
    assert request.method == "POST"
    assert str(request.url) == URL
    assert request.headers["MCP-Protocol-Version"] == PROTOCOLO
    assert request.headers["Mcp-Method"] == "tools/list"
    assert "Mcp-Name" not in request.headers
    assert request.headers["Accept"] == "application/json, text/event-stream"
    assert request.headers["content-type"] == "application/json"
    assert corpos(servidor)[0] == {
        "jsonrpc": "2.0",
        "id": corpos(servidor)[0]["id"],
        "method": "tools/list",
        "params": {
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": PROTOCOLO,
                "io.modelcontextprotocol/clientInfo": CLIENTE,
                "io.modelcontextprotocol/clientCapabilities": CAPABILITIES,
                "traceparent": TRACEPARENT,
            }
        },
    }


async def test_sem_traceparent_o_campo_nao_vai_no_meta(cliente: ClienteMcp, servidor: ServidorFalso) -> None:
    servidor.respostas.append(resultado({}))
    await cliente.chamar("tools/list", {})
    assert "traceparent" not in corpos(servidor)[0]["params"]["_meta"]


def test_capability_e_somente_elicitation_em_form_mode() -> None:
    assert CAPABILITIES == {"elicitation": {"form": {}}}


@pytest.mark.parametrize(
    ("chamada", "nome_esperado", "result"),
    [
        (lambda cliente: cliente.chamar_tool("reservar_sala", {"sala": "sala-fusca"}), "reservar_sala", {}),
        (lambda cliente: cliente.ler_recurso("politica://uso"), "politica://uso", {"contents": [{"text": "x"}]}),
    ],
)
async def test_mcp_name_espelha_o_nome_do_corpo(
    cliente: ClienteMcp, servidor: ServidorFalso, chamada, nome_esperado: str, result: dict
) -> None:
    servidor.respostas.append(resultado(result))
    await chamada(cliente)
    request = servidor.recebidos[0]
    assert request.headers["Mcp-Name"] == nome_esperado
    assert request.headers["Mcp-Method"] == corpos(servidor)[0]["method"]


async def test_cada_request_tem_id_novo(cliente: ClienteMcp, servidor: ServidorFalso) -> None:
    servidor.respostas += [resultado({}), resultado({}), resultado({})]
    await cliente.chamar("ping", {})
    await cliente.chamar("tools/list", {})
    await cliente.chamar("tools/list", {})
    ids = [corpo["id"] for corpo in corpos(servidor)]
    assert len(set(ids)) == 3


async def test_retry_leva_input_responses_e_request_state(cliente: ClienteMcp, servidor: ServidorFalso) -> None:
    servidor.respostas += [resultado({}), resultado({})]
    await cliente.chamar_tool("reservar_sala", {"sala": "sala-garagem"})
    await cliente.chamar_tool(
        "reservar_sala",
        {"sala": "sala-garagem"},
        respostas={"escolha": {"action": "accept", "content": {"sala": "sala-fusca"}}},
        estado="v1.opaco",
    )
    primeira, retry = corpos(servidor)
    assert "inputResponses" not in primeira["params"]
    assert "requestState" not in primeira["params"]
    assert retry["params"]["inputResponses"] == {"escolha": {"action": "accept", "content": {"sala": "sala-fusca"}}}
    assert retry["params"]["requestState"] == "v1.opaco"
    assert retry["params"]["arguments"] == primeira["params"]["arguments"]
    assert retry["id"] != primeira["id"]


async def test_erro_de_json_rpc_vira_erro_de_protocolo(cliente: ClienteMcp, servidor: ServidorFalso) -> None:
    servidor.respostas.append(erro(400, -32021, "falta"))
    with pytest.raises(ErroDeProtocolo) as capturado:
        await cliente.chamar("tools/call", {"name": "x"}, nome="x")
    assert capturado.value.codigo == -32021
    assert capturado.value.mensagem == "falta"
    assert str(capturado.value) == "falta"


@pytest.mark.parametrize(
    "resposta",
    [
        httpx2.Response(406, text="Not Acceptable"),
        httpx2.Response(200, json={"jsonrpc": "2.0", "id": 1}),
        httpx2.Response(200, text="não é json"),
        httpx2.ConnectError("recusado"),
    ],
)
async def test_resposta_inutilizavel_vira_erro_mcp(
    cliente: ClienteMcp, servidor: ServidorFalso, resposta: httpx2.Response
) -> None:
    servidor.respostas.append(resposta)
    with pytest.raises(ErroMcp) as capturado:
        await cliente.chamar("tools/list", {})
    assert not isinstance(capturado.value, ErroDeProtocolo)


async def test_listar_tools_devolve_o_catalogo_por_nome(cliente: ClienteMcp, servidor: ServidorFalso) -> None:
    servidor.respostas.append(resultado({"tools": [{"name": "a"}, {"name": "b"}]}))
    assert list(await cliente.listar_tools()) == ["a", "b"]


async def test_ler_recurso_devolve_o_texto(cliente: ClienteMcp, servidor: ServidorFalso) -> None:
    servidor.respostas.append(resultado({"contents": [{"uri": "politica://uso", "text": "versao: 1"}]}))
    assert await cliente.ler_recurso("politica://uso") == "versao: 1"


@pytest.mark.parametrize(
    ("chamada", "result"),
    [
        (lambda cliente: cliente.listar_tools(), {"tools": "não é lista"}),
        (lambda cliente: cliente.listar_tools(), {}),
        (lambda cliente: cliente.ler_recurso("politica://uso"), {"contents": []}),
        (lambda cliente: cliente.ler_recurso("politica://uso"), {"contents": [{"uri": "x"}]}),
    ],
)
async def test_resultado_fora_do_esperado_vira_erro_mcp(
    cliente: ClienteMcp, servidor: ServidorFalso, chamada, result: dict
) -> None:
    servidor.respostas.append(resultado(result))
    with pytest.raises(ErroMcp):
        await chamada(cliente)
