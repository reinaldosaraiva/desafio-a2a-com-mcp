"""A montagem do servidor: onde ele acha `dados/` e o que ele publica."""

from pathlib import Path

import pytest

import servidor_mcp.servidor as modulo
from servidor_mcp.regras import Agenda
from servidor_mcp.servidor import criar_servidor, ler_politica, localizar_dados, versao_da_politica

CHAVE = "chave-de-teste-com-trinta-e-dois-bytes-ou-mais"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def test_acha_a_pasta_dados_do_starter() -> None:
    assert (localizar_dados() / "salas.json").is_file()
    assert (modulo.DADOS / "politica-de-uso.md").is_file()


def test_acha_a_pasta_dados_pelo_diretorio_corrente(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Instalação comum: o pacote vai para site-packages e o comando roda da raiz do clone.
    clone = tmp_path / "clone"
    (clone / "dados").mkdir(parents=True)
    (clone / "dados" / "salas.json").write_text("[]")
    (clone / ".venv" / "site-packages").mkdir(parents=True)
    monkeypatch.setattr(modulo, "__file__", str(clone / ".venv" / "site-packages" / "servidor.py"))
    monkeypatch.chdir(clone)
    assert localizar_dados() == clone / "dados"


def test_nao_procura_dados_em_ancestrais_do_diretorio_corrente(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Um dados/ plantado num diretório acima não pode valer: só a raiz do clone ou o pacote.
    (tmp_path / "dados").mkdir()
    (tmp_path / "dados" / "salas.json").write_text("[]")
    (tmp_path / "clone" / "sub").mkdir(parents=True)
    monkeypatch.setattr(modulo, "__file__", str(tmp_path / "clone" / ".venv" / "lib" / "servidor.py"))
    monkeypatch.chdir(tmp_path / "clone" / "sub")
    with pytest.raises(RuntimeError, match="dados/"):
        localizar_dados()


def test_sem_a_pasta_dados_nao_sobe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(modulo, "__file__", str(tmp_path / "a" / "b" / "c" / "servidor.py"))
    monkeypatch.chdir(tmp_path)
    with pytest.raises(RuntimeError, match="dados/"):
        localizar_dados()


def test_a_politica_declara_a_versao_da_primeira_linha() -> None:
    texto = ler_politica()
    assert texto.splitlines()[0] == "versao: 2026-11-01"
    assert versao_da_politica(texto) == "2026-11-01"


def test_tools_publicadas_e_o_resource() -> None:
    mcp = criar_servidor(Agenda.carregar(modulo.DADOS), ler_politica(), CHAVE)
    nomes = {ferramenta.name for ferramenta in mcp._tool_manager.list_tools()}
    assert nomes == {"listar_salas", "consultar_disponibilidade", "reservar_sala"}
    assert [recurso.uri for recurso in mcp._resource_manager.list_resources()] == ["politica://uso"]
    capacidades = mcp._lowlevel_server.get_capabilities()
    assert capacidades.tools is not None and capacidades.resources is not None
