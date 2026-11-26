"""O endpoint A2A: Agent Card, `SendMessage` e `GetTask` em JSON-RPC, e os erros do binding."""

import json
import time
from pathlib import Path

import pytest
from apoio import PEDIDO, McpFalso, pedindo_escolha, reserva_feita, traceparents
from starlette.testclient import TestClient

from agente_central.a2a import criar_aplicacao
from agente_central.tarefas import Agente

CARTAO_DE_REFERENCIA = Path(__file__).resolve().parents[2] / "exemplos" / "wire" / "07-a2a-agent-card.json"
URL_BASE = "http://localhost:7300"
DESCRICAO = "Reserva salas de reunião da Hill Valley Tech."


def cliente_com(mcp: McpFalso, url_base: str = URL_BASE) -> TestClient:
    # O TestClient manda `Host: testserver` por padrão; a base precisa ser loopback.
    app = criar_aplicacao("http://127.0.0.1:7301/mcp", url_base)
    app.state.agente = Agente(mcp)
    return TestClient(app, base_url=URL_BASE)


def rpc(client: TestClient, metodo: str, params: dict, headers: dict | None = None):
    corpo = {"jsonrpc": "2.0", "id": "req-1", "method": metodo, "params": params}
    return client.post("/a2a", json=corpo, headers=headers)


def enviar(client: TestClient, texto: str, task_id: str | None = None, headers: dict | None = None):
    mensagem = {"messageId": "msg-1", "role": "ROLE_USER", "parts": [{"text": texto}]}
    if task_id is not None:
        mensagem["taskId"] = task_id
    return rpc(client, "SendMessage", {"message": mensagem}, headers)


