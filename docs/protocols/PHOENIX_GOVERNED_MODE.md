# Modo governado e executor do Phoenix

Status: **implementado e testado neste repositório; desligado de fábrica**.
Contrato: RFC-0040 do Phoenix OS, parte 5.

    Lyra pensa. Phoenix governa. The Hands age.

## O modo governado

Com o modo ligado, `ActionRegistry.execute` recusa todas as ações com
`PHOENIX_AUTHORITY_NOT_CONNECTED`, também as que só leem. A janela, o ciclo de
ferramentas e a sequência de ações passam por esse método, então a trava fica
num ponto só. O registro também não calcula o risco nem monta a prévia, porque
as duas coisas podem olhar o disco, e ninguém é chamado a confirmar uma ação
que será recusada.

| Ajuste | O que vale |
| --- | --- |
| não existe | desligado |
| `off` | desligado |
| `on` | ligado |
| existe, mas não dá para ler ou entender | ligado |

- Fica em `%LOCALAPPDATA%\TheOS\settings\governed-mode.txt`.
- Só a caixa "Modo governado" da janela grava esse arquivo. Nenhuma ação,
  modelo ou mensagem tem esse poder.
- É lido a cada execução. Uma janela já aberta obedece à mudança e a mostra em
  até 2 segundos.
- Uma ação que já tinha começado quando o modo foi ligado termina.

A confirmação local (`LEGACY_LOCAL_APPROVAL_BRIDGE`) continua como era e não
vale como aprovação do Phoenix.

## O executor

`src/governed_executor.py` é iniciado pelo Phoenix, nunca por uma pessoa. Ele
só carrega `theos.governed` e a biblioteca padrão: não carrega a janela, o
modelo nem as outras ações. Conversa por dois canais (entrada e saída padrão),
uma ordem assinada por vez.

Para cada ordem, nesta sequência:

1. confere assinatura, sessão, número, validade e se o programa está na lista
   que o Phoenix entregou no começo;
2. recusa se o próprio executor estiver com privilégio de administrador;
3. segura o arquivo e a pasta de trabalho, para ninguém trocar, renomear ou
   apagar, e recusa atalho, junção ou outro nome do mesmo caminho;
4. confere o SHA-256 do arquivo;
5. confere de novo a validade da ordem e o modo governado;
6. cria o processo parado, confere que ele é mesmo aquele arquivo e só então o
   deixa rodar.

O programa nasce sem argumento, sem os canais do executor e com as variáveis
que o Windows dá a esse usuário, não com as do Phoenix. Ele fica fora da sessão
do executor e continua aberto depois que a tarefa acaba.

A resposta é uma de três: criado, não criado (com o motivo) ou não sei. O
executor não procura programa por nome, não usa `PATH`, não olha se há um
processo com o mesmo nome e não tenta de novo.

## Usar com o Phoenix

- `package_root` é a pasta `src`, e `interpreter` é o Python 3.14.
- O executor só usa a biblioteca padrão. O Python instalado serve e carrega
  menos coisa que o do `.venv`, que também executa os arquivos `.pth` dos
  pacotes instalados.
- Qualquer mudança em `src` muda o digest, e o Phoenix recusa o executor até o
  operador conferir e copiar o novo valor de `phoenix config digests`.

## Limites

- O modo fecha as portas do produto. Não é uma caixa isolada: o mesmo usuário do
  Windows pode desligá-lo, editar o arquivo ou abrir programas à mão.
- Com o modo **desligado**, uma ação que grava arquivos poderia gravar também o
  ajuste. Com ele ligado, nenhuma ação roda.
- A memória da LYRA e a conversa com o modelo não são ações do The Hands e
  continuam funcionando.
- O digest não cobre o interpretador nem as bibliotecas que um programa carrega.
- O Phoenix 0.40.0 completo já abriu por aqui o Bloco de Notas, a Calculadora e um
  programa de teste, no Windows 10, com uma pessoa aprovando cada vez. Outros
  programas e outras versões do Windows não foram testados.
