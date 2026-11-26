# A Ponte: um agente A2A com MCP por dentro

São dois processos separados, cada um em sua pasta:

- `servidor-mcp/`: o servidor MCP. Streamable HTTP na porta `7301`, endpoint `/mcp`, com as três tools das salas, o resource da política e o ciclo de MRTR (multi-round trip) na reserva.
- `agente/`: o agente A2A. Porta `7300`, endpoint `/a2a`, Agent Card em `/.well-known/agent-card.json`. Por dentro ele é um cliente MCP do servidor acima; por fora ele publica a skill `reservar-sala`.

Não há LLM no caminho de execução. O mesmo pedido produz sempre o mesmo resultado.

## Como rodar

Precisa de Python 3.10 ou superior. O caminho principal usa `uv`; o alternativo, só `pip`.

Todos os comandos partem da raiz do clone.

1. Gere a chave de integridade do `requestState` e exporte-a no terminal do servidor. Ela não vai para o repositório. Guarde o valor: depois de um restart do servidor, ele precisa ser o mesmo, para que um `requestState` emitido antes continue válido.

```bash
export REQUEST_STATE_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
```

2. No mesmo terminal, suba o servidor MCP e deixe o stderr visível. Ele recusa a subir sem a chave ou com menos de 32 bytes.

```bash
uv run --directory servidor-mcp central-de-salas
```

3. Em outro terminal, suba o agente.

```bash
uv run --directory agente agente-central-de-salas
```

4. Em um terceiro terminal, com os dois processos recém-iniciados, rode o validador.

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

Na primeira execução, `uv run` cria um `.venv` dentro de cada projeto e instala as dependências a partir do `uv.lock` versionado.

### Sem `uv`

```bash
python3 -m venv servidor-mcp/.venv
servidor-mcp/.venv/bin/pip install ./servidor-mcp
python3 -m venv agente/.venv
agente/.venv/bin/pip install ./agente
```

Depois, no lugar dos comandos `uv run`, e ainda na raiz do clone (o servidor acha a pasta `dados/` no diretório corrente):

```bash
servidor-mcp/.venv/bin/central-de-salas        # com REQUEST_STATE_SECRET exportada
agente/.venv/bin/agente-central-de-salas
```

### Variáveis de ambiente

| Variável | Onde | Padrão | Para quê |
| --- | --- | --- | --- |
| `REQUEST_STATE_SECRET` | servidor MCP | obrigatória | chave de integridade do `requestState`, com 32 bytes ou mais |
| `MCP_HOST`, `MCP_PORT` | servidor MCP | `127.0.0.1`, `7301` | endereço e porta de escuta |
| `AGENTE_HOST`, `AGENTE_PORT` | agente | `127.0.0.1`, `7300` | endereço e porta de escuta |
| `AGENTE_URL_BASE` | agente | `http://localhost:7300` | endereço pelo qual o agente é chamado, anunciado no Agent Card |
| `MCP_URL` | agente | `http://127.0.0.1:7301/mcp` | endpoint do servidor MCP |

Os dois processos escutam só em loopback por padrão. Com `MCP_HOST` fora do loopback, o SDK desliga a validação de `Host` e `Origin` que protege contra DNS rebinding; o servidor avisa isso no log na subida.

### Testes

```bash
uv run --directory servidor-mcp pytest
uv run --directory agente pytest
```

## Onde a ponte acontece

A ponte de ida está em `agente/agente_central/tarefas.py`. Quando o `tools/call` devolve `resultType` igual a `input_required`, `Agente._aplicar` chama `Agente._pausar`: ela lê o `enum` (ou o `const`) da elicitation, guarda o `requestState` e a chave do `inputRequests` no objeto `Pausa` daquela Task e passa a Task para `TASK_STATE_INPUT_REQUIRED`, devolvendo ao cliente A2A a linha `alternativas: ...`.

