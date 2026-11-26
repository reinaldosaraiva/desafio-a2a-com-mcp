"""A ponte: o `input_required` do MCP vira Task pausada, e o requestState volta no retry."""

import json
import re
import time

import anyio
import pytest
from apoio import (
    ARGUMENTOS,
    PEDIDO,
    McpFalso,
    artifact,
    erro_de_tool,
    estado,
    mensagem,
    pedindo_escolha,
    recusada,
    reserva_feita,
    texto,
    traceparents,
)

from agente_central.mcp import ErroDeProtocolo
from agente_central.rastreio import ContextoDeRastreio
from agente_central.tarefas import (
    CANCELED,
    COMPLETED,
    FAILED,
    INPUT_REQUIRED,
    SUBMITTED,
    WORKING,
    Agente,
    AgenteSemEspaco,
    ConteudoNaoSuportado,
    OperacaoNaoSuportada,
    ParametrosInvalidos,
    TarefaNaoEncontrada,
)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def test_sala_livre_conclui_a_task_com_o_artifact() -> None:
    mcp = McpFalso(reserva_feita(sala="sala-porao", reserva="res-0003"))
    agente = Agente(mcp)

    tarefa = await agente.enviar_mensagem(
        mensagem(
            "reservar sala=sala-porao inicio=2026-11-03T09:00:00-03:00 fim=2026-11-03T10:00:00-03:00 responsavel=Doc"
        )
    )

    assert estado(tarefa) == COMPLETED
    assert texto(tarefa) == "Reserva res-0003 confirmada na sala-porao."
    assert tarefa["artifacts"][0]["name"] == "reserva"
    assert artifact(tarefa) == {
        "reserva": "res-0003",
        "sala": "sala-porao",
        "inicio": "2026-11-03T09:00:00-03:00",
        "fim": "2026-11-03T10:00:00-03:00",
        "responsavel": "Doc",
        "politica": "2026-11-01",
    }
    assert tarefa["contextId"]
    assert [parte["role"] for parte in tarefa["history"]] == ["ROLE_USER", "ROLE_AGENT"]
    assert tarefa["history"][-1] == tarefa["status"]["message"]


async def test_descobre_as_ferramentas_antes_da_primeira_chamada() -> None:
    mcp = McpFalso(reserva_feita())
    agente = Agente(mcp)
    await agente.enviar_mensagem(mensagem(PEDIDO))
    metodos = [chamada[0] for chamada in mcp.chamadas]
    assert metodos.index("tools/list") < metodos.index("tools/call")
    assert "resources/read" in metodos


async def test_catalogo_descoberto_uma_vez_serve_as_tasks_seguintes() -> None:
    mcp = McpFalso(reserva_feita(), reserva_feita())
    agente = Agente(mcp)
    await agente.enviar_mensagem(mensagem(PEDIDO))
    await agente.enviar_mensagem(mensagem(PEDIDO))
    assert [chamada[0] for chamada in mcp.chamadas].count("tools/list") == 1


async def test_ferramenta_ausente_do_catalogo_falha_a_task() -> None:
    mcp = McpFalso()
    mcp.catalogo = {"listar_salas": {"name": "listar_salas"}}
    agente = Agente(mcp)
    tarefa = await agente.enviar_mensagem(mensagem(PEDIDO))
    assert estado(tarefa) == FAILED
    assert "reservar_sala" in texto(tarefa)
    assert mcp.chamadas_de_tool() == []


async def test_conflito_pausa_a_task_com_a_linha_de_alternativas() -> None:
    mcp = McpFalso(pedindo_escolha(["sala-fusca", "sala-mirante"], "v1.estado-opaco"))
    agente = Agente(mcp)

    tarefa = await agente.enviar_mensagem(mensagem(PEDIDO))

    assert estado(tarefa) == INPUT_REQUIRED
    assert texto(tarefa) == "alternativas: sala-fusca, sala-mirante"
    assert tarefa["artifacts"] == []
    assert [parte["role"] for parte in tarefa["history"]] == ["ROLE_USER", "ROLE_AGENT"]
    assert "estado-opaco" not in json.dumps(tarefa)
    assert mcp.chamadas_de_tool()[0][2] == ARGUMENTOS


