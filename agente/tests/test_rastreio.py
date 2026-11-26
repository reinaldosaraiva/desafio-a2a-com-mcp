"""Trace context do cliente A2A: mesmo trace-id em todos os requests MCP, span-id novo a cada um."""

import re

import pytest

from agente_central.rastreio import ContextoDeRastreio

TRACE_ID = "0af7651916cd43dd8448eb211c80319c"
VALIDO = f"00-{TRACE_ID}-b7ad6b7169203331-01"


def test_le_um_traceparent_valido() -> None:
    contexto = ContextoDeRastreio.do_header(VALIDO)
    assert (contexto.trace_id, contexto.flags) == (TRACE_ID, "01")


def test_cada_request_leva_o_mesmo_trace_id_e_um_span_id_novo() -> None:
    contexto = ContextoDeRastreio.do_header(VALIDO)
    primeiro, segundo = contexto.traceparent(), contexto.traceparent()
    assert re.fullmatch(rf"00-{TRACE_ID}-[0-9a-f]{{16}}-01", primeiro)
    assert primeiro.split("-")[2] != segundo.split("-")[2]


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        f"01-{TRACE_ID}-b7ad6b7169203331-01",
        f"00-{'0' * 32}-b7ad6b7169203331-01",
        f"00-{TRACE_ID}-b7ad6b7169203331",
        f"00-{TRACE_ID}-B7AD6B7169203331-01",
        f"00-{TRACE_ID}-b7ad6b7169203331-01 extra",
    ],
)
def test_header_ausente_ou_invalido_e_ignorado(header: str | None) -> None:
    assert ContextoDeRastreio.do_header(header) is None
