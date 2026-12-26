# Modo governado e executor do Phoenix

Status: **implementado e testado neste repositório; desligado de fábrica**.
Contrato: RFC-0040 (abrir um programa) e RFC-0041 (fechar uma janela) do Phoenix OS.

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

A conversa tem duas versões, e o Phoenix escolhe uma ao abrir a sessão. A versão 1
só abre programas. Na versão 2, o Phoenix diz, para cada programa da lista, o que
pode ser pedido: abrir, fechar uma janela ou os dois.

### Abrir um programa

Nesta sequência:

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

### Pedir que uma janela feche

A ordem traz o alvo exato que a pessoa aprovou: número da janela, linha de
execução, processo, hora em que o processo começou e os códigos SHA-256 do tipo e
do título da janela. Nenhum texto escrito pelo programa passa pela conversa.
Nesta sequência:

1. confere assinatura, sessão, número, validade e se a lista permite fechar janela
   desse programa;
2. lê de quem é a janela agora e recusa se for outra linha, outro processo ou outra
   hora de início;
3. recusa se o programa tiver mais permissão que o executor, porque o Windows não
   barra esse pedido, ou se não for o arquivo da lista;
4. só então lê o tipo e o título, e recusa se algum mudou;
5. recusa o que a pessoa não vê como janela (escondida, balão, caixa que pertence a
   outra janela), console e partes da área de trabalho;
6. recusa se o programa parou de responder ou já está com uma pergunta aberta;
7. confere de novo a validade da ordem e o modo governado;
8. manda uma vez o mesmo comando do X da janela.

Ler não manda mensagem ao programa, então um programa travado não prende o
executor. Nada aqui usa a ação `close_window`, o registro de nomes nem a confirmação
local. O executor não encerra processo, não aperta tecla e não tenta de novo.

A resposta é pedido feito ou pedido não feito (com o motivo). "Pedido feito" quer
dizer que o Windows aceitou o comando, e não que a janela fechou. Quem olha a tela e
diz o que aconteceu é o Phoenix.

## Usar com o Phoenix

- `package_root` é a pasta `src`, e `interpreter` é o Python 3.14.
- O executor só usa a biblioteca padrão. O Python instalado serve e carrega
  menos coisa que o do `.venv`, que também executa os arquivos `.pth` dos
  pacotes instalados.
- Qualquer mudança em `src` muda o digest, e o Phoenix recusa o executor até o
  operador conferir e copiar o novo valor de `phoenix config digests`.
- Para fechar janelas, o executor precisa entender a versão 2. O anterior só abre
  programas, e o `phoenix doctor` responde `outdated`.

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
- O pedido de fechar já foi testado com o Phoenix completo no Windows 10, com uma
  pessoa aprovando cada vez: o WordPad, com e sem texto por salvar, e um programa
  de teste. A janela de um programa aberto como administrador foi recusada. O Bloco
  de Notas foi testado só com respostas automáticas. Não foram testados aplicativo
  da loja, outra área de trabalho virtual e outras versões do Windows.