async def test_escolha_fora_do_enum_mantem_a_task_pausada() -> None:
    mcp = McpFalso(pedindo_escolha(["sala-fusca", "sala-mirante"], "v1.estado"))
    agente = Agente(mcp)
    pausada = await agente.enviar_mensagem(mensagem(PEDIDO))

    repetida = await agente.enviar_mensagem(mensagem("escolha=sala-aquario", pausada["id"], message_id="msg-2"))

    assert estado(repetida) == INPUT_REQUIRED
    assert texto(repetida) == "alternativas: sala-fusca, sala-mirante"
    assert len(mcp.chamadas_de_tool()) == 1


async def test_escolha_valida_retoma_com_o_request_state_ecoado() -> None:
    mcp = McpFalso(
        pedindo_escolha(["sala-fusca", "sala-mirante"], "v1.estado", chave="a:chave"),
        reserva_feita("sala-mirante", "res-0004"),
    )
    agente = Agente(mcp)
    pausada = await agente.enviar_mensagem(mensagem(PEDIDO))

    concluida = await agente.enviar_mensagem(mensagem("escolha=sala-mirante", pausada["id"], message_id="msg-2"))

    assert estado(concluida) == COMPLETED
    assert concluida["id"] == pausada["id"]
    assert concluida["contextId"] == pausada["contextId"]
    assert artifact(concluida)["sala"] == "sala-mirante"
    assert texto(concluida) == "Reserva res-0004 confirmada na sala-mirante."
    primeira, retry = mcp.chamadas_de_tool()
    assert retry[1] == primeira[1] == "reservar_sala"
    assert retry[2] == primeira[2] == ARGUMENTOS
    assert retry[4] == {"a:chave": {"action": "accept", "content": {"sala": "sala-mirante"}}}
    assert retry[5] == "v1.estado"
    assert [parte["role"] for parte in concluida["history"]] == ["ROLE_USER", "ROLE_AGENT", "ROLE_USER", "ROLE_AGENT"]


async def test_uma_alternativa_sozinha_vem_como_const() -> None:
    mcp = McpFalso(pedindo_escolha(["sala-mirante"], "v1.estado"), reserva_feita("sala-mirante"))
    agente = Agente(mcp)
    pausada = await agente.enviar_mensagem(mensagem(PEDIDO))
    assert texto(pausada) == "alternativas: sala-mirante"
    concluida = await agente.enviar_mensagem(mensagem("escolha=sala-mirante", pausada["id"]))
    assert estado(concluida) == COMPLETED


async def test_recusar_cancela_a_task() -> None:
    mcp = McpFalso(pedindo_escolha(["sala-mirante"], "v1.estado"), recusada())
    agente = Agente(mcp)
    pausada = await agente.enviar_mensagem(mensagem(PEDIDO))

    cancelada = await agente.enviar_mensagem(mensagem("escolha=recusar", pausada["id"]))

    assert estado(cancelada) == CANCELED
    assert cancelada["artifacts"] == []
    assert "recusado" in texto(cancelada)
    assert mcp.chamadas_de_tool()[1][4] == {"servidor:escolha": {"action": "decline"}}


@pytest.mark.parametrize(
    "texto_da_tool",
    ["Error executing tool reservar_sala: Sala inexistente: sala-delorean", "Sala inexistente: sala-delorean"],
)
async def test_erro_de_tool_falha_a_task_com_a_mensagem_da_tool(texto_da_tool: str) -> None:
    agente = Agente(McpFalso(erro_de_tool(texto_da_tool)))
    sala_inexistente = PEDIDO.replace("sala-garagem", "sala-delorean")
    tarefa = await agente.enviar_mensagem(mensagem(sala_inexistente))
    assert estado(tarefa) == FAILED
    assert texto(tarefa) == texto_da_tool
    assert tarefa["artifacts"] == []


