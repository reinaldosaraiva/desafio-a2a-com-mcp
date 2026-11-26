"""O servidor MCP de ponta a ponta, em processo: tools, erros de protocolo e o ciclo de MRTR.

Sobe o app real do SDK com o Starlette TestClient. Cada `with servidor(...)` é
um processo: a agenda nasce de novo a partir de `dados/`, como num restart.
"""

import io
import json
import secrets
from collections.abc import Iterator
from contextlib import contextmanager

import pytest
from starlette.testclient import TestClient

from servidor_mcp import __main__ as entrada
from servidor_mcp.registro import RegistroDeRequests
from servidor_mcp.regras import Agenda
from servidor_mcp.servidor import DADOS, criar_servidor, ler_politica

PROTOCOLO = "2026-07-28"
CHAVE = "chave-de-teste-com-trinta-e-dois-bytes-ou-mais"
OUTRA_CHAVE = "outra-chave-de-teste-com-trinta-e-dois-bytes-ou-mais"
COM_ELICITATION = {"elicitation": {"form": {}}}
DIA = "2026-11-03"


def h(hora: str, dia: str = DIA) -> str:
    return f"{dia}T{hora}:00-03:00"


@contextmanager
def servidor(chave: str = CHAVE, saida: io.StringIO | None = None) -> Iterator[TestClient]:
    """Um processo do servidor MCP, com a agenda recém-carregada do starter."""
    mcp = criar_servidor(Agenda.carregar(DADOS), ler_politica(), chave)
    app = mcp.streamable_http_app(streamable_http_path="/mcp", json_response=True, stateless_http=True)
    with TestClient(RegistroDeRequests(app, saida), base_url="http://127.0.0.1:7301") as client:
        yield client


def mcp(
    client: TestClient,
    metodo: str,
    params: dict,
    nome: str | None = None,
    capabilities: dict | None = COM_ELICITATION,
    omitir: str | None = None,
    header: str | None = None,
    versao: str | None = None,
    traceparent: str | None = None,
) -> tuple[int, dict]:
    """Um request como o validador manda: envelope em `_meta` e headers espelhados."""
    meta: dict = {
        "io.modelcontextprotocol/protocolVersion": versao or PROTOCOLO,
        "io.modelcontextprotocol/clientCapabilities": capabilities,
    }
    if omitir:
        meta.pop(omitir)
    if traceparent:
        meta["traceparent"] = traceparent
    cabecalhos = {"MCP-Protocol-Version": versao or PROTOCOLO, "Mcp-Method": metodo}
    if header == "metodo":
        cabecalhos["Mcp-Method"] = "tools/list"
    if nome is not None:
        cabecalhos["Mcp-Name"] = "outra_tool" if header == "nome" else nome
    corpo = {"jsonrpc": "2.0", "id": secrets.token_hex(4), "method": metodo, "params": {**params, "_meta": meta}}
    resposta = client.post("/mcp", json=corpo, headers=cabecalhos)
    return resposta.status_code, resposta.json()


def reservar(client: TestClient, sala: str, inicio: str, fim: str, responsavel: str = "Validador", **opcoes):
    return mcp(
        client,
        "tools/call",
        {
            "name": "reservar_sala",
            "arguments": {"sala": sala, "inicio": inicio, "fim": fim, "responsavel": responsavel},
        },
        "reservar_sala",
        **opcoes,
    )


def pausa_de(corpo: dict) -> tuple[str, dict, str]:
    """A chave, o pedido de elicitation e o requestState de um `input_required`."""
    resultado = corpo["result"]
    assert resultado["resultType"] == "input_required"
    [(chave, pedido)] = resultado["inputRequests"].items()
    return chave, pedido, resultado["requestState"]


def retomar(
    client: TestClient,
    sala: str,
    inicio: str,
    fim: str,
    chave: str,
    resposta: dict,
    estado: str,
    responsavel: str = "Validador",
    **opcoes,
):
    """Repete o pedido original, com a resposta à elicitation e o requestState ecoado."""
    params = {
        "name": "reservar_sala",
        "arguments": {"sala": sala, "inicio": inicio, "fim": fim, "responsavel": responsavel},
        "inputResponses": {chave: resposta},
        "requestState": estado,
    }
    return mcp(client, "tools/call", params, "reservar_sala", **opcoes)


def texto(resultado: dict) -> str:
    return " ".join(parte["text"] for parte in resultado.get("content", []))


