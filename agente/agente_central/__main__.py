"""Sobe o agente A2A, na porta 7300.

    agente-central-de-salas

Variáveis de ambiente:
    AGENTE_HOST      endereço de escuta (padrão 127.0.0.1)
    AGENTE_PORT      porta de escuta (padrão 7300)
    AGENTE_URL_BASE  endereço pelo qual o agente é chamado, para o Agent Card
                     (padrão http://localhost:7300)
    MCP_URL          endpoint do servidor MCP (padrão http://127.0.0.1:7301/mcp)
"""

import logging
import os
import sys

import uvicorn

from agente_central.a2a import criar_aplicacao


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s agente %(message)s", stream=sys.stderr)
    # O httpx2 registra uma linha por request; a linha `mcp method=...` do cliente já carrega isso.
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    host = os.environ.get("AGENTE_HOST", "127.0.0.1")
    aplicacao = criar_aplicacao(
        os.environ.get("MCP_URL", "http://127.0.0.1:7301/mcp"),
        os.environ.get("AGENTE_URL_BASE", "http://localhost:7300"),
        host,
    )
    uvicorn.run(
        aplicacao,
        host=host,
        port=int(os.environ.get("AGENTE_PORT", "7300")),
        log_level="info",
        access_log=False,
    )


if __name__ == "__main__":
    main()