async def test_erro_de_protocolo_no_retry_falha_a_task() -> None:
    mcp = McpFalso(
        pedindo_escolha(["sala-mirante"], "v1.estado"), ErroDeProtocolo(-32602, "Invalid or expired requestState")
    )
    agente = Agente(mcp)
    pausada = await agente.enviar_mensagem(mensagem(PEDIDO))
    falha = await agente.enviar_mensagem(mensagem("escolha=sala-mirante", pausada["id"]))
    assert estado(falha) == FAILED
    assert "-32602" in texto(falha)
    assert "Invalid or expired requestState" in texto(falha)


async def test_pedido_fora_do_formato_falha_a_task() -> None:
    mcp = McpFalso()
    tarefa = await Agente(mcp).enviar_mensagem(mensagem("quero uma sala"))
    assert estado(tarefa) == FAILED
    assert "reservar sala=<id> inicio=<iso8601> fim=<iso8601> responsavel=<nome>" in texto(tarefa)
    assert mcp.chamadas_de_tool() == []


async def test_nome_com_espaco_e_aceito_no_pedido() -> None:
    mcp = McpFalso(reserva_feita())
    await Agente(mcp).enviar_mensagem(mensagem(PEDIDO.replace("responsavel=Marty", "responsavel=Doc Brown")))
    assert mcp.chamadas_de_tool()[0][2]["responsavel"] == "Doc Brown"


@pytest.mark.parametrize("estado_terminal", [COMPLETED, CANCELED, FAILED])
async def test_task_em_estado_terminal_recusa_nova_mensagem(estado_terminal: str) -> None:
    resultados = {
        COMPLETED: [reserva_feita()],
        CANCELED: [pedindo_escolha(["sala-mirante"], "v1.estado"), recusada()],
        FAILED: [erro_de_tool("Sala inexistente: x")],
    }[estado_terminal]
    agente = Agente(McpFalso(*resultados))
    tarefa = await agente.enviar_mensagem(mensagem(PEDIDO))
    if estado_terminal == CANCELED:
        tarefa = await agente.enviar_mensagem(mensagem("escolha=recusar", tarefa["id"]))
    assert estado(tarefa) == estado_terminal
    with pytest.raises(OperacaoNaoSuportada):
        await agente.enviar_mensagem(mensagem("escolha=sala-mirante", tarefa["id"]))


async def test_task_desconhecida_erro_de_task_nao_encontrada() -> None:
    with pytest.raises(TarefaNaoEncontrada):
        await Agente(McpFalso()).enviar_mensagem(mensagem("escolha=x", "task-nao-existe"))


async def test_context_id_divergente_do_da_task_e_rejeitado() -> None:
    agente = Agente(McpFalso(pedindo_escolha(["sala-mirante"], "v1.estado")))
    pausada = await agente.enviar_mensagem(mensagem(PEDIDO))
    with pytest.raises(ParametrosInvalidos):
        await agente.enviar_mensagem(mensagem("escolha=sala-mirante", pausada["id"], context_id="ctx-outro"))


async def test_context_id_do_cliente_e_preservado() -> None:
    agente = Agente(McpFalso(reserva_feita()))
    tarefa = await agente.enviar_mensagem(mensagem(PEDIDO, context_id="ctx-do-cliente"))
    assert tarefa["contextId"] == "ctx-do-cliente"


@pytest.mark.parametrize(
    "corpo",
    [
        {"role": "ROLE_USER", "parts": [{"text": "oi"}]},
        {"messageId": "msg-1", "role": "ROLE_USER", "parts": []},
        {"messageId": "msg-1", "role": "NAO_E_UM_PAPEL", "parts": [{"text": "oi"}]},
        {"messageId": "msg-1", "role": "ROLE_USER", "parts": "texto solto"},
    ],
)
async def test_mensagem_fora_do_formato_e_rejeitada(corpo: dict) -> None:
    with pytest.raises(ParametrosInvalidos):
        await Agente(McpFalso()).enviar_mensagem(corpo)