def test_tools_list_com_schema_de_entrada_e_de_saida() -> None:
    with servidor() as client:
        _, corpo = mcp(client, "tools/list", {})
    ferramentas = {ferramenta["name"]: ferramenta for ferramenta in corpo["result"]["tools"]}
    assert set(ferramentas) == {"listar_salas", "consultar_disponibilidade", "reservar_sala"}
    assert all(ferramenta["inputSchema"]["type"] == "object" for ferramenta in ferramentas.values())
    assert set(ferramentas["reservar_sala"]["inputSchema"]["required"]) == {"sala", "inicio", "fim", "responsavel"}
    assert ferramentas["listar_salas"]["outputSchema"]["properties"]["salas"]["type"] == "array"
    assert ferramentas["reservar_sala"]["outputSchema"]["properties"]["politica"]["anyOf"][0] == {"type": "string"}


def test_listar_salas_em_estruturado_e_em_texto() -> None:
    with servidor() as client:
        _, corpo = mcp(client, "tools/call", {"name": "listar_salas", "arguments": {}}, "listar_salas")
    resultado = corpo["result"]
    assert resultado["structuredContent"]["salas"][0] == {
        "id": "sala-aquario",
        "nome": "Aquario",
        "capacidade": 4,
        "recursos": ["tv"],
    }
    assert json.loads(texto(resultado)) == resultado["structuredContent"]


def test_o_resource_devolve_a_politica_com_o_mime_type() -> None:
    with servidor() as client:
        _, corpo = mcp(client, "resources/read", {"uri": "politica://uso"}, "politica://uso")
    conteudo = corpo["result"]["contents"][0]
    assert (conteudo["uri"], conteudo["mimeType"]) == ("politica://uso", "text/markdown")
    assert conteudo["text"] == ler_politica()


@pytest.mark.parametrize(
    ("opcoes", "codigo"),
    [
        ({"omitir": "io.modelcontextprotocol/protocolVersion"}, -32602),
        ({"omitir": "io.modelcontextprotocol/clientCapabilities"}, -32602),
        ({"header": "metodo"}, -32020),
        ({"header": "nome"}, -32020),
        ({"versao": "2099-01-01"}, -32022),
    ],
)
def test_rejeicoes_de_protocolo(opcoes: dict, codigo: int) -> None:
    with servidor() as client:
        status, corpo = mcp(client, "tools/call", {"name": "listar_salas"}, "listar_salas", **opcoes)
    assert (status, corpo["error"]["code"]) == (400, codigo)


def test_resource_inexistente_e_tool_inexistente() -> None:
    with servidor() as client:
        status, corpo = mcp(client, "resources/read", {"uri": "politica://x"}, "politica://x")
        assert (status, corpo["error"]["code"]) == (400, -32602)
        _, corpo = mcp(client, "tools/call", {"name": "voar_delorean"}, "voar_delorean")
    assert corpo["result"]["isError"] is True


@pytest.mark.parametrize(
    ("sala", "inicio", "fim", "mensagem"),
    [
        ("sala-delorean", "09:00", "10:00", "Sala inexistente: sala-delorean"),
        ("sala-aquario", "07:00", "08:00", "Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"),
        ("sala-aquario", "09:00", "12:00", "Duracao acima do limite: a politica permite no maximo 2 horas"),
        ("sala-aquario", "10:00", "09:00", "Intervalo invalido: fim deve ser posterior a inicio"),
    ],
)
def test_erros_de_execucao_com_a_mensagem_exata(sala: str, inicio: str, fim: str, mensagem: str) -> None:
    with servidor() as client:
        for ferramenta in ("reservar_sala", "consultar_disponibilidade"):
            argumentos = {"sala": sala, "inicio": h(inicio), "fim": h(fim)}
            if ferramenta == "reservar_sala":
                argumentos["responsavel"] = "Doc"
            _, corpo = mcp(client, "tools/call", {"name": ferramenta, "arguments": argumentos}, ferramenta)
            resultado = corpo["result"]
            assert resultado["isError"] is True and mensagem in texto(resultado), ferramenta