A ponte de volta está em `Agente._retomar`, no mesmo arquivo. Quando chega um `SendMessage` com `escolha=<valor>`, o agente repete o `tools/call` original: mesmos argumentos, `inputResponses` com a mesma chave e o `requestState` ecoado sem modificação. O id novo de JSON-RPC sai de `ClienteMcp.chamar`, em `agente/agente_central/mcp.py`, que gera um id para cada request.

No outro lado da ponte, `servidor-mcp/servidor_mcp/servidor.py`: o resolver `escolher_sala` devolve um `Elicit` quando a sala pedida conflita, e é o SDK que transforma isso na resposta `input_required` e sela o `requestState`.

## Decisões técnicas

**Proteção do `requestState`.** O `MCPServer` é criado com `RequestStateSecurity(keys=[REQUEST_STATE_SECRET], ttl=600)`. O `RequestStateBoundary` do SDK sela cada `requestState` com AES-256-GCM, sob uma chave derivada do segredo por HKDF-SHA-256, e verifica cada um que volta. O selo amarra o token ao método, à tool e ao digest dos argumentos, e ao nome do servidor. Um token adulterado, de outro pedido, de outro servidor ou expirado é recusado com `-32602`. O conteúdo vai cifrado, então o agente não o lê mesmo podendo.

**Validade.** 600 segundos, 10 minutos, dentro da faixa de 5 a 30 minutos do enunciado. Uma continuação que chegue depois desse prazo falha a Task com a mensagem do servidor (`Invalid or expired requestState`); o cliente refaz o pedido numa Task nova.

**Nada do pedido fica na memória do servidor.** O `requestState` carrega o progresso da elicitation; os argumentos originais viajam no retry e são amarrados pelo digest. Um retry apresentado depois de o servidor ser reiniciado funciona, desde que a chave seja a mesma.

**Uma resposta ainda válida segue valendo.** O servidor recalcula o conflito e as alternativas a cada retry, e o resolver `escolher_sala` é o único ponto que decide em qual sala reservar. Ele só considera a resposta do cliente num retry com `requestState` (que o SDK verifica antes de a tool rodar), sob a chave da pergunta e no formato de resposta de elicitation. Por padrão o SDK descartaria a resposta sempre que a pergunta recalculada mudasse, como depois de um restart que apaga reservas feitas em memória e muda as alternativas; aqui ela segue valendo enquanto for válida:

- a recusa (`decline` ou `cancel`) termina sem reservar;
- uma sala livre, com capacidade igual ou maior que a pedida, é reservada, mesmo que não esteja entre as três alternativas oferecidas;
- se o conflito sumiu, a sala pedida também vale; uma sala ocupada ou com capacidade menor recebe o erro `Escolha fora das alternativas`, e uma resposta sem a sala, sob outra chave ou em outro formato recebe `Resposta de escolha sem a sala` ou `Resposta de escolha invalida`, sem reservar.

Com o conflito ainda presente, qualquer outra resposta (sala ocupada, sem a sala, sob outra chave ou em outro formato) faz o servidor perguntar de novo se a pergunta mudou, e a Task volta a ficar em `TASK_STATE_INPUT_REQUIRED`; com a mesma pergunta, o SDK responde com erro de tool, exceto para a chave errada, que sempre pergunta de novo. O mesmo `requestState` pode ser reapresentado até expirar: ele não tem uso único, porque isso exigiria guardar estado no servidor. A trava contra escolhas indevidas é o filtro das salas válidas.

**Estado das Tasks.** Em memória, no processo do agente: um dicionário de id para `Tarefa`, com histórico, artifact e a `Pausa` (alternativas, chave e `requestState`). Cada Task tem sua própria trava, então duas Tasks pausadas ao mesmo tempo não misturam nada. As reservas também vivem em memória, no servidor. Nada sobrevive a um restart, e não precisa. O `requestState` nunca aparece no card, no artifact nem em mensagem nenhuma devolvida ao cliente A2A.