async def test_parte_que_nao_e_texto_e_rejeitada() -> None:
    parte_binaria = {"messageId": "msg-1", "role": "ROLE_USER", "parts": [{"raw": "AAAA"}]}
    with pytest.raises(ConteudoNaoSuportado):
        await Agente(McpFalso()).enviar_mensagem(parte_binaria)


async def test_duas_tasks_pausadas_nao_trocam_de_request_state() -> None:
    mcp = McpFalso(
        pedindo_escolha(["sala-fusca", "sala-mirante"], "v1.estado-de-a"),
        pedindo_escolha(["sala-fusca", "sala-mirante"], "v1.estado-de-b"),
        reserva_feita("sala-mirante", "res-0010"),
        reserva_feita("sala-fusca", "res-0011"),
    )
    agente = Agente(mcp)
    primeira = await agente.enviar_mensagem(mensagem(PEDIDO))
    outra_hora = PEDIDO.replace("14:00:00", "14:30:00").replace("15:00:00", "15:30:00")
    segunda = await agente.enviar_mensagem(mensagem(outra_hora))

    concluida_primeira = await agente.enviar_mensagem(mensagem("escolha=sala-mirante", primeira["id"]))
    concluida_segunda = await agente.enviar_mensagem(mensagem("escolha=sala-fusca", segunda["id"]))

    _, _, retry_de_a, retry_de_b = mcp.chamadas_de_tool()
    assert retry_de_a[5] == "v1.estado-de-a"
    assert retry_de_b[5] == "v1.estado-de-b"
    assert artifact(concluida_primeira)["reserva"] == "res-0010"
    assert artifact(concluida_segunda)["reserva"] == "res-0011"
    assert artifact(concluida_primeira)["inicio"] != artifact(concluida_segunda)["inicio"]


async def test_o_servidor_perguntando_de_novo_atualiza_a_pausa() -> None:
    mcp = McpFalso(
        pedindo_escolha(["sala-fusca", "sala-mirante"], "v1.primeiro"),
        pedindo_escolha(["sala-porao"], "v1.segundo"),
        reserva_feita("sala-porao"),
    )
    agente = Agente(mcp)
    tarefa = await agente.enviar_mensagem(mensagem(PEDIDO))
    tarefa = await agente.enviar_mensagem(mensagem("escolha=sala-fusca", tarefa["id"]))
    assert estado(tarefa) == INPUT_REQUIRED
    assert texto(tarefa) == "alternativas: sala-porao"

    tarefa = await agente.enviar_mensagem(mensagem("escolha=sala-porao", tarefa["id"]))
    assert estado(tarefa) == COMPLETED
    assert mcp.chamadas_de_tool()[2][5] == "v1.segundo"
    assert mcp.chamadas_de_tool()[2][2] == ARGUMENTOS


async def test_trace_id_do_cliente_vai_para_todos_os_requests_mcp_da_task() -> None:
    mcp = McpFalso(pedindo_escolha(["sala-mirante"], "v1.estado"), reserva_feita("sala-mirante"))
    agente = Agente(mcp)
    rastreio = ContextoDeRastreio.do_header("00-" + "1" * 32 + "-" + "2" * 16 + "-01")

    pausada = await agente.enviar_mensagem(mensagem(PEDIDO), rastreio)
    await agente.enviar_mensagem(mensagem("escolha=sala-mirante", pausada["id"]))

    tracos = traceparents(mcp)
    assert len(tracos) == 5  # tools/list, resources/read, tools/call, resources/read, tools/call
    assert all(traco.startswith("00-" + "1" * 32 + "-") and traco.endswith("-01") for traco in tracos)
    assert len({traco.split("-")[2] for traco in tracos}) == 5  # span-id novo a cada request


