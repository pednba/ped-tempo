# PED Tempo

*[English](README.en.md)*

Quanto tempo eu passo em cada projeto, medido e reconstruído, e perguntado por conversa.

Trabalho para vários clientes ao mesmo tempo, com agentes de IA rodando no meio. Eu queria saber três coisas que nenhuma ferramenta pronta juntava: quantas horas foram para cada projeto, quantas horas faltam para o teto semanal de um contrato e quanto do trabalho foi meu e quanto foi dos robôs. O PED Tempo faz isso e responde pelo Claude (ou outro cliente MCP):

> **Você:** quanto falta para o teto do Cliente A nesta semana?
> **Claude:** 7,4 h de 20 h. No ritmo de segunda e terça, você fecha em 18,5 h, dentro do teto.

É um projeto pessoal, aberto como portfólio. Funciona no meu dia a dia; não é um produto com suporte. Se você quer só medir apps e abas, o [ActivityWatch](https://activitywatch.net) é mais completo para isso.

## O que ele faz diferente

- **Classifica por projeto, não por app.** Regras sobre perfil do Chrome, grupo de abas, domínio, título da janela, pasta da sessão do Claude, repositório e agenda. Regra nova vale também para o passado, porque o dado fica cru e a classificação é feita na leitura.
- **Separa perfis e grupos de abas do Chrome.** Uma extensão por perfil diz ao agente qual perfil está em foco e o nome do grupo da aba ativa. Um perfil usado para vários projetos se resolve agrupando as abas.
- **Reconstrói o passado.** Commits, sessões do Claude e reuniões viram blocos de tempo **estimado**, sempre mostrados à parte do **medido**. Hora estimada nunca se passa por hora medida.
- **Desconta os robôs.** Sessão não interativa do Claude (`claude -p`, SDK) e commit de conta de agente viram "horas de robô", fora do total.
- **Teto semanal e valor da hora.** Aviso por webhook ao cruzar 80% e 100% do teto; valor faturado ÷ horas do período, com projeção do período em curso.
- **MCP como tela.** `horas`, `teto`, `sem_projeto` e `classificar`. O que ficou sem projeto se resolve numa frase: "põe o domínio x no Cliente A".

## Peças

| Peça | O que é |
|---|---|
| `tempo.py` | Núcleo: guarda em SQLite, importa as fontes, junta minuto a minuto e agrega. Só biblioteca padrão do Python 3.11+ |
| `tempo_mcp.py` | Servidor MCP por stdio. Lê o banco direto; não abre porta |
| `servidor.py` + `tempo_http.py` | Recebe os minutos do agente e serve as rotas `/tempo/*`. `tempo_http.py` deixa outro servidor (um painel próprio) hospedar as mesmas rotas |
| `agente/` | Agente do Windows em Go, sem cgo: janela em foco, ociosidade e bandeja com o projeto atual. Manda minutos a cada 5 min e se atualiza sozinho pelo servidor |
| `extensao/` | Extensão do Chrome (MV3), uma cópia por perfil |

```
Windows                                         Servidor (a mesma máquina ou uma rede privada)
agente (bandeja) ──── minutos a cada 5 min ───▶ servidor.py ── tempo.db ◀── tempo_mcp.py ◀── Claude
extensão (perfil, grupo, domínio) ─▶ agente       ▲ a cada 15 min: sessões do Claude, GitHub, atas
```

## Começo rápido

```sh
git clone https://github.com/pednba/ped-tempo && cd ped-tempo
mkdir -p ~/.config/ped-tempo && cp exemplo.json ~/.config/ped-tempo/config.json   # edite projetos e regras
python3 tempo.py importar --desde 2026-01-01      # histórico estimado: sessões do Claude e GitHub (gh)
claude mcp add --scope user ped-tempo -- python3 "$PWD/tempo_mcp.py"
```

Só com isso você já pergunta as horas estimadas. Para medir de verdade:

```sh
python3 servidor.py                               # escuta em 127.0.0.1:8005 (TEMPO_ESCUTA muda)
cd agente && GOOS=windows GOARCH=amd64 CGO_ENABLED=0 go build -trimpath \
  -ldflags "-s -w -H windowsgui -X main.versao=0.1.0 -X main.painelPadrao=http://127.0.0.1:8005" -o tempo-agente.exe .
python3 ../tempo.py publicar-agente tempo-agente.exe 0.1.0 && python3 ../tempo.py publicar-extensao ../extensao
```

Rode o `tempo-agente.exe` no Windows uma vez: ele se copia para `%LOCALAPPDATA%\tempo`, entra no início do Windows e baixa a extensão para `%LOCALAPPDATA%\tempo\extensao`. Em cada perfil do Chrome: `chrome://extensions` → modo do desenvolvedor → "Carregar sem compactação" → essa pasta, e dê um rótulo ao perfil (é o que as regras de `perfil` casam).

## Configuração

Um JSON; o modelo comentado é o `exemplo.json`. Caminhos: `TEMPO_CONFIG` (ou `~/.config/ped-tempo/config.json`), `TEMPO_ESTADO` (ou `~/.local/state/ped-tempo`), `TEMPO_FUSO` (padrão `America/Sao_Paulo`). A semana começa na segunda.

- **Prioridade num minuto medido:** regra criada por conversa ou pela tela > regra da configuração > sessão do Claude no mesmo minuto > projeto da bandeja > sem projeto. Reunião da agenda vale por cima de tudo.
- **Campos das regras:** `app`, `perfil`, `grupo`, `dominio`, `caminho`, `titulo` (notebook e Chrome); `pasta`, `pasta_sessao` (Claude); `repo`, `evento`, `etiquetas` (GitHub); `agenda`, `titulo`, `convidados`, `pasta_ata` (agenda e atas); `fonte` em todos. Glob, sem diferenciar maiúsculas nem acentos. Mais de um campo na mesma regra: todos precisam casar.
- **Estimativa:** rastros a até `estimativa.intervalo_min` (15) um do outro formam um bloco, com `folga_min` (5) em cada ponta.
- **Notebook parado:** minuto em que o notebook está ligado mas sem teclado nem mouse apaga a estimativa só se houve uso dele a até `estimativa.presente_min` (10) minutos. Parado há mais tempo, a estimativa fica: você pode estar trabalhando em outro aparelho.
- **Robôs:** só contam as contas do GitHub em `contas_humanas`; no Claude, só `entrypoint: cli` fora de `claude.pastas_robo`.
- **Privacidade:** o que `sem_projeto` devolve vai para o modelo. Regras em `privado` tiram da lista grupos e títulos; sobra só a soma em minutos. O agente guarda app, perfil, domínio, começo do caminho e título curto da janela. Não captura tela nem teclas, só o instante da última entrada.
- **Agenda:** `python3 tempo.py importar-arquivo agenda eventos.json` com `[{chave, inicio, fim, campos}]`. A leitura de atas pelo Drive (`atas`) depende de uma ponte própria e é opcional.

## Segurança

O servidor não tem senha nem TLS. Rode na mesma máquina do agente ou numa rede privada (uso o Tailscale) e liste os aparelhos em `notebook_ips`. A autoatualização do agente confere o SHA-256 que o próprio servidor publica: quem controla o servidor controla o que o agente roda. Não exponha o servidor na internet.

## Limites conhecidos

- O agente lê a janela em foco só no Windows. Em outros sistemas ele compila, mas não mede.
- Código, mensagens e nomes de campo em português.
- O `.exe` não é assinado; o SmartScreen pode reclamar.
- O Claude apaga sessões antigas (`cleanupPeriodDays`, 30 dias por padrão). Importe com frequência, ou aumente esse prazo.

## Testes

```sh
python3 -m unittest discover -s testes -t .
cd agente && go test ./...
```

## Licença

MIT. Feito por [Pedro Cunha](https://pedconsultoria.com).