**Cliente MCP próprio no agente.** O agente fala JSON-RPC 2.0 sobre HTTP com um cliente de cerca de cem linhas, e não com o `Client` do SDK. Motivo: o enunciado pede a capability de elicitation exatamente na forma `{"elicitation": {"form": {}}}`, e o cliente do SDK declara `{"elicitation": {"form": {}, "url": {}}}` quando recebe um callback de elicitation, ou `{}` quando não recebe. O cliente próprio também deixa à vista o que o avaliador confere: o `_meta` de cada request, os headers espelhados do corpo e o id novo a cada request.

**`GetTask` devolve `{"task": ...}`.** Igual a `exemplos/wire/09`. O binding oficial devolve a Task direto; o validador aceita as duas formas.

**Regras do servidor.** Ordem de validação: sala existe, intervalo válido, janela de uso, duração, conflito. A janela vale no fuso de São Paulo; uma data sem fuso é lida nesse fuso. Intervalos encostados não conflitam. As alternativas são as salas com capacidade igual ou maior, livres no intervalo, até três, por capacidade crescente e id em ordem alfabética.

**`traceparent`.** O agente lê o header de cada chamada A2A, guarda o trace-id na Task e o reenvia no `_meta` de todo request MCP da Task, com um span-id novo a cada request. Se uma continuação chegar sem o header, vale o trace-id que a Task já tinha.

**`SendMessage` sem esperar.** É bloqueante por padrão. Com `configuration.returnImmediately` igual a `true`, a Task é processada em segundo plano e um `GetTask` seguinte encontra `TASK_STATE_WORKING` antes do estado final.

**Quem pode chamar o agente.** Escutando em loopback, o `/a2a` só aceita `Host` de loopback (senão `421`), `Origin` de loopback quando o header vem (senão `403`) e `Content-Type: application/json` (senão `415`). É o mesmo tratamento que o SDK dá ao servidor MCP: uma página de outro site não consegue fazer o agente reservar. O Agent Card continua público.

**Limites conhecidos.** O agente guarda no máximo 10 mil Tasks em memória. No limite, uma Task nova faz o agente esquecer a Task que terminou há mais tempo; se não houver nenhuma terminal, esquece a pausada criada há mais tempo. Depois disso, `GetTask` e `SendMessage` com o id dela respondem `-32001` (Task não encontrada). Uma Task com mensagem aceita e ainda em processamento nunca é esquecida: se só houver delas, o `SendMessage` novo é recusado com `-32603` e o motivo `RESOURCE_EXHAUSTED`. O histórico de cada Task não tem teto: uma Task pausada que recebe escolhas inválidas sem parar continua crescendo. Corpos acima de 1 MiB no `/a2a` e de 4 MiB no `/mcp` são recusados com `413`.

**Onde os SDKs divergem do enunciado, e o que foi aceito.** Com uma alternativa só, o schema da elicitation sai com `const`; com duas ou mais, com `enum`. Erros de execução saem com o prefixo `Error executing tool <nome>:` antes da mensagem. A chave do `inputRequests` é `servidor_mcp.servidor:criar_servidor.<locals>.escolher_sala`, atribuída pelo SDK.

**Acentuação.** As mensagens fixadas pelo enunciado e pelos exemplos de wire (`Sala inexistente:`, `alternativas:`, `versao:`, `responsavel=`) são reproduzidas literalmente, sem acento. Os textos próprios desta entrega, como as descrições das tools e do card e as mensagens do agente, usam a ortografia com acentos.

**Transporte.** O servidor responde JSON, não SSE, então o `Accept` do cliente precisa incluir `application/json`.

## Conferência à mão

O card:

```bash
curl -s http://localhost:7300/.well-known/agent-card.json
```

Uma reserva que passa pela pausa, com o corpo de `exemplos/wire/08-a2a-send-message.json`:

```bash
curl -s http://localhost:7300/a2a -H 'Content-Type: application/json' \
  -H 'traceparent: 00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01' \
  -d '{"jsonrpc":"2.0","id":1,"method":"SendMessage","params":{"message":{"messageId":"msg-1","role":"ROLE_USER","parts":[{"text":"reservar sala=sala-garagem inicio=2026-11-03T14:00:00-03:00 fim=2026-11-03T15:00:00-03:00 responsavel=Marty"}]}}}'
```