def test_a_consulta_diz_se_esta_livre_e_quais_reservas_conflitam() -> None:
    with servidor() as client:
        _, ocupada = mcp(
            client,
            "tools/call",
            {
                "name": "consultar_disponibilidade",
                "arguments": {"sala": "sala-garagem", "inicio": h("14:00"), "fim": h("15:00")},
            },
            "consultar_disponibilidade",
        )
        _, livre = mcp(
            client,
            "tools/call",
            {
                "name": "consultar_disponibilidade",
                "arguments": {"sala": "sala-aquario", "inicio": h("08:00"), "fim": h("10:00")},
            },
            "consultar_disponibilidade",
        )
    assert ocupada["result"]["structuredContent"] == {
        "sala": "sala-garagem",
        "livre": False,
        "conflitos": [
            {
                "id": "res-0001",
                "inicio": h("14:00"),
                "fim": h("15:00"),
                "responsavel": "Marty",
            }
        ],
    }
    assert livre["result"]["structuredContent"] == {"sala": "sala-aquario", "livre": True, "conflitos": []}


def test_ciclo_completo_de_mrtr_na_reserva() -> None:
    with servidor() as client:
        _, corpo = reservar(
            client, "sala-garagem", h("14:00"), h("15:00"), traceparent="00-" + "a" * 32 + "-" + "b" * 16 + "-01"
        )
        chave, pedido, estado = pausa_de(corpo)
        assert pedido["method"] == "elicitation/create"
        assert pedido["params"]["mode"] == "form"
        assert pedido["params"]["requestedSchema"]["properties"]["sala"]["enum"] == ["sala-fusca", "sala-mirante"]
        assert estado.startswith("v1.")

        aceita = {"action": "accept", "content": {"sala": "sala-fusca"}}

        status, sem_capability = reservar(client, "sala-garagem", h("14:00"), h("15:00"), capabilities={})
        assert (status, sem_capability["error"]["code"]) == (400, -32021)
        assert sem_capability["error"]["data"] == {"requiredCapabilities": {"elicitation": {"form": {}}}}

        status, adulterado = retomar(
            client, "sala-garagem", h("14:00"), h("15:00"), chave, aceita, estado[:-6] + "AAAAAA"
        )
        assert (status, adulterado["error"]["code"]) == (400, -32602)

        status, divergente = retomar(client, "sala-mirante", h("13:00"), h("14:00"), chave, aceita, estado)
        assert (status, divergente["error"]["code"]) == (400, -32602)

        status, concluida = retomar(client, "sala-garagem", h("14:00"), h("15:00"), chave, aceita, estado)
    assert status == 200
    assert concluida["result"]["resultType"] == "complete"
    assert concluida["result"]["isError"] is False
    assert concluida["result"]["structuredContent"] == {
        "reserva": "res-0003",
        "reservado": True,
        "sala": "sala-fusca",
        "inicio": h("14:00"),
        "fim": h("15:00"),
        "responsavel": "Validador",
        "politica": "2026-11-01",
        "motivo": None,
    }


def test_recusa_encerra_sem_reservar() -> None:
    with servidor() as client:
        _, corpo = reservar(client, "sala-fusca", h("16:00"), h("17:00"))
        chave, pedido, estado = pausa_de(corpo)
        assert pedido["params"]["requestedSchema"]["properties"]["sala"]["enum"] == ["sala-garagem", "sala-mirante"]
        for acao in ("decline", "cancel"):
            _, recusada = retomar(client, "sala-fusca", h("16:00"), h("17:00"), chave, {"action": acao}, estado)
            resultado = recusada["result"]
            assert resultado["resultType"] == "complete" and resultado["isError"] is False
            assert resultado["structuredContent"]["reservado"] is False
        # Depois de duas recusas a sala pedida segue livre, e a pergunta é a mesma.
        chave2, pedido2, _ = pausa_de(reservar(client, "sala-fusca", h("16:00"), h("17:00"))[1])
        assert (chave2, pedido2) == (chave, pedido)


def test_conflito_sem_alternativa_nao_pergunta() -> None:
    with servidor() as client:
        reservar(client, "sala-mirante", h("11:00"), h("12:00"))
        _, corpo = reservar(client, "sala-mirante", h("11:00"), h("12:00"))
    resultado = corpo["result"]
    assert resultado["resultType"] == "complete" and resultado["isError"] is True
    assert texto(resultado).endswith("Sem alternativas disponiveis no intervalo")


