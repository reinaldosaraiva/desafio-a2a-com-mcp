"""Sobe o servidor MCP em Streamable HTTP, na porta 7301.

    central-de-salas

Variáveis de ambiente:
    REQUEST_STATE_SECRET  chave de integridade do requestState, com 32 bytes ou
                          mais. Mantenha a mesma entre restarts.
    MCP_HOST              endereço de escuta (padrão 127.0.0.1). Fora do loopback o
                          SDK não valida Host nem Origin (proteção contra DNS
                          rebinding desligada); o servidor avisa no log.
    MCP_PORT              porta de escuta (padrão 7301)
"""

import logging
import os
import sys
from typing import TextIO

import uvicorn

from servidor_mcp.registro import RegistroDeRequests
from servidor_mcp.regras import Agenda
from servidor_mcp.servidor import DADOS, criar_servidor, ler_politica

CAMINHO_MCP = "/mcp"
TAMANHO_MINIMO_DA_CHAVE = 32
HOSTS_DE_LOOPBACK = ("127.0.0.1", "localhost", "::1")


def chave_do_request_state() -> str:
    """A chave vem do ambiente, nunca do código. Sem ela o servidor não sobe."""
    chave = os.environ.get("REQUEST_STATE_SECRET", "")
    if len(chave.encode()) < TAMANHO_MINIMO_DA_CHAVE:
        raise SystemExit(
            "REQUEST_STATE_SECRET ausente ou com menos de 32 bytes. Gere uma com:\n"
            '  python3 -c "import secrets; print(secrets.token_hex(32))"\n'
            "e exporte-a antes de subir o servidor. Use a mesma depois de um restart,\n"
            "para que um requestState emitido antes continue válido."
        )
    return chave


def montar_aplicacao(chave: str, host: str, saida: TextIO | None = None) -> RegistroDeRequests:
    """O servidor MCP pronto para servir, com o registro de cada request por fora."""
    mcp = criar_servidor(Agenda.carregar(DADOS), ler_politica(), chave)
    aplicacao = mcp.streamable_http_app(
        streamable_http_path=CAMINHO_MCP,
        json_response=True,
        stateless_http=True,
        host=host,
    )
    return RegistroDeRequests(aplicacao, saida)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    chave = chave_do_request_state()
    host = os.environ.get("MCP_HOST", "127.0.0.1")
    porta = int(os.environ.get("MCP_PORT", "7301"))
    if host not in HOSTS_DE_LOOPBACK:
        logging.getLogger(__name__).warning(
            "MCP_HOST=%s: fora do loopback, o servidor não valida Host nem Origin", host
        )
    uvicorn.run(montar_aplicacao(chave, host), host=host, port=porta, log_level="info", access_log=False)


if __name__ == "__main__":
    main()