A Task volta em `TASK_STATE_INPUT_REQUIRED`. Para continuar, troque `<id-da-task>` pelo `id` devolvido:

```bash
curl -s http://localhost:7300/a2a -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":2,"method":"SendMessage","params":{"message":{"messageId":"msg-2","role":"ROLE_USER","taskId":"<id-da-task>","parts":[{"text":"escolha=sala-mirante"}]}}}'
```

Para o estado corrente, `GetTask` com o mesmo `id`:

```bash
curl -s http://localhost:7300/a2a -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":3,"method":"GetTask","params":{"id":"<id-da-task>"}}'
```

No stderr do servidor MCP, cada request sai em uma linha:

```
<instante> mcp method=tools/call id=7 traceparent=00-<trace-id>-<span-id>-01 capabilities={"elicitation":{"form":{}}} retry=sim status=200 resultado=complete
```

- `traceparent` traz o trace-id que o validador imprimiu na primeira linha.
- O primeiro `tools/call` do agente vem depois de um `tools/list`.
- O par de `tools/call` de uma reserva pausada tem ids diferentes: o primeiro termina em `resultado=input_required` e o segundo, com `retry=sim`, em `resultado=complete`.

## Saída do validador

Última execução, com os dois processos recém-iniciados a partir de um clone limpo, seguindo os comandos acima:

```text
trace-id desta execucao: 5102828a765b082b747b215faf928220
procure esse valor no stderr do servidor MCP para conferir a propagacao do traceparent.

PASS 01 tools/list traz as tres tools
PASS 02 toda tool tem inputSchema de objeto
PASS 03 listar_salas devolve structuredContent e o mesmo JSON em texto
PASS 04 _meta sem protocolVersion devolve -32602 e HTTP 400
PASS 05 _meta sem clientCapabilities devolve -32602 e HTTP 400
PASS 06 tool inexistente e recusada, por -32602 ou por isError
PASS 07 resources/read de politica://uso devolve a politica
PASS 08 resources/read de URI inexistente devolve -32602
PASS 09 sala inexistente devolve isError com a mensagem exata
PASS 10 fora da janela devolve isError com a mensagem exata
PASS 11 duracao acima de 2h devolve isError com a mensagem exata
PASS 12 intervalo invertido devolve isError com a mensagem exata
PASS 13 conflito devolve input_required com inputRequests e requestState
PASS 14 a elicitation e form mode e oferece as alternativas na ordem certa
PASS 15 conflito sem a capability elicitation devolve -32021 e HTTP 400
PASS 16 retry com inputResponses e requestState conclui a reserva
PASS 17 requestState adulterado e rejeitado com -32602
PASS 18 argumentos adulterados no retry nao tomam efeito
PASS 19 recusa conclui sem reservar e sem isError
PASS 20 conflito sem alternativa possivel devolve isError com a mensagem exata

PASS 21 agent card responde 200 no well-known com JSON
PASS 22 o card declara a interface JSON-RPC com url e versao 1.0
PASS 23 o card declara a skill reservar-sala
PASS 24 SendMessage com sala livre conclui a Task
PASS 25 o artifact chama reserva e traz a versao da politica
PASS 26 GetTask devolve id, contextId e estado corrente
PASS 27 SendMessage com sala ocupada pausa a Task
PASS 28 a Task pausada lista as alternativas na ordem certa
PASS 29 escolha fora do enum mantem a Task pausada
PASS 30 a continuacao conclui a Task na sala escolhida
PASS 31 SendMessage em Task terminal e recusado
PASS 32 a recusa termina a Task em CANCELED
PASS 33 duas Tasks pausadas ao mesmo tempo concluem cada uma com a sua reserva
PASS 34 nenhuma resposta A2A carrega o requestState
PASS 35 sala inexistente termina a Task em FAILED com a mensagem da tool
PASS 36 o agente e deterministico: o mesmo pedido produz a mesma pausa

resumo: 36 passaram, 0 falharam, de 36 verificacoes
```

O processo terminou com código de saída 0.