async def test_trace_id_do_header_novo_substitui_o_da_task() -> None:
    mcp = McpFalso(pedindo_escolha(["sala-mirante"], "v1.estado"), reserva_feita())
    agente = Agente(mcp)
    primeiro = ContextoDeRastreio.do_header("00-" + "1" * 32 + "-" + "2" * 16 + "-01")
    segundo = ContextoDeRastreio.do_header("00-" + "3" * 32 + "-" + "2" * 16 + "-01")
    pausada = await agente.enviar_mensagem(mensagem(PEDIDO), primeiro)
    await agente.enviar_mensagem(mensagem("escolha=sala-mirante", pausada["id"]), segundo)
    assert traceparents(mcp)[0].startswith("00-" + "1" * 32)
    assert traceparents(mcp)[-1].startswith("00-" + "3" * 32)


async def test_sem_header_de_rastreio_nenhum_request_mcp_leva_traceparent() -> None:
    mcp = McpFalso(reserva_feita())
    await Agente(mcp).enviar_mensagem(mensagem(PEDIDO))
    assert traceparents(mcp) == [None, None, None]


async def test_a_task_passa_por_submitted_e_working_antes_de_terminar() -> None:
    """Com `returnImmediately` a resposta sai em SUBMITTED; durante a chamada MCP a Task está WORKING."""
    estados_vistos = []
    ids = []

    class McpQueObserva(McpFalso):
        async def chamar_tool(self, nome, argumentos, **opcoes) -> dict:
            estado_visto = agente.obter_tarefa(ids[0])["status"]["state"]
            estados_vistos.append(estado_visto)
            await anyio.sleep(0.01)
            return await super().chamar_tool(nome, argumentos, **opcoes)

    async with anyio.create_task_group() as segundo_plano:
        agente = Agente(McpQueObserva(reserva_feita()), segundo_plano=segundo_plano)
        tarefa = await agente.enviar_mensagem(mensagem(PEDIDO), retornar_imediatamente=True)
        ids.append(tarefa["id"])
        assert estado(tarefa) == SUBMITTED

    assert estados_vistos == [WORKING]
    assert estado(agente.obter_tarefa(tarefa["id"])) == COMPLETED


async def test_sem_segundo_plano_o_return_immediately_espera_a_resposta() -> None:
    agente = Agente(McpFalso(reserva_feita()))
    tarefa = await agente.enviar_mensagem(mensagem(PEDIDO), retornar_imediatamente=True)
    assert estado(tarefa) == COMPLETED


async def test_get_task_devolve_o_estado_corrente_e_respeita_o_tamanho_do_historico() -> None:
    mcp = McpFalso(pedindo_escolha(["sala-fusca", "sala-mirante"], "v1.estado"), reserva_feita())
    agente = Agente(mcp)
    tarefa = await agente.enviar_mensagem(mensagem(PEDIDO))
    guardada = agente.obter_tarefa(tarefa["id"])
    assert guardada["id"] == tarefa["id"]
    assert guardada["contextId"] == tarefa["contextId"]
    assert estado(guardada) == INPUT_REQUIRED
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", guardada["status"]["timestamp"])
    assert "history" not in agente.obter_tarefa(tarefa["id"], historico=0)
    assert len(agente.obter_tarefa(tarefa["id"], historico=1)["history"]) == 1
    with pytest.raises(TarefaNaoEncontrada):
        agente.obter_tarefa("task-nao-existe")

    concluida = await agente.enviar_mensagem(mensagem("escolha=sala-fusca", tarefa["id"]))
    guardada = agente.obter_tarefa(tarefa["id"])
    assert estado(guardada) == COMPLETED
    assert guardada["artifacts"] == concluida["artifacts"]


