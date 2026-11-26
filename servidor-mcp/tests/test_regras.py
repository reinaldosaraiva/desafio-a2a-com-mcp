"""Regras de uso das salas. Testes de fronteira: janela, duração, sobreposição e alternativas."""

from datetime import timedelta
from pathlib import Path

import pytest

from servidor_mcp.regras import Agenda, RegraViolada

DIA = "2026-11-03"
RAIZ_DADOS = Path(__file__).resolve().parents[2] / "dados"


def h(hora: str) -> str:
    return f"{DIA}T{hora}:00-03:00"


@pytest.fixture
def agenda() -> Agenda:
    return Agenda.carregar(RAIZ_DADOS)


def test_sala_inexistente(agenda: Agenda) -> None:
    with pytest.raises(RegraViolada, match="Sala inexistente: sala-delorean"):
        agenda.consultar("sala-delorean", h("09:00"), h("10:00"))


@pytest.mark.parametrize(
    ("inicio", "fim"),
    [("07:00", "08:00"), ("07:30", "09:30"), ("19:30", "21:00"), ("23:00", "23:30")],
)
def test_fora_da_janela(agenda: Agenda, inicio: str, fim: str) -> None:
    with pytest.raises(RegraViolada, match="Fora da janela de uso: a politica permite reservas entre 08:00 e 20:00"):
        agenda.consultar("sala-aquario", h(inicio), h(fim))


@pytest.mark.parametrize(("inicio", "fim"), [("08:00", "09:00"), ("19:00", "20:00"), ("12:00", "14:00")])
def test_dentro_da_janela_nos_limites(agenda: Agenda, inicio: str, fim: str) -> None:
    _, intervalo, _ = agenda.consultar("sala-aquario", h(inicio), h(fim))
    assert intervalo.duracao <= timedelta(hours=2)


def test_duracao_acima_do_limite(agenda: Agenda) -> None:
    with pytest.raises(RegraViolada, match="Duracao acima do limite: a politica permite no maximo 2 horas"):
        agenda.consultar("sala-aquario", h("09:00"), h("12:00"))


def test_duracao_de_dois_horas_exatos_e_permitida(agenda: Agenda) -> None:
    _, intervalo, conflitos = agenda.consultar("sala-aquario", h("09:00"), h("11:00"))
    assert intervalo.duracao == timedelta(hours=2)
    assert conflitos == []


@pytest.mark.parametrize(("inicio", "fim"), [("10:00", "09:00"), ("10:00", "10:00")])
def test_intervalo_invalido(agenda: Agenda, inicio: str, fim: str) -> None:
    with pytest.raises(RegraViolada, match="Intervalo invalido: fim deve ser posterior a inicio"):
        agenda.consultar("sala-aquario", h(inicio), h(fim))


def test_data_ilegivel(agenda: Agenda) -> None:
    with pytest.raises(RegraViolada, match="Data invalida: amanha"):
        agenda.consultar("sala-aquario", "amanha", h("10:00"))


def test_conflito_com_reserva_existente(agenda: Agenda) -> None:
    _, _, conflitos = agenda.consultar("sala-garagem", h("14:00"), h("15:00"))
    assert [reserva.id for reserva in conflitos] == ["res-0001"]


@pytest.mark.parametrize(("inicio", "fim"), [("13:00", "14:00"), ("15:00", "16:00"), ("15:00", "17:00")])
def test_encostado_nao_e_conflito(agenda: Agenda, inicio: str, fim: str) -> None:
    _, _, conflitos = agenda.consultar("sala-garagem", h(inicio), h(fim))
    assert conflitos == []


def test_sobreposicao_parcial_e_conflito(agenda: Agenda) -> None:
    _, _, conflitos = agenda.consultar("sala-garagem", "2026-11-03T14:59:59-03:00", "2026-11-03T15:00:01-03:00")
    assert [reserva.id for reserva in conflitos] == ["res-0001"]


def test_horario_em_outro_fuso(agenda: Agenda) -> None:
    # 17:00Z é 14:00 em São Paulo: conflita com a res-0001.
    _, _, conflitos = agenda.consultar("sala-garagem", "2026-11-03T17:00:00Z", "2026-11-03T18:00:00Z")
    assert [reserva.id for reserva in conflitos] == ["res-0001"]


def test_fora_da_janela_quando_convertido_para_sao_paulo(agenda: Agenda) -> None:
    # 10:00Z é 07:00 em São Paulo.
    with pytest.raises(RegraViolada, match="Fora da janela de uso"):
        agenda.consultar("sala-aquario", "2026-11-03T10:00:00Z", "2026-11-03T11:00:00Z")


