"""O registro de cada request no stderr: uma linha por request, mesmo com entrada maliciosa."""

import io
import json

import pytest

from servidor_mcp.registro import RegistroDeRequests

RESULTADO_COMPLETO = b'{"jsonrpc":"2.0","id":1,"result":{"resultType":"complete"}}'


class Eco:
    """Aplicação ASGI que guarda o corpo que recebeu e responde com um corpo fixo."""

    def __init__(self, status: int = 200, corpo: bytes = RESULTADO_COMPLETO) -> None:
        self.status = status
        self.corpo_resposta = corpo
        self.corpo_recebido = b""

    async def __call__(self, scope, receive, send) -> None:
        while True:
            mensagem = await receive()
            if mensagem["type"] != "http.request":
                break
            self.corpo_recebido += mensagem.get("body", b"")
            if not mensagem.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": self.status, "headers": []})
        await send({"type": "http.response.body", "body": self.corpo_resposta, "more_body": False})


def pedido(**meta) -> bytes:
    params = {"name": "reservar_sala"}
    if meta:
        params["_meta"] = meta
    return json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": params}).encode()


async def registrar(aplicacao, corpo: bytes, pedacos: int = 1, scope: dict | None = None) -> str:
    """Passa um request pelo middleware e devolve o que ele escreveu no stderr."""
    saida = io.StringIO()
    fatias = [corpo[pos : pos + pedacos] for pos in range(0, len(corpo), pedacos)]
    mensagens: list[dict] = []

    async def receive():
        if fatias:
            return {"type": "http.request", "body": fatias.pop(0), "more_body": bool(fatias)}
        return {"type": "http.disconnect"}

    async def send(mensagem: dict) -> None:
        mensagens.append(mensagem)

    await RegistroDeRequests(aplicacao, saida)(
        {"type": "http", "method": "POST", "path": "/mcp", **(scope or {})}, receive, send
    )
    assert mensagens[-1]["body"] == aplicacao.corpo_resposta
    return saida.getvalue()


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def test_o_corpo_chega_inteiro_e_vira_uma_linha() -> None:
    eco = Eco()
    meta = {"io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}}, "traceparent": "00-abc-01"}
    linha = await registrar(eco, pedido(**meta), pedacos=5)
    assert eco.corpo_recebido == pedido(**meta)
    assert len(linha.splitlines()) == 1
    assert " mcp method=tools/call id=7" in linha
    assert 'traceparent=00-abc-01 capabilities={"elicitation":{"form":{}}} retry=não' in linha
    assert linha.endswith("status=200 resultado=complete\n")


async def test_request_fora_do_envelope_ainda_e_registrado() -> None:
    linha = await registrar(Eco(), pedido())
    assert "method=tools/call id=7 traceparent=- capabilities=- retry=não" in linha


async def test_retry_e_marcado() -> None:
    corpo = json.dumps({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"requestState": "v1.x"}}).encode()
    assert "id=8" in await registrar(Eco(), corpo)
    assert "retry=sim" in await registrar(Eco(), corpo)


@pytest.mark.parametrize(
    ("status", "resposta", "desfecho"),
    [
        (200, b'{"jsonrpc":"2.0","id":1,"result":{"resultType":"input_required"}}', "resultado=input_required"),
        (200, b'{"jsonrpc":"2.0","id":1,"result":{"resultType":"complete","isError":true}}', "resultado=erro_de_tool"),
        (400, b'{"jsonrpc":"2.0","id":1,"error":{"code":-32021,"message":"x"}}', "status=400 resultado=erro -32021"),
        (406, b"Not Acceptable", "status=406 resultado=-"),
    ],
)
async def test_desfecho_da_resposta(status: int, resposta: bytes, desfecho: str) -> None:
    assert desfecho in await registrar(Eco(status, resposta), pedido())


async def test_corpo_que_nao_e_json_registra_a_rota_http() -> None:
    linha = await registrar(Eco(406, b""), b"<html>", scope={"method": "GET", "path": "/mcp"})
    assert "method=GET /mcp id=- traceparent=- capabilities=- retry=- status=406 resultado=-" in linha