async def test_falha_inesperada_do_agente_falha_a_task() -> None:
    class McpQuebrado(McpFalso):
        async def chamar_tool(self, nome, argumentos, **opcoes) -> dict:
            raise RuntimeError("bug")

    tarefa = await Agente(McpQuebrado()).enviar_mensagem(mensagem(PEDIDO))
    assert estado(tarefa) == FAILED
    assert "bug" not in texto(tarefa)


@pytest.mark.parametrize(
    "propriedade",
    ["sala", {"type": "string"}, {"type": "string", "enum": "sala-fusca"}, {"type": "string", "enum": [1, 2]}],
)
async def test_elicitation_fora_da_forma_esperada_falha_a_task(propriedade: object) -> None:
    pedido = pedindo_escolha(["sala-mirante"], "v1.estado")
    pedido["inputRequests"]["servidor:escolha"]["params"]["requestedSchema"]["properties"]["sala"] = propriedade
    tarefa = await Agente(McpFalso(pedido)).enviar_mensagem(mensagem(PEDIDO))
    assert estado(tarefa) == FAILED
    assert tarefa["artifacts"] == []
    assert "Erro interno" not in texto(tarefa)


async def test_pedido_com_muitos_espacos_nao_trava_o_agente() -> None:
    inicio = time.perf_counter()
    mcp = McpFalso(erro_de_tool("Sala inexistente: x"))
    nome_longo = "a" + " " * 60_000 + "b"

    tarefa = await Agente(mcp).enviar_mensagem(mensagem(f"reservar sala=x inicio=y fim=z responsavel={nome_longo}"))

    assert estado(tarefa) == FAILED
    assert mcp.chamadas_de_tool()[0][2]["responsavel"] == nome_longo
    assert time.perf_counter() - inicio < 1.0


async def test_escolha_com_muitos_espacos_nao_trava_o_agente() -> None:
    mcp = McpFalso(pedindo_escolha(["sala-mirante"], "v1.estado"))
    agente = Agente(mcp)
    pausada = await agente.enviar_mensagem(mensagem(PEDIDO))
    inicio = time.perf_counter()

    repetida = await agente.enviar_mensagem(mensagem("escolha=a" + " " * 60_000 + "b", pausada["id"]))

    assert estado(repetida) == INPUT_REQUIRED
    assert time.perf_counter() - inicio < 1.0


async def test_so_os_campos_validados_da_mensagem_do_cliente_vao_para_o_historico() -> None:
    bruta = {**mensagem(PEDIDO), "metadata": {"junk": "x"}, "extensions": ["https://x"], "referenceTaskIds": ["t1"]}
    tarefa = await Agente(McpFalso(reserva_feita())).enviar_mensagem(bruta)
    assert set(tarefa["history"][0]) == {"messageId", "role", "parts"}


async def test_mensagem_com_task_id_e_contexto_guarda_so_esses_campos() -> None:
    mcp = McpFalso(pedindo_escolha(["sala-mirante"], "v1.estado"), recusada())
    agente = Agente(mcp)
    pausada = await agente.enviar_mensagem(mensagem(PEDIDO))
    bruta = {**mensagem("escolha=recusar", pausada["id"], pausada["contextId"]), "metadata": {"junk": "x"}}
    tarefa = await agente.enviar_mensagem(bruta)
    assert set(tarefa["history"][2]) == {"messageId", "role", "parts", "taskId", "contextId"}


async def test_no_limite_a_task_terminal_mais_antiga_da_lugar_a_nova() -> None:
    agente = Agente(McpFalso(reserva_feita(), reserva_feita(), reserva_feita()), limite_de_tarefas=2)
    primeira = await agente.enviar_mensagem(mensagem(PEDIDO))
    segunda = await agente.enviar_mensagem(mensagem(PEDIDO))
    terceira = await agente.enviar_mensagem(mensagem(PEDIDO))
    with pytest.raises(TarefaNaoEncontrada):
        agente.obter_tarefa(primeira["id"])
    assert estado(agente.obter_tarefa(segunda["id"])) == COMPLETED
    assert estado(agente.obter_tarefa(terceira["id"])) == COMPLETED