def test_reserva_sem_fuso_e_entendida_como_sao_paulo(agenda: Agenda) -> None:
    _, _, conflitos = agenda.consultar("sala-garagem", f"{DIA}T14:00:00", f"{DIA}T15:00:00")
    assert [reserva.id for reserva in conflitos] == ["res-0001"]


@pytest.mark.parametrize(
    ("sala", "inicio", "fim", "esperado"),
    [
        ("sala-garagem", "14:00", "15:00", ["sala-fusca", "sala-mirante"]),
        ("sala-fusca", "16:00", "17:00", ["sala-garagem", "sala-mirante"]),
        ("sala-mirante", "11:00", "12:00", []),
        ("sala-aquario", "10:00", "11:00", ["sala-porao", "sala-fusca", "sala-garagem"]),
    ],
)
def test_alternativas(agenda: Agenda, sala: str, inicio: str, fim: str, esperado: list[str]) -> None:
    pedida, intervalo, _ = agenda.consultar(sala, h(inicio), h(fim))
    assert [sala.id for sala in agenda.alternativas(pedida, intervalo)] == esperado


def test_alternativas_exigem_capacidade_igual_ou_maior(agenda: Agenda) -> None:
    # Pedindo o porão (6 lugares): o aquário (4) fica de fora mesmo livre.
    # Fusca e garagem empatam em 12 lugares; o id decide ("sala-fusca" < "sala-garagem").
    agenda.reservar("sala-porao", agenda.consultar("sala-porao", h("09:00"), h("10:00"))[1], "Doc")
    pedida, intervalo, _ = agenda.consultar("sala-porao", h("09:00"), h("10:00"))
    assert [sala.id for sala in agenda.alternativas(pedida, intervalo)] == [
        "sala-fusca",
        "sala-garagem",
        "sala-mirante",
    ]


def test_reservar_gera_o_proximo_id_e_fica_visivel(agenda: Agenda) -> None:
    _, intervalo, _ = agenda.consultar("sala-aquario", h("09:00"), h("10:00"))
    reserva = agenda.reservar("sala-aquario", intervalo, "Doc")
    assert reserva.id == "res-0003"
    assert reserva.inicio == h("09:00")
    _, _, conflitos = agenda.consultar("sala-aquario", h("09:30"), h("10:30"))
    assert [outra.id for outra in conflitos] == ["res-0003"]


def test_reservar_em_sala_ocupada_e_recusado(agenda: Agenda) -> None:
    _, intervalo, _ = agenda.consultar("sala-garagem", h("14:00"), h("15:00"))
    with pytest.raises(RegraViolada, match="Sala ocupada nesse intervalo: sala-garagem"):
        agenda.reservar("sala-garagem", intervalo, "Biff")


def test_cada_agenda_tem_sua_propria_memoria(agenda: Agenda) -> None:
    intervalo = agenda.consultar("sala-aquario", h("09:00"), h("10:00"))[1]
    agenda.reservar("sala-aquario", intervalo, "Doc")
    outra = Agenda.carregar(RAIZ_DADOS)
    assert agenda.consultar("sala-aquario", h("09:00"), h("10:00"))[2]
    assert not outra.consultar("sala-aquario", h("09:00"), h("10:00"))[2]


def test_dados_carregados_do_starter(agenda: Agenda) -> None:
    assert [sala.id for sala in agenda.salas()] == [
        "sala-aquario",
        "sala-porao",
        "sala-garagem",
        "sala-fusca",
        "sala-mirante",
    ]
    assert [reserva.id for reserva in agenda.reservas()] == ["res-0001", "res-0002"]
    assert agenda.reservas()[0].responsavel == "Marty"


def test_data_no_limite_do_calendario_nao_derruba_a_tool(agenda: Agenda) -> None:
    with pytest.raises(RegraViolada, match="Data invalida: 9999-12-31T23:59:59-05:00"):
        agenda.consultar("sala-aquario", "9999-12-31T23:59:59-05:00", "9999-12-31T23:59:59.999999-05:00")


def test_alternativas_sem_limite_trazem_todas_as_salas_livres(agenda: Agenda) -> None:
    pedida, intervalo, _ = agenda.consultar("sala-aquario", h("10:00"), h("11:00"))
    assert [sala.id for sala in agenda.alternativas(pedida, intervalo, limite=None)] == [
        "sala-porao",
        "sala-fusca",
        "sala-garagem",
        "sala-mirante",
    ]
