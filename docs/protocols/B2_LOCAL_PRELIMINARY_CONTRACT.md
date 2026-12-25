# B2 — Contratos preliminares locais (sem integração)

Status: **protótipo isolado, não integrado, não autoritativo**.

## Responsabilidades preservadas

- LYRA produz propostas e interpreta resultados; não autoriza operações.
- Phoenix 0.40 futuramente decidirá e comprovará autorização. Nenhum código
  ou configuração do Phoenix foi acessado ou alterado neste bloco.
- The Hands executará apenas efeitos concretos admitidos pelo futuro contrato
  verificado, respeitando também validações técnicas e limites locais.

## Contrato disponível

`ExecutionProposal` é a descrição imutável de uma intenção pré-existente,
identificada por `request_id`, nome da ação, versão e SHA-256 sobre uma forma
JSON canônica dos parâmetros, vinculada à identidade e versão da proposta.
Não contém a autorização, dados brutos dos parâmetros ou um método de execução.
Entradas não JSON, nomes inválidos, estruturas profundas e payloads acima de
16 KiB são recusados; construir uma proposta **não concede permissão**.

`UnconnectedPhoenixBoundary` é um protótipo de negação incondicional.
A decisão é sempre `PHOENIX_AUTHORITY_NOT_CONNECTED` e o resultado existente
`ActionResult` indica `success=False`, `effect_dispatched=False` e
`postcondition_verified=False`. Qualquer suposta autorização enviada pelo
modelo ou usuário é ignorada, mesmo com `allowed=True`. O callback de execução
não é invocado. Não há aceitação de grants, criptografia de grants, verificação
de identidade ou conexão com Phoenix.

## Pontos deliberadamente não modificados

Não há importação destes módulos pelo `bootstrap.py`, pela janela Qt ou pelo
`ToolLoopExecutor`. Permanecem inalterados o `ActionRegistry`, a ponte local
`LEGACY_LOCAL_APPROVAL_BRIDGE`, os catálogos de ferramentas, os adaptadores
Windows, as aprovações atuais e as 62 ações registradas.

## Testes isolados e próxima decisão

Testes locais verificam imutabilidade, fingerprints determinísticos, limites,
negação com autorização falsa, não despacho e ausência de ligação ao runtime.
Esses testes **não** demonstram integração nem segurança de um Phoenix real.

Qualquer substituição da ponte provisória ou habilitação de execução via
autorização Phoenix exige revisão do contrato real, identidade do emissor,
proteção contra replay, validade, revogação, vinculação de argumentos,
neutralização de caminhos alternativos e autorização arquitetural explícita.