def test_o_request_state_sobrevive_a_um_restart_com_a_mesma_chave() -> None:
    with servidor() as primeiro:
        chave, _, estado = pausa_de(reservar(primeiro, "sala-garagem", h("14:00"), h("15:00"))[1])
    with servidor() as segundo:
        _, concluida = retomar(
            segundo,
            "sala-garagem",
            h("14:00"),
            h("15:00"),
            chave,
            {"action": "accept", "content": {"sala": "sala-mirante"}},
            estado,
        )
    assert concluida["result"]["structuredContent"]["sala"] == "sala-mirante"
    with servidor(OUTRA_CHAVE) as estranho:
        status, recusado = retomar(
            estranho, "sala-garagem", h("14:00"), h("15:00"), chave, {"action": "decline"}, estado
        )
    assert (status, recusado["error"]["code"]) == (400, -32602)


def test_a_resposta_do_cliente_vale_mesmo_se_o_conflito_sumir() -> None:
    # O conflito nasce de uma reserva feita em memória, que um restart apaga.
    with servidor() as primeiro:
        _, feita = reservar(primeiro, "sala-garagem", h("10:00", "2026-11-04"), h("11:00", "2026-11-04"), "Ocupante")
        assert feita["result"]["structuredContent"]["reservado"] is True
        chave, _, estado = pausa_de(
            reservar(primeiro, "sala-garagem", h("10:00", "2026-11-04"), h("11:00", "2026-11-04"), "Doc")[1]
        )

    with servidor() as segundo:
        _, recusada = retomar(
            segundo,
            "sala-garagem",
            h("10:00", "2026-11-04"),
            h("11:00", "2026-11-04"),
            chave,
            {"action": "decline"},
            estado,
            responsavel="Doc",
        )
        assert recusada["result"]["resultType"] == "complete"
        assert recusada["result"]["isError"] is False
        assert recusada["result"]["structuredContent"]["reservado"] is False

        _, na_escolhida = retomar(
            segundo,
            "sala-garagem",
            h("10:00", "2026-11-04"),
            h("11:00", "2026-11-04"),
            chave,
            {"action": "accept", "content": {"sala": "sala-fusca"}},
            estado,
            responsavel="Doc",
        )
        assert na_escolhida["result"]["structuredContent"]["sala"] == "sala-fusca"

        # Só o pedido original, sem resposta, reserva a sala pedida, que voltou a ficar livre.
        _, direto = reservar(segundo, "sala-garagem", h("10:00", "2026-11-04"), h("11:00", "2026-11-04"), "Doc")
        assert direto["result"]["structuredContent"]["sala"] == "sala-garagem"


def test_a_resposta_sem_a_sala_e_um_erro_de_tool() -> None:
    with servidor() as primeiro:
        reservar(primeiro, "sala-garagem", h("10:00", "2026-11-04"), h("11:00", "2026-11-04"), "Ocupante")
        chave, _, estado = pausa_de(
            reservar(primeiro, "sala-garagem", h("10:00", "2026-11-04"), h("11:00", "2026-11-04"), "Doc")[1]
        )
    with servidor() as segundo:
        _, sem_sala = retomar(
            segundo,
            "sala-garagem",
            h("10:00", "2026-11-04"),
            h("11:00", "2026-11-04"),
            chave,
            {"action": "accept", "content": {}},
            estado,
            responsavel="Doc",
        )
    assert sem_sala["result"]["isError"] is True
    assert "Resposta de escolha sem a sala" in texto(sem_sala["result"])


def test_cada_request_fica_registrado_no_stderr_com_metodo_id_e_traceparent() -> None:
    log = io.StringIO()
    traceparent = "00-" + "c" * 32 + "-" + "d" * 16 + "-01"
    with servidor(saida=log) as client:
        reservar(client, "sala-garagem", h("14:00"), h("15:00"), traceparent=traceparent)
        mcp(client, "tools/list", {}, omitir="io.modelcontextprotocol/protocolVersion")
    linhas = log.getvalue().splitlines()
    assert len(linhas) == 2
    assert "method=tools/call" in linhas[0] and f"traceparent={traceparent}" in linhas[0]
    assert "resultado=input_required" in linhas[0]
    assert "method=tools/list" in linhas[1] and "status=400 resultado=erro -32602" in linhas[1]


def test_o_servidor_de_subida_monta_a_mesma_aplicacao() -> None:
    with TestClient(entrada.montar_aplicacao(CHAVE, "127.0.0.1"), base_url="http://localhost:7301") as client:
        _, corpo = mcp(client, "tools/list", {})
    assert {ferramenta["name"] for ferramenta in corpo["result"]["tools"]} == {
        "listar_salas",
        "consultar_disponibilidade",
        "reservar_sala",
    }


