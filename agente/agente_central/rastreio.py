"""Trace context (W3C Trace Context) do cliente A2A até o servidor MCP."""

import re
import secrets
from dataclasses import dataclass

_TRACEPARENT = re.compile(r"00-(?P<trace_id>[0-9a-f]{32})-[0-9a-f]{16}-(?P<flags>[0-9a-f]{2})")


@dataclass(frozen=True)
class ContextoDeRastreio:
    """O que um `traceparent` deixa para trás: o trace-id e as flags.

    O span-id não é guardado: cada request MCP da Task abre um span novo,
    dentro do mesmo trace.
    """

    trace_id: str
    flags: str

    @classmethod
    def do_header(cls, header: str | None) -> "ContextoDeRastreio | None":
        """Lê um header na versão 00. Ausente ou inválido devolve None, como manda a especificação."""
        lido = _TRACEPARENT.fullmatch(header or "")
        if lido is None or set(lido["trace_id"]) == {"0"}:
            return None
        return cls(lido["trace_id"], lido["flags"])

    def traceparent(self) -> str:
        return f"00-{self.trace_id}-{secrets.token_hex(8)}-{self.flags}"