def test_o_cartao_tem_a_forma_e_os_campos_do_exemplo_de_wire() -> None:
    client = cliente_com(McpFalso())
    resposta = client.get("/.well-known/agent-card.json")
    esperado = json.loads(CARTAO_DE_REFERENCIA.read_text())["response"]["body"]
    assert resposta.status_code == 200
    assert resposta.json() == {
        **esperado,
        "description": DESCRICAO,
        "supportedInterfaces": [{"url": f"{URL_BASE}/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
    }


def test_o_cartao_anuncia_a_url_base_configurada() -> None:
    cartao = cliente_com(McpFalso(), "http://127.0.0.1:7300").get("/.well-known/agent-card.json").json()
    assert cartao["supportedInterfaces"][0]["url"] == "http://127.0.0.1:7300/a2a"


def test_send_message_com_sala_livre_devolve_a_task_concluida() -> None:
    client = cliente_com(McpFalso(reserva_feita()))
    resposta = enviar(client, PEDIDO)
    assert resposta.status_code == 200
    corpo = resposta.json()
    assert corpo == {"jsonrpc": "2.0", "id": "req-1", "result": {"task": corpo["result"]["task"]}}
    assert corpo["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
    assert corpo["result"]["task"]["artifacts"][0]["name"] == "reserva"


def test_conflito_pausa_e_get_task_devolve_a_task_pausada_sem_o_request_state() -> None:
    client = cliente_com(McpFalso(pedindo_escolha(["sala-fusca", "sala-mirante"], "v1.segredo-opaco")))
    pausada = enviar(client, PEDIDO).json()["result"]["task"]
    assert pausada["status"]["state"] == "TASK_STATE_INPUT_REQUIRED"
    assert pausada["status"]["message"]["parts"][0]["text"] == "alternativas: sala-fusca, sala-mirante"

    resposta = rpc(client, "GetTask", {"id": pausada["id"]})

    assert resposta.json() == {"jsonrpc": "2.0", "id": "req-1", "result": {"task": pausada}}


def test_mensagem_em_task_terminal_e_recusada_com_o_codigo_do_a2a() -> None:
    client = cliente_com(McpFalso(reserva_feita()))
    tarefa = enviar(client, PEDIDO).json()["result"]["task"]
    resposta = enviar(client, "escolha=sala-fusca", tarefa["id"])
    assert resposta.status_code == 200
    erro = resposta.json()
    assert erro["id"] == "req-1"
    assert erro["error"]["code"] == -32004
    assert "terminal" in erro["error"]["message"]
    assert erro["error"]["data"] == [
        {
            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
            "reason": "TASK_IN_TERMINAL_STATE",
            "domain": "a2a-protocol.org",
            "metadata": {"taskId": tarefa["id"]},
        }
    ]


@pytest.mark.parametrize(
    ("metodo", "params", "codigo", "motivo"),
    [
        ("GetTask", {"id": "task-nao-existe"}, -32001, "TASK_NOT_FOUND"),
        ("GetTask", {}, -32602, "INVALID_PARAMS"),
        ("GetTask", {"id": "x", "historyLength": -1}, -32602, "INVALID_PARAMS"),
        ("SendMessage", {}, -32602, "INVALID_PARAMS"),
        (
            "SendMessage",
            {"message": {"messageId": "m", "role": "ROLE_USER", "parts": [{"raw": "AAAA"}]}},
            -32005,
            "CONTENT_TYPE_NOT_SUPPORTED",
        ),
        ("CancelTask", {"id": "x"}, -32601, "METHOD_NOT_FOUND"),
    ],
)
def test_erros_do_binding(metodo: str, params: dict, codigo: int, motivo: str) -> None:
    resposta = rpc(cliente_com(McpFalso()), metodo, params)
    assert resposta.status_code == 200
    erro = resposta.json()["error"]
    assert erro["code"] == codigo
    if codigo != -32601:
        assert erro["data"][0]["reason"] == motivo


def test_json_invalido_devolve_erro_de_parse() -> None:
    resposta = cliente_com(McpFalso()).post("/a2a", content="{", headers={"content-type": "application/json"})
    assert (resposta.status_code, resposta.json()["error"]["code"]) == (400, -32700)


def test_envelope_fora_do_json_rpc_devolve_erro_de_request() -> None:
    client = cliente_com(McpFalso())
    resposta = client.post("/a2a", json={"method": "SendMessage"})
    assert (resposta.status_code, resposta.json()["error"]["code"]) == (400, -32600)
    assert client.post("/a2a", json=["não é um objeto"]).status_code == 400


def test_notificacao_nao_tem_resposta() -> None:
    resposta = cliente_com(McpFalso()).post("/a2a", json={"jsonrpc": "2.0", "method": "ping"})
    assert (resposta.status_code, resposta.content) == (204, b"")


def test_get_no_endpoint_a2a_nao_e_aceito() -> None:
    assert cliente_com(McpFalso()).get("/a2a").status_code == 405


def test_traceparent_do_header_vai_ate_os_requests_mcp() -> None:
    mcp = McpFalso(reserva_feita())
    trace_id = "9" * 32
    enviar(cliente_com(mcp), PEDIDO, headers={"traceparent": f"00-{trace_id}-{'8' * 16}-01"})
    assert [traco.split("-")[1] for traco in traceparents(mcp)] == [trace_id] * 3


def test_sem_traceparent_no_header_os_requests_mcp_nao_levam_um() -> None:
    mcp = McpFalso(reserva_feita())
    enviar(cliente_com(mcp), PEDIDO)
    assert traceparents(mcp) == [None, None, None]


def test_return_immediately_sem_segundo_plano_espera_a_task_terminar() -> None:
    client = cliente_com(McpFalso(reserva_feita()))
    params = {
        "message": {"messageId": "m", "role": "ROLE_USER", "parts": [{"text": PEDIDO}]},
        "configuration": {"returnImmediately": True},
    }
    resposta = rpc(client, "SendMessage", params)
    assert resposta.json()["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"


def test_a_aplicacao_sobe_com_o_lifespan_e_o_cartao() -> None:
    with TestClient(criar_aplicacao("http://127.0.0.1:7301/mcp", URL_BASE), base_url=URL_BASE) as client:
        assert isinstance(client.app.state.agente, Agente)
        assert client.get("/.well-known/agent-card.json").status_code == 200


def texto_do_status(tarefa: dict) -> str:
    return " ".join(parte["text"] for parte in tarefa["status"].get("message", {}).get("parts", []))


def test_com_o_task_group_real_servidor_mcp_fora_do_ar_falha_a_task() -> None:
    # Porta 9: nenhum servidor MCP escuta ali, então a conexão é recusada na hora.
    with TestClient(criar_aplicacao("http://127.0.0.1:9/mcp", URL_BASE), base_url=URL_BASE) as client:
        tarefa = enviar(client, PEDIDO).json()["result"]["task"]
        assert tarefa["status"]["state"] == "TASK_STATE_FAILED"
        assert "Falha ao falar com o servidor MCP" in texto_do_status(tarefa)


def test_return_immediately_em_segundo_plano_termina_a_task() -> None:
    with TestClient(criar_aplicacao("http://127.0.0.1:9/mcp", URL_BASE), base_url=URL_BASE) as client:
        params = {
            "message": {"messageId": "m", "role": "ROLE_USER", "parts": [{"text": PEDIDO}]},
            "configuration": {"returnImmediately": True},
        }
        tarefa = rpc(client, "SendMessage", params).json()["result"]["task"]
        assert tarefa["status"]["state"] == "TASK_STATE_SUBMITTED"
        for _ in range(200):
            tarefa = rpc(client, "GetTask", {"id": tarefa["id"]}).json()["result"]["task"]
            if tarefa["status"]["state"] not in ("TASK_STATE_SUBMITTED", "TASK_STATE_WORKING"):
                break
            time.sleep(0.02)
        assert tarefa["status"]["state"] == "TASK_STATE_FAILED"


def test_surrogate_isolado_no_json_nao_derruba_a_resposta() -> None:
    # Um escape `\ud800` é JSON válido, mas não é Unicode: não pode virar um erro 500.
    client = cliente_com(McpFalso(reserva_feita()))
    corpo = {
        "jsonrpc": "2.0",
        "id": "\ud800",
        "method": "SendMessage",
        "params": {
            "message": {
                "messageId": "msg\ud800",
                "role": "ROLE_USER",
                "parts": [{"text": PEDIDO.replace("responsavel=Marty", "responsavel=Doc\ud800")}],
            }
        },
    }
    resposta = client.post("/a2a", content=json.dumps(corpo).encode(), headers={"Content-Type": "application/json"})
    assert resposta.status_code == 200
    lido = json.loads(resposta.content)
    assert lido["id"] == "\ud800"
    assert lido["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"
    assert lido["result"]["task"]["history"][0]["messageId"] == "msg\ud800"


def test_json_muito_aninhado_e_recusado_com_400() -> None:
    resposta = cliente_com(McpFalso()).post(
        "/a2a", content="[" * 5000 + "]" * 5000, headers={"Content-Type": "application/json"}
    )
    # No Python 3.10 o aninhamento estoura a recursão (erro de parse); do 3.12 em diante ele é
    # lido e recusado por não ser um envelope. Nos dois casos é um 400 de JSON-RPC.
    assert resposta.status_code == 400
    assert resposta.json()["error"]["code"] in (-32700, -32600)


def pedido_json_rpc() -> dict:
    return {
        "jsonrpc": "2.0",
        "id": "req-1",
        "method": "SendMessage",
        "params": {"message": {"messageId": "msg-1", "role": "ROLE_USER", "parts": [{"text": PEDIDO}]}},
    }


def test_content_type_que_nao_e_json_e_recusado_sem_abrir_task() -> None:
    mcp = McpFalso(reserva_feita())
    client = cliente_com(mcp)
    resposta = client.post("/a2a", content=json.dumps(pedido_json_rpc()), headers={"Content-Type": "text/plain"})
    assert resposta.status_code == 415
    assert mcp.chamadas == []


def test_content_type_json_com_charset_e_aceito() -> None:
    client = cliente_com(McpFalso(reserva_feita()))
    resposta = client.post("/a2a", json=pedido_json_rpc(), headers={"Content-Type": "application/json; charset=utf-8"})
    assert resposta.json()["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"


@pytest.mark.parametrize("origin", ["https://evil.example", "http://localhost.evil.example", "null"])
def test_origin_que_nao_e_loopback_e_recusado(origin: str) -> None:
    mcp = McpFalso(reserva_feita())
    resposta = cliente_com(mcp).post("/a2a", json=pedido_json_rpc(), headers={"Origin": origin})
    assert (resposta.status_code, mcp.chamadas) == (403, [])


@pytest.mark.parametrize("origin", [None, "http://localhost:7300", "http://127.0.0.1:7300", "http://[::1]:7300"])
def test_origin_loopback_ou_ausente_e_aceito(origin: str | None) -> None:
    client = cliente_com(McpFalso(reserva_feita()))
    resposta = client.post("/a2a", json=pedido_json_rpc(), headers={"Origin": origin} if origin else {})
    assert resposta.json()["result"]["task"]["status"]["state"] == "TASK_STATE_COMPLETED"


def test_host_que_nao_e_loopback_e_recusado() -> None:
    # DNS rebinding: a página do atacante faz o nome dele resolver para 127.0.0.1.
    mcp = McpFalso(reserva_feita())
    client = TestClient(
        criar_aplicacao("http://127.0.0.1:7301/mcp", URL_BASE, host="127.0.0.1"), base_url="http://evil.example:7300"
    )
    client.app.state.agente = Agente(mcp)
    resposta = client.post("/a2a", json=pedido_json_rpc())
    assert (resposta.status_code, mcp.chamadas) == (421, [])
    assert client.get("/.well-known/agent-card.json").status_code == 200


def test_agente_fora_do_loopback_nao_valida_o_host() -> None:
    client = TestClient(
        criar_aplicacao("http://127.0.0.1:7301/mcp", URL_BASE, host="0.0.0.0"), base_url="http://agente.interno:7300"
    )
    client.app.state.agente = Agente(McpFalso(reserva_feita()))
    assert client.post("/a2a", json=pedido_json_rpc()).status_code == 200


def test_corpo_acima_do_limite_e_recusado() -> None:
    mcp = McpFalso()
    corpo = pedido_json_rpc()
    corpo["params"]["message"]["parts"][0]["text"] = "a" * (2 * 1024 * 1024)
    resposta = cliente_com(mcp).post("/a2a", content=json.dumps(corpo), headers={"Content-Type": "application/json"})
    assert (resposta.status_code, mcp.chamadas) == (413, [])