@pytest.mark.parametrize("valor", ["", "curto", "x" * 31, "é" * 16])
def test_a_chave_precisa_vir_do_ambiente_com_trinta_e_dois_bytes(monkeypatch: pytest.MonkeyPatch, valor: str) -> None:
    # "é" são 2 bytes em UTF-8 cada: 16 deles dão 32 bytes. Abaixo disso o servidor não sobe.
    monkeypatch.setenv("REQUEST_STATE_SECRET", valor)
    if len(valor.encode()) >= 32:
        assert entrada.chave_do_request_state() == valor
    else:
        with pytest.raises(SystemExit, match="REQUEST_STATE_SECRET"):
            entrada.chave_do_request_state()


def test_sem_a_chave_o_servidor_nao_sobe(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("REQUEST_STATE_SECRET", raising=False)
    with pytest.raises(SystemExit, match="python3 -c"):
        entrada.chave_do_request_state()


def test_resposta_ainda_valida_conclui_mesmo_se_o_restart_mudou_as_alternativas() -> None:
    # A ordem do fluxo do avaliador: a Mirante reservada antes deixa só a Fusca; o restart a libera de novo.
    with servidor() as primeiro:
        reservar(primeiro, "sala-mirante", h("14:00"), h("15:00"))
        chave, pedido, estado = pausa_de(reservar(primeiro, "sala-garagem", h("14:00"), h("15:00"))[1])
        assert pedido["params"]["requestedSchema"]["properties"]["sala"]["const"] == "sala-fusca"
    with servidor() as segundo:
        aceita = {"action": "accept", "content": {"sala": "sala-fusca"}}
        _, concluida = retomar(segundo, "sala-garagem", h("14:00"), h("15:00"), chave, aceita, estado)
        resultado = concluida["result"]
        assert resultado["resultType"] == "complete" and resultado["isError"] is False
        assert resultado["structuredContent"]["sala"] == "sala-fusca"


def test_recusa_conclui_mesmo_se_o_restart_mudou_as_alternativas() -> None:
    with servidor() as primeiro:
        reservar(primeiro, "sala-mirante", h("14:00"), h("15:00"))
        chave, _, estado = pausa_de(reservar(primeiro, "sala-garagem", h("14:00"), h("15:00"))[1])
    with servidor() as segundo:
        _, recusada = retomar(segundo, "sala-garagem", h("14:00"), h("15:00"), chave, {"action": "decline"}, estado)
        resultado = recusada["result"]
        assert resultado["resultType"] == "complete" and resultado["isError"] is False
        assert resultado["structuredContent"]["reservado"] is False


def test_escolha_que_deixou_de_ser_alternativa_pergunta_de_novo() -> None:
    with servidor() as primeiro:
        chave, _, estado = pausa_de(reservar(primeiro, "sala-garagem", h("14:00"), h("15:00"))[1])
    with servidor() as segundo:
        reservar(segundo, "sala-fusca", h("14:00"), h("15:00"))
        aceita = {"action": "accept", "content": {"sala": "sala-fusca"}}
        _, de_novo = retomar(segundo, "sala-garagem", h("14:00"), h("15:00"), chave, aceita, estado)
        _, pedido, _ = pausa_de(de_novo)
        assert pedido["params"]["requestedSchema"]["properties"]["sala"]["const"] == "sala-mirante"


def test_resposta_sem_request_state_nao_pula_a_pergunta() -> None:
    with servidor() as client:
        chave, _, _ = pausa_de(reservar(client, "sala-garagem", h("14:00"), h("15:00"))[1])
        params = {
            "name": "reservar_sala",
            "arguments": {"sala": "sala-garagem", "inicio": h("14:00"), "fim": h("15:00"), "responsavel": "Validador"},
            "inputResponses": {chave: {"action": "accept", "content": {"sala": "sala-fusca"}}},
        }
        _, corpo = mcp(client, "tools/call", params, "reservar_sala")
        assert corpo["result"]["resultType"] == "input_required"


def _pausa_com_a_mirante_ocupada() -> tuple[str, str]:
    with servidor() as primeiro:
        reservar(primeiro, "sala-mirante", h("14:00"), h("15:00"))
        chave, _, estado = pausa_de(reservar(primeiro, "sala-garagem", h("14:00"), h("15:00"))[1])
    return chave, estado


def test_cancelamento_conclui_mesmo_se_o_restart_mudou_as_alternativas() -> None:
    chave, estado = _pausa_com_a_mirante_ocupada()
    with servidor() as segundo:
        _, cancelada = retomar(segundo, "sala-garagem", h("14:00"), h("15:00"), chave, {"action": "cancel"}, estado)
    assert cancelada["result"]["structuredContent"]["reservado"] is False
    assert cancelada["result"]["structuredContent"]["motivo"] == "cancelado"


@pytest.mark.parametrize(
    "respostas",
    [
        {"chave-inventada": {"action": "accept", "content": {"sala": "sala-fusca"}}},
        {"__CHAVE__": {"roots": []}},
        {"__CHAVE__": {"action": "accept"}},
    ],
)
def test_resposta_fora_da_chave_ou_do_formato_pergunta_de_novo_depois_do_restart(respostas: dict) -> None:
    chave, estado = _pausa_com_a_mirante_ocupada()
    respostas = {(chave if k == "__CHAVE__" else k): v for k, v in respostas.items()}
    params = {
        "name": "reservar_sala",
        "arguments": {"sala": "sala-garagem", "inicio": h("14:00"), "fim": h("15:00"), "responsavel": "Validador"},
        "inputResponses": respostas,
        "requestState": estado,
    }
    with servidor() as segundo:
        _, corpo = mcp(segundo, "tools/call", params, "reservar_sala")
    assert corpo["result"]["resultType"] == "input_required"


def test_sala_nunca_oferecida_nao_e_reservada_quando_o_conflito_some() -> None:
    with servidor() as primeiro:
        reservar(primeiro, "sala-fusca", h("10:00"), h("11:00"), "Ocupante")
        chave, _, estado = pausa_de(reservar(primeiro, "sala-fusca", h("10:00"), h("11:00"))[1])
    with servidor() as segundo:
        aceita = {"action": "accept", "content": {"sala": "sala-aquario"}}
        _, recusada = retomar(segundo, "sala-fusca", h("10:00"), h("11:00"), chave, aceita, estado)
        resultado = recusada["result"]
        assert resultado["isError"] is True
        assert "Escolha fora das alternativas" in texto(resultado)
        _, livre = reservar(segundo, "sala-aquario", h("10:00"), h("11:00"))
        assert livre["result"]["structuredContent"]["reservado"] is True


def test_sala_oferecida_e_ainda_livre_vale_mesmo_fora_das_tres_primeiras_depois_do_restart() -> None:
    with servidor() as primeiro:
        reservar(primeiro, "sala-aquario", h("10:00"), h("11:00"), "Ocupante")
        reservar(primeiro, "sala-porao", h("10:00"), h("11:00"), "Ocupante")
        chave, pedido, estado = pausa_de(reservar(primeiro, "sala-aquario", h("10:00"), h("11:00"))[1])
        oferecidas = pedido["params"]["requestedSchema"]["properties"]["sala"]["enum"]
        assert oferecidas == ["sala-fusca", "sala-garagem", "sala-mirante"]
    with servidor() as segundo:
        aceita = {"action": "accept", "content": {"sala": "sala-mirante"}}
        _, concluida = retomar(segundo, "sala-aquario", h("10:00"), h("11:00"), chave, aceita, estado)
    assert concluida["result"]["structuredContent"]["sala"] == "sala-mirante"


def test_a_chave_publicada_na_pausa_e_a_que_o_servidor_le_no_retry() -> None:
    with servidor() as client:
        chave, _, _ = pausa_de(reservar(client, "sala-garagem", h("14:00"), h("15:00"))[1])
    assert chave == f"{criar_servidor.__module__}:{criar_servidor.__qualname__}.<locals>.escolher_sala"


def test_sem_conflito_resposta_sob_outra_chave_e_erro_e_nao_reserva() -> None:
    with servidor() as primeiro:
        reservar(primeiro, "sala-fusca", h("10:00"), h("11:00"), "Ocupante")
        _, _, estado = pausa_de(reservar(primeiro, "sala-fusca", h("10:00"), h("11:00"))[1])
    with servidor() as segundo:
        _, invalida = retomar(
            segundo, "sala-fusca", h("10:00"), h("11:00"), "chave-inventada", {"action": "decline"}, estado
        )
        assert invalida["result"]["isError"] is True
        assert "Resposta de escolha invalida" in texto(invalida["result"])
        _, livre = reservar(segundo, "sala-fusca", h("10:00"), h("11:00"))
        assert livre["result"]["structuredContent"]["reservado"] is True
