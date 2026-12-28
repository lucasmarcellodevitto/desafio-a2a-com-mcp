# A Ponte: um agente A2A com MCP por dentro

Reserva de salas de reunião em dois processos separados, que só conversam por HTTP:

```
cliente A2A ──SendMessage/GetTask──> agente (7300) ──tools/list, resources/read, tools/call──> servidor MCP (7301)
```

- [`servidor-mcp/`](servidor-mcp): servidor MCP em Streamable HTTP, revisão `2026-07-28`. Concentra todas as regras de sala.
- [`agente/`](agente): cliente MCP por dentro e servidor A2A v1.0 por fora. Só traduz protocolo e não usa LLM.

## Como rodar

Você precisa de Python 3.10 ou superior e do [`uv`](https://docs.astral.sh/uv/). Sem `uv`, veja [Com venv e pip](#com-venv-e-pip). Todos os comandos partem da raiz do repositório:

```bash
git clone https://github.com/lucasmarcellodevitto/desafio-a2a-com-mcp.git
cd desafio-a2a-com-mcp
```

**Terminal 1: servidor MCP.** O primeiro comando gera a chave que protege o `requestState` e a exporta. Sem ela, ou com menos de 32 bytes, o servidor não sobe.

```bash
export REQUEST_STATE_SECRET="$(python3 -c 'import secrets; print(secrets.token_hex(32))')"
cd servidor-mcp
uv run python servidor.py
```

O log de cada request sai no stderr deste terminal.

**Terminal 2: agente.** Ele não precisa da chave.

```bash
cd agente
uv run python agente.py
```

**Terminal 3: validador**, com os dois processos recém-iniciados.

```bash
python3 validador/validar.py --agente http://localhost:7300 --mcp http://localhost:7301
```

### Ao reiniciar

- **Reinicie os dois processos depois de rodar o validador.** Ele deixa reservas em memória, e a `sala-garagem` das 14h fica sem alternativas. Sem reiniciar, o pedido manual abaixo termina em `TASK_STATE_FAILED`.
- **Reinicie o servidor MCP no mesmo terminal, sem repetir o `export`.** Um `requestState` emitido antes do reinício só é aceito com a mesma chave.

### Conferência manual

Pedido de uma sala ocupada, que deixa a Task em `TASK_STATE_INPUT_REQUIRED` com `alternativas: sala-fusca, sala-mirante`:

```bash
python3 -c "import json; print(json.dumps(json.load(open('exemplos/wire/08-a2a-send-message.json'))['request']['body']))" |
  curl -s http://localhost:7300/a2a -H 'Content-Type: application/json' -d @-
```

Copie o `id` da Task (`task-...`) da resposta e continue com `escolha=<id da sala>` ou `escolha=recusar`:

```bash
TASK=task-cole-o-id-aqui
curl -s http://localhost:7300/a2a -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":2,"method":"SendMessage","params":{"message":{"messageId":"msg-2","role":"ROLE_USER","taskId":"'$TASK'","parts":[{"text":"escolha=sala-mirante"}]}}}'
curl -s http://localhost:7300/a2a -H 'Content-Type: application/json' -d '{"jsonrpc":"2.0","id":3,"method":"GetTask","params":{"id":"'$TASK'"}}'
```

### Conferência direta no servidor MCP

Reinicie o servidor MCP antes, se o validador já rodou. O transporte exige que os headers repitam a versão, o método e a tool do corpo; sem eles, a resposta é `-32020`. Defina estas funções no terminal 3, na raiz do repositório, e use o mesmo terminal até o fim:

```bash
mcp() {
  curl -s -w '\nHTTP %{http_code}\n' http://localhost:7301/mcp -d @- \
    -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
    -H 'MCP-Protocol-Version: 2026-07-28' -H 'Mcp-Method: tools/call' -H 'Mcp-Name: reservar_sala'
}
pedido() {
  python3 -c "import json; print(json.dumps(json.load(open('exemplos/wire/03-tools-call-conflito-input-required.json'))['request']['body']))"
}
retry() {
  pedido | python3 -c "
import json, sys
corpo = json.load(sys.stdin)
corpo['id'] = 4
corpo['params']['requestState'] = sys.argv[1]
corpo['params']['inputResponses'] = {'escolha_de_sala': {'action': 'accept', 'content': {'sala': 'sala-fusca'}}}
print(json.dumps(corpo))" "$1"
}
```

**`requestState` adulterado.** Guarda o estado de uma pausa, troca um caractere e reenvia. Resposta: `-32602`.

```bash
ESTADO=$(pedido | mcp | head -n 1 | python3 -c "import json, sys; print(json.load(sys.stdin)['result']['requestState'])")
ADULTERADO=$(python3 -c "import sys; e = sys.argv[1]; print(e[:50] + ('B' if e[50] == 'A' else 'A') + e[51:])" "$ESTADO")
retry "$ADULTERADO" | mcp
```

**Retry depois de reiniciar.** Pare o servidor MCP com Ctrl+C e, no mesmo terminal 1, rode de novo só o comando que sobe o servidor, sem o `export`. Depois envie o estado original. A reserva é concluída na `sala-fusca`.

```bash
retry "$ESTADO" | mcp
```

**Cliente sem elicitation.** O mesmo pedido, sem declarar a capability. Resposta: `-32021` com HTTP 400.

```bash
pedido | sed 's/"elicitation": {"form": {}}//' | mcp
```

### Testes automatizados

O fluxo de ponta a ponta sobe os próprios processos em portas livres. Ele inclui o que o validador não alcança, como adulterar o `requestState` e reiniciar o servidor MCP com uma Task pausada. Rode depois de instalar as dependências, o que o primeiro `uv run` de cada pasta já faz:

```bash
python3 testes/fluxo_avaliador.py
(cd servidor-mcp && uv run python -m unittest)
(cd agente && uv run python -m unittest)
```

### Com venv e pip

No lugar do `uv run` de cada terminal, depois do mesmo `export` no terminal 1:

```bash
# terminal 1
cd servidor-mcp
python3 -m venv .venv
.venv/bin/pip install .
.venv/bin/python servidor.py
```

```bash
# terminal 2
cd agente
python3 -m venv .venv
.venv/bin/pip install .
.venv/bin/python agente.py
```

### Variáveis de ambiente

| Variável | Processo | Padrão |
|---|---|---|
| `REQUEST_STATE_SECRET` | servidor MCP | obrigatória, sem padrão |
| `MCP_HOST`, `MCP_PORTA` | servidor MCP | `127.0.0.1`, `7301` |
| `DADOS_DIR` | servidor MCP | `dados/` do repositório |
| `AGENTE_HOST`, `AGENTE_PORTA` | agente | `127.0.0.1`, `7300` |
| `AGENTE_URL` (URL publicada no Agent Card) | agente | `http://localhost:7300/a2a` |
| `MCP_URL` | agente | `http://127.0.0.1:7301/mcp` |

## Onde a ponte acontece

A ponte está em [`agente/ponte.py`](agente/ponte.py). Na ida, `Ponte._chamar` recebe o `input_required` cru do servidor MCP, e [`Ponte._pausar`](agente/ponte.py#L120-L126) guarda o `requestState` ligado ao id da Task e a coloca em `TASK_STATE_INPUT_REQUIRED`, com a linha `alternativas: ...` na ordem do `enum`. Na volta, [`Ponte.continuar`](agente/ponte.py#L67-L83) recebe o `SendMessage` com o `taskId`, recupera a pausa daquela Task e repete a chamada original. O `requestState` volta ao servidor em [`ClienteMcp.reservar`](agente/cliente_mcp.py#L134-L150), sem modificação, junto com o `inputResponses` na mesma chave que veio no `inputRequests`. É um `tools/call` novo, com outro id de JSON-RPC, e não a continuação de uma chamada aberta.

## Decisões técnicas

### `requestState`

- **Proteção:** AES-256-GCM, pelo `RequestStateSecurity` do SDK oficial, com a chave derivada de `REQUEST_STATE_SECRET`. O estado é cifrado e autenticado: trocar um caractere resulta em `-32602`.
- **Validade:** 15 minutos. Depois disso, `-32602`.
- **Conteúdo:** o pedido original e as alternativas oferecidas. O servidor não guarda nada entre a pausa e o retry, por isso a resposta funciona mesmo depois de ele reiniciar.
- **Retry com argumentos diferentes dos selados:** recusado com `-32602`. A reserva é sempre feita a partir do pedido selado.
- **Sala ocupada durante a pausa:** o servidor recalcula as alternativas e pergunta de novo, e a Task continua pausada.
- **No agente:** o valor é opaco. Ele fica fora do objeto da Task, então não entra em nenhuma resposta A2A nem no log.

### Estado das Tasks

As Tasks ficam em memória, no processo do agente, em um dicionário por id. As pausas ficam em outro dicionário, também por id da Task, o que permite várias Tasks pausadas ao mesmo tempo. Reiniciar o agente apaga as Tasks; reiniciar o servidor MCP não as afeta.

### Escolhas onde o enunciado não define

- Pedido fora do formato termina a Task em `TASK_STATE_FAILED`, com o formato esperado na mensagem.
- Data que não é ISO 8601 é erro de execução da tool (`isError: true`). Data sem fuso é lida no horário de São Paulo.
- Se o servidor MCP estiver fora do ar no momento de um pedido ou de uma escolha, aquela Task termina em `TASK_STATE_FAILED`. O agente continua no ar e atende os próximos pedidos.

### Limitações dos SDKs

Versões travadas: `mcp` 2.3.0 no projeto; `a2a-sdk` 1.4.1 foi avaliado e não é usado.

**1. O SDK do MCP atende requests sem `_meta` quando falta o header `MCP-Protocol-Version`.** Só o header decide entre o fluxo atual e o antigo, de handshake (`mcp/server/streamable_http_manager.py`):

```python
# TODO(L49): header-only era-routing for now; body-primary classification
# is a follow-up. [...]
if pv is not None and pv not in HANDSHAKE_PROTOCOL_VERSIONS:
    await handle_modern_request(...)
    return
```

O enunciado exige recusar esses requests. [`servidor-mcp/revisao.py`](servidor-mcp/revisao.py) encaminha todos para a validação atual do próprio SDK, que responde `-32602` com HTTP `400`. Como consequência, clientes de revisões antigas não são atendidos, e o MCP Inspector precisa de `--protocol-era modern`.

**2. O cliente do SDK não consegue declarar só o form mode.** Ele declara elicitation apenas quando há um callback, e sempre com o modo `url` junto (`mcp/client/session.py`, `_build_capabilities`):

```python
elicitation = (
    types.ElicitationCapability(form=types.FormElicitationCapability(), url=types.UrlElicitationCapability())
    if self._elicitation_callback is not _default_elicitation_callback
    else None
)
```

O agente precisa declarar exatamente `{"elicitation": {"form": {}}}`, e um callback responderia à pergunta antes de ela chegar ao cliente A2A. A classe `SessaoDoAgente`, em [`agente/cliente_mcp.py`](agente/cliente_mcp.py#L95-L99), sobrescreve esse método. Ele é privado, mais um motivo para manter a versão travada.

**3. O `a2a-sdk` trata a falta do header `A2A-Version` como versão 0.3 e recusa o request** (`a2a/utils/version_validator.py`):

```python
"""If the header is missing or empty, it is interpreted as `constants.PROTOCOL_VERSION_0_3` ('0.3').
If the version in the header does not match the `expected_version` (major and minor parts),
a `VersionNotSupportedError` is raised."""
```

O validador e os exemplos de wire não enviam esse header. Por isso o lado A2A foi escrito direto em Starlette, com os dois métodos exigidos, `SendMessage` e `GetTask`.

## Saída do validador

Execução com os dois processos recém-iniciados, a partir de um clone limpo. Código de saída: 0.

```
trace-id desta execucao: 6e0fe8d1a908edb820fb33e9c58e2cb6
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