async def test_no_limite_a_task_pausada_sobrevive_a_terminal_mais_nova() -> None:
    mcp = McpFalso(
        pedindo_escolha(["sala-fusca", "sala-mirante"], "v1.a"), reserva_feita(), reserva_feita(), reserva_feita()
    )
    agente = Agente(mcp, limite_de_tarefas=2)
    pausada = await agente.enviar_mensagem(mensagem(PEDIDO))
    concluida = await agente.enviar_mensagem(mensagem(PEDIDO))
    await agente.enviar_mensagem(mensagem(PEDIDO))
    with pytest.raises(TarefaNaoEncontrada):
        agente.obter_tarefa(concluida["id"])
    retomada = await agente.enviar_mensagem(mensagem("escolha=sala-fusca", pausada["id"]))
    assert estado(retomada) == COMPLETED
    assert mcp.chamadas_de_tool()[-1][5] == "v1.a"


async def test_no_limite_so_com_pausadas_sai_a_pausada_mais_antiga() -> None:
    mcp = McpFalso(*(pedindo_escolha(["sala-fusca", "sala-mirante"], f"v1.{n}") for n in range(3)), reserva_feita())
    agente = Agente(mcp, limite_de_tarefas=2)
    antiga = await agente.enviar_mensagem(mensagem(PEDIDO))
    media = await agente.enviar_mensagem(mensagem(PEDIDO))
    await agente.enviar_mensagem(mensagem(PEDIDO))
    with pytest.raises(TarefaNaoEncontrada):
        agente.obter_tarefa(antiga["id"])
    assert estado(await agente.enviar_mensagem(mensagem("escolha=sala-mirante", media["id"]))) == COMPLETED
    assert mcp.chamadas_de_tool()[-1][5] == "v1.1"


async def test_no_limite_retomada_agendada_em_segundo_plano_nao_e_esquecida() -> None:
    mcp = McpFalso(pedindo_escolha(["sala-fusca", "sala-mirante"], "v1.a"), reserva_feita())
    async with anyio.create_task_group() as segundo_plano:
        agente = Agente(mcp, segundo_plano=segundo_plano, limite_de_tarefas=1)
        pausada = await agente.enviar_mensagem(mensagem(PEDIDO))
        await agente.enviar_mensagem(mensagem("escolha=sala-fusca", pausada["id"]), retornar_imediatamente=True)
        with pytest.raises(AgenteSemEspaco) as recusa:
            await agente.enviar_mensagem(mensagem(PEDIDO))
    assert recusa.value.motivo == "RESOURCE_EXHAUSTED"
    assert estado(agente.obter_tarefa(pausada["id"])) == COMPLETED


async def test_no_limite_sai_a_task_que_terminou_ha_mais_tempo_e_nao_a_criada_ha_mais_tempo() -> None:
    mcp = McpFalso(pedindo_escolha(["sala-fusca", "sala-mirante"], "v1.p"), *(reserva_feita() for _ in range(4)))
    agente = Agente(mcp, limite_de_tarefas=3)
    pausada = await agente.enviar_mensagem(mensagem(PEDIDO))
    primeira = await agente.enviar_mensagem(mensagem(PEDIDO))
    segunda = await agente.enviar_mensagem(mensagem(PEDIDO))
    await agente.enviar_mensagem(mensagem("escolha=sala-fusca", pausada["id"]))
    await agente.enviar_mensagem(mensagem(PEDIDO))
    with pytest.raises(TarefaNaoEncontrada):
        agente.obter_tarefa(primeira["id"])
    assert estado(agente.obter_tarefa(segunda["id"])) == COMPLETED
    assert estado(agente.obter_tarefa(pausada["id"])) == COMPLETED


@pytest.mark.parametrize("limite", [0, -1])
def test_limite_de_tarefas_precisa_ser_positivo(limite: int) -> None:
    with pytest.raises(ValueError):
        Agente(McpFalso(), limite_de_tarefas=limite)
