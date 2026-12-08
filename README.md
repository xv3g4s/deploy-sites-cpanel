# deploy-sites-cpanel

Publica site estático do GitHub no cPanel da HostGator (`sh-pro86`) a cada push
na `main`. Há backup antes de escrever, volta-atrás automática e smoke pelo
domínio público. Missão #177 do cockpit; o inventário dos sites está em
`xv3g4s/cockpit` → `docs/sites-cpanel.md`.

## Como um repo de site passa a publicar sozinho

1. Copie [`exemplo/chamada.yml`](exemplo/chamada.yml) para
   `.github/workflows/publicar-cpanel.yml` e ajuste `dominio` e `pasta`
   (e `build`, se houver).
2. Cadastre no repo os segredos `CPANEL_HOST`, `CPANEL_USER` e `CPANEL_TOKEN`.
   O token mora no cofre (`cdp:agencia:hostgator:cpanel`). Não cole em commit,
   issue nem chat.
3. Faça push na `main` (ou rode o workflow à mão). O resumo da execução mostra
   a URL, o commit e o backup.

| Entrada | Padrão | O que faz |
|---|---|---|
| `dominio` | — | Domínio no cPanel. A pasta é lida do cPanel (`DomainInfo/domains_data`). |
| `pasta` | `public` | Pasta do repo que vai para o ar. |
| `subpasta` | vazio | Caminho abaixo da raiz do domínio. |
| `build` | vazio | Comando rodado antes (ex.: `python3 construtor.py`). |
| `caminhos` | `/` | Caminhos do smoke. Cada um tem de dar HTTP 200. |
| `ignorar` | `.git .github .gitignore .cpanel.yml node_modules README.md` | O que não sobe. |
| `acao` | `publicar` | `voltar` desfaz o último deploy no ar. |

## O que acontece em cada deploy

1. Monta um zip da `pasta` com `deploy-info.txt` (repo, commit, data, execução).
2. Antes de escrever, compacta no servidor **só o que vai ser sobrescrito**:
   `~/.deploys/<alvo>/antes/<id>.zip`.
3. Sobe o zip para `~/.deploys/<alvo>/releases/` e extrai por cima da pasta do
   site. O que não está na release não é tocado. **Nada é apagado do site.**
4. Smoke via Cloudflare: HTTP 200 em cada caminho e `deploy-info.txt` com o
   commit novo. As URLs levam `?deploy=<commit>`, para não aceitar cópia em cache.
5. Se o smoke falhar, o deploy extrai o zip do passo 2 de volta, confere de novo
   e termina vermelho.

`~/.deploys/<alvo>/estado.json` guarda o histórico. São mantidos os 10 deploys
mais novos e **sempre o primeiro**, que é o backup do site de antes da automação.
A poda apaga só zips criados pelo próprio deploy, dentro de `~/.deploys`.

Proteções:

- domínio fora da conta: erro;
- raiz servida por mais de um domínio (a `public_html` do domínio principal):
  só com `permitir_raiz_compartilhada`;
- `subpasta` com `..`: erro;
- pasta sem `index.html`: erro.

## Voltar atrás

Rode o workflow do site à mão com `acao: voltar`. Ele restaura o que estava no
ar antes do último deploy bem-sucedido.

## API do cPanel usada (e por quê)

- UAPI `Fileman/upload_files`: cria e sobrescreve. `save_file_content` só edita
  arquivo que já existe.
- API2 `Fileman::mkdir`: não há `Fileman/mkdir` na UAPI deste servidor.
- API2 `Fileman::fileop` com `compress`, `extract` e `unlink`. Foram provados no
  sandbox em 08/12/2026: `extract` sobrescreve e `compress` com vários itens
  grava os caminhos relativos à pasta.

## Testes

    python3 -m unittest discover -s tests -v

Rodam contra um cPanel falso em memória. O workflow **Teste no sandbox** publica
`exemplo/site` em `https://link.riquelmevegas.com.br/sites/_deploy-teste/` e
confere pelo Cloudflare.