async def test_caractere_de_controle_do_cliente_nao_cria_outra_linha() -> None:
    forjado = {"traceparent": "x\n2026-01-01T00:00:00 mcp method=tools/call id=falso"}
    corpo = pedido(**forjado).replace(b'"id": 7', b'"id": "7\\u0007"')
    linha = await registrar(Eco(), corpo)
    assert len(linha.splitlines()) == 1
    assert "traceparent=x\\x0a2026-01-01T00:00:00" in linha
    assert "id=7\\x07" in linha


async def test_falha_da_aplicacao_ainda_deixa_o_registro() -> None:
    class Quebra(Eco):
        async def __call__(self, scope, receive, send) -> None:
            raise RuntimeError("bug")

    saida = io.StringIO()
    recebeu = False

    async def receive():
        nonlocal recebeu
        recebeu = not recebeu
        return (
            {"type": "http.request", "body": pedido(), "more_body": False} if recebeu else {"type": "http.disconnect"}
        )

    async def send(mensagem: dict) -> None:
        raise AssertionError("a aplicação quebrou antes de responder")

    with pytest.raises(RuntimeError):
        await RegistroDeRequests(Quebra(), saida)({"type": "http", "method": "POST", "path": "/mcp"}, receive, send)
    assert saida.getvalue().count("\n") == 1
    assert "method=tools/call" in saida.getvalue()
    assert "status=- resultado=-" in saida.getvalue()


async def test_scope_que_nao_e_http_passa_direto() -> None:
    chamados = []

    async def app(scope, receive, send) -> None:
        chamados.append(scope["type"])

    saida = io.StringIO()
    await RegistroDeRequests(app, saida)({"type": "lifespan"}, None, None)
    assert chamados == ["lifespan"]
    assert saida.getvalue() == ""


async def test_corpo_acima_do_limite_e_recusado_sem_chegar_a_aplicacao(monkeypatch: pytest.MonkeyPatch) -> None:
    import servidor_mcp.registro as modulo

    monkeypatch.setattr(modulo, "LIMITE_DO_CORPO", 16)

    class Nunca(Eco):
        async def __call__(self, scope, receive, send) -> None:
            raise AssertionError("a aplicação não deveria rodar")

    saida = io.StringIO()
    entregue = 0

    async def receive():
        nonlocal entregue
        entregue += 1
        if entregue == 1:
            return {"type": "http.request", "body": b"0123456789", "more_body": True}
        if entregue == 2:
            return {"type": "http.request", "body": b"abcdefg", "more_body": False}
        return {"type": "http.disconnect"}

    mensagens: list[dict] = []

    async def send(mensagem: dict) -> None:
        mensagens.append(mensagem)

    await RegistroDeRequests(Nunca(), saida)({"type": "http", "method": "POST", "path": "/mcp"}, receive, send)
    assert [mensagem["status"] for mensagem in mensagens if mensagem["type"] == "http.response.start"] == [413]
    assert entregue == 2
    assert saida.getvalue().count("\n") == 1
    assert "method=POST /mcp id=- traceparent=- capabilities=- retry=- status=413 resultado=-" in saida.getvalue()


async def test_corpo_no_limite_e_entregue_inteiro(monkeypatch: pytest.MonkeyPatch) -> None:
    import servidor_mcp.registro as modulo

    monkeypatch.setattr(modulo, "LIMITE_DO_CORPO", 10)
    eco = Eco()
    linha = await registrar(eco, b"0123456789", pedacos=3)
    assert eco.corpo_recebido == b"0123456789"
    assert "status=200" in linha


async def test_json_muito_aninhado_nao_escapa_e_ainda_e_registrado() -> None:
    linha = await registrar(Eco(400, b'{"error":{"code":-32700}}'), b"[" * 5000 + b"]" * 5000)
    assert len(linha.splitlines()) == 1
    assert "method=POST /mcp" in linha and "resultado=erro -32700" in linha


async def test_campo_longo_e_truncado_e_controles_unicode_sao_neutralizados() -> None:
    metodo = "tools/call\u0085\u2028\u202e"
    corpo = json.dumps({"jsonrpc": "2.0", "id": "x" * 5_000, "method": metodo}).encode()
    linha = await registrar(Eco(400, b""), corpo)
    assert len(linha.splitlines()) == 1
    assert len(linha) < 600
    assert "id=" + "x" * 200 + "…" in linha
    assert "\u0085\u2028\u202e" not in linha
    assert "method=tools/call\\x85\\u2028\\u202e" in linha
