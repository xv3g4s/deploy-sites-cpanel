#!/usr/bin/env python3
"""Publica uma pasta estática no cPanel da HostGator, com backup e volta-atrás.

Só biblioteca padrão. Fala com o cPanel pela API (UAPI e API2) com um token:
nada de FTP, nada de senha.

    python3 deploy.py publicar --dominio vegasaceleradora.com.br --pasta public
    python3 deploy.py voltar   --dominio vegasaceleradora.com.br

Ambiente: CPANEL_HOST, CPANEL_USER, CPANEL_TOKEN (obrigatórios), CPANEL_PORT
(padrão 2083). O token nunca é impresso.

Publicar, passo a passo:
  1. acha a pasta do domínio no cPanel (DomainInfo/domains_data); nunca adivinha;
  2. monta o zip da release com deploy-info.txt (repo, commit, data);
  3. ANTES de escrever, compacta no servidor tudo o que a release vai
     sobrescrever (.deploys/<alvo>/antes/<id>.zip);
  4. sobe o zip e extrai por cima da pasta do site (unzip -o). Arquivo que não
     está na release não é tocado: nada é apagado do site;
  5. smoke pelo domínio público (Cloudflare): HTTP 200 em cada caminho e o
     deploy-info.txt com o commit novo;
  6. smoke falhou = extrai o zip do passo 3 de volta e sai com erro.

Voltar: extrai o "antes" do último deploy bem-sucedido (volta ao que estava
no ar antes dele) e confere de novo.

Tudo o que o deploy guarda fica em ~/.deploys/<alvo>/, fora da pasta servida.
"""
import argparse
import datetime as dt
import fnmatch
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile

IGNORAR_PADRAO = ".git .github .gitignore .cpanel.yml node_modules README.md"
# Nunca vão para o ar, qualquer que seja --ignorar: o .git e a cópia desta ferramenta
# que o workflow reutilizável baixa dentro do repo do site.
SEMPRE_IGNORAR = (".git", ".deploy-sites-cpanel")
TIMEOUT = 120


class Erro(Exception):
    pass


# ---------------------------------------------------------------- cPanel ----

class CPanel:
    """Cliente mínimo da API do cPanel. `abrir` é injetável (testes)."""

    def __init__(self, host, user, token, port=2083, abrir=None, esquema="https"):
        if not (host and user and token):
            raise Erro("Faltam CPANEL_HOST, CPANEL_USER ou CPANEL_TOKEN nos segredos do repo.")
        self.base = "%s://%s:%s" % (esquema, host, port)
        self.user = user
        self._auth = {"Authorization": "cpanel %s:%s" % (user, token)}
        self._abrir = abrir or urllib.request.urlopen

    def _pedir(self, rota, campos=None, corpo=None, tipo=None):
        url = self.base + rota + ("?" + urllib.parse.urlencode(campos) if campos else "")
        cab = dict(self._auth)
        if tipo:
            cab["Content-Type"] = tipo
        req = urllib.request.Request(url, data=corpo, headers=cab, method="POST" if corpo else "GET")
        try:
            with self._abrir(req, timeout=TIMEOUT) as r:
                bruto = r.read()
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise Erro("O cPanel recusou o token (HTTP %d). Gere outro em cPanel > Segurança > "
                           "Gerenciar tokens da API e atualize CPANEL_TOKEN." % e.code) from None
            raise Erro("cPanel respondeu HTTP %d em %s" % (e.code, rota)) from None
        except (urllib.error.URLError, OSError) as e:
            raise Erro("Sem conexão com o cPanel (%s): %s" % (rota, getattr(e, "reason", e))) from None
        try:
            return json.loads(bruto.decode("utf-8"))
        except ValueError:
            raise Erro("cPanel respondeu algo que não é JSON em %s" % rota) from None

    def uapi(self, modulo, funcao, **campos):
        r = self._pedir("/execute/%s/%s" % (modulo, funcao), campos)
        if not r.get("status"):
            raise Erro("%s/%s: %s" % (modulo, funcao, "; ".join(r.get("errors") or ["falhou"])))
        return r.get("data")

    def api2(self, funcao, **campos):
        campos.update(cpanel_jsonapi_user=self.user, cpanel_jsonapi_apiversion=2,
                      cpanel_jsonapi_module="Fileman", cpanel_jsonapi_func=funcao)
        r = (self._pedir("/json-api/cpanel", campos).get("cpanelresult") or {})
        if r.get("error") or not (r.get("event") or {}).get("result"):
            raise Erro("Fileman::%s: %s" % (funcao, r.get("error") or "falhou"))
        return r.get("data") or []

    # -- arquivos
    def listar(self, pasta):
        """{nome: 'file'|'dir'} ou None se a pasta não existe."""
        r = self._pedir("/execute/Fileman/list_files", {"dir": pasta, "show_hidden": 1})
        if not r.get("status"):
            return None
        return {x["file"]: x.get("type") for x in (r.get("data") or [])}

    def mkdir_p(self, pasta, home):
        if not pasta.startswith(home + "/"):
            raise Erro("Pasta fora do home: %s" % pasta)
        atual = home
        for parte in pasta[len(home) + 1:].split("/"):
            filhos = self.listar(atual) or {}
            if parte not in filhos:
                self.api2("mkdir", path=atual, name=parte)
            atual += "/" + parte

    def ler(self, pasta, nome):
        r = self._pedir("/execute/Fileman/get_file_content", {"dir": pasta, "file": nome})
        if not r.get("status"):
            return None
        return (r.get("data") or {}).get("content")

    def enviar(self, pasta, nome, dados):
        """Fileman/upload_files: cria ou sobrescreve (save_file_content não cria)."""
        b = uuid.uuid4().hex
        partes = [("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\n\r\n%s\r\n" % (b, k, v)).encode()
                  for k, v in (("dir", pasta), ("overwrite", "1"))]
        partes.append(("--%s\r\nContent-Disposition: form-data; name=\"file-1\"; filename=\"%s\"\r\n"
                       "Content-Type: application/octet-stream\r\n\r\n" % (b, nome)).encode() + dados + b"\r\n")
        partes.append(("--%s--\r\n" % b).encode())
        r = self._pedir("/execute/Fileman/upload_files", corpo=b"".join(partes),
                        tipo="multipart/form-data; boundary=" + b)
        if not r.get("status") or (r.get("data") or {}).get("failed"):
            raise Erro("Upload de %s recusado: %s" % (nome, "; ".join(r.get("errors") or ["falhou"])))

    def compactar(self, itens, destino):
        self.api2("fileop", op="compress", sourcefiles=",".join(itens), destfiles=destino,
                  metadata="zip", doubledecode=0)

    def extrair(self, zip_remoto, pasta):
        d = self.api2("fileop", op="extract", sourcefiles=zip_remoto, destfiles=pasta, doubledecode=0)
        if any(not x.get("result") for x in d):
            raise Erro("Extração de %s falhou: %s" % (zip_remoto, d))
        return d

    def apagar(self, caminho):
        self.api2("fileop", op="unlink", sourcefiles=caminho, doubledecode=0)


def pasta_do_dominio(cp, dominio):
    """(home, document_root) do domínio, lidos do cPanel. Domínio estacionado usa a raiz principal."""
    d = cp.uapi("DomainInfo", "domains_data", format="hash")
    principal = d.get("main_domain") or {}
    home = principal.get("homedir") or ""
    todos = [principal] + list(d.get("addon_domains") or []) + list(d.get("sub_domains") or [])
    for x in todos:
        if isinstance(x, dict) and x.get("domain") == dominio:
            return home, x["documentroot"], _compartilhada(x["documentroot"], d)
    for x in d.get("parked_domains") or []:
        if (x.get("domain") if isinstance(x, dict) else x) == dominio:
            return home, principal["documentroot"], True
    raise Erro("O domínio %s não está nesta conta do cPanel." % dominio)


def _compartilhada(raiz, d):
    """Raiz servida por mais de um domínio (a do principal serve também os estacionados)."""
    principal = d.get("main_domain") or {}
    if raiz == principal.get("documentroot") and d.get("parked_domains"):
        return True
    usos = [x for x in [principal] + list(d.get("addon_domains") or [])
            if isinstance(x, dict) and x.get("documentroot") == raiz]
    return len(usos) > 1


# --------------------------------------------------------------- release ----

def ignorado(rel, padroes):
    partes = rel.split("/")
    return any(fnmatch.fnmatch(p, pad) for p in partes for pad in padroes)


def montar_release(pasta, info, ignorar):
    """(bytes do zip, lista de caminhos). Inclui ocultos (.htaccess); pula o que casar com `ignorar`."""
    if not os.path.isdir(pasta):
        raise Erro("A pasta %s não existe. Rodou o build?" % pasta)
    padroes = ignorar.split() + list(SEMPRE_IGNORAR)
    arquivos = []
    for raiz, dirs, nomes in os.walk(pasta):
        relraiz = os.path.relpath(raiz, pasta)
        dirs[:] = sorted(d for d in dirs
                         if not ignorado(os.path.normpath(os.path.join(relraiz, d)).replace(os.sep, "/"), padroes))
        for n in sorted(nomes):
            rel = os.path.normpath(os.path.join(relraiz, n)).replace(os.sep, "/")
            if not ignorado(rel, padroes) and rel != "deploy-info.txt":
                arquivos.append(rel)
    if "index.html" not in arquivos and "index.php" not in arquivos:
        raise Erro("A pasta %s não tem index.html: nada para publicar." % pasta)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for rel in arquivos:
            with open(os.path.join(pasta, rel), "rb") as f:
                z.writestr(_entrada(rel), f.read())
        z.writestr(_entrada("deploy-info.txt"), info)
    return buf.getvalue(), arquivos + ["deploy-info.txt"]


def _entrada(rel):
    """Todo arquivo sobe 0644. O unzip do cPanel aplica a permissão do zip, e um
    writestr sem permissão vira 0600, que o Apache não lê (403)."""
    zi = zipfile.ZipInfo(rel, date_time=(2020, 1, 1, 0, 0, 0))
    zi.compress_type = zipfile.ZIP_DEFLATED
    zi.external_attr = (0o100644 & 0xFFFF) << 16
    return zi


def texto_info(repo, sha, execucao, quando):
    return ("publicado em %s\nrepo %s\ncommit %s\nexecucao %s\n"
            % (quando.strftime("%Y-%m-%dT%H:%M:%SZ"), repo or "-", sha or "-", execucao or "-"))


# ----------------------------------------------------------------- smoke ----

def url_publica(dominio, subpasta, caminho):
    base = "https://%s/%s" % (dominio, subpasta.strip("/") + "/" if subpasta.strip("/") else "")
    return base + caminho.lstrip("/")


def smoke(dominio, subpasta, caminhos, sha, abrir=None, tentativas=6, espera=5.0, dormir=time.sleep):
    """Lista de falhas (vazia = ok). Confere 200 em cada caminho e o commit no deploy-info.txt."""
    abrir = abrir or urllib.request.urlopen
    marca = "deploy=%s" % (sha or str(int(time.time())))[:12]
    alvos = [(c, None) for c in caminhos] + [("deploy-info.txt", sha)]
    falhas = []
    for caminho, esperado in alvos:
        url = url_publica(dominio, subpasta, caminho)
        url += ("&" if "?" in url else "?") + marca
        ultimo = ""
        for i in range(tentativas):
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "deploy-sites-cpanel/1", "Cache-Control": "no-cache"})
                with abrir(req, timeout=30) as r:
                    corpo = r.read(200000).decode("utf-8", "replace")
                    if r.status == 200 and (not esperado or esperado in corpo):
                        ultimo = ""
                        break
                    ultimo = "HTTP %s%s" % (r.status, "" if r.status != 200 else ", sem o commit %s" % esperado[:7])
            except urllib.error.HTTPError as e:
                ultimo = "HTTP %d" % e.code
            except (urllib.error.URLError, OSError) as e:
                ultimo = str(getattr(e, "reason", e))
            if i < tentativas - 1:
                dormir(espera)
        if ultimo:
            falhas.append("%s -> %s" % (url, ultimo))
    return falhas


# ---------------------------------------------------------------- fluxos ----

def slug(texto):
    return re.sub(r"[^a-z0-9._-]+", "-", texto.lower()).strip("-") or "raiz"


def _alvo(cp, a):
    home, raiz, compartilhada = pasta_do_dominio(cp, a.dominio)
    sub = a.subpasta.strip("/")
    if ".." in sub.split("/"):
        raise Erro("subpasta não pode subir de nível")
    if compartilhada and not sub and not a.permitir_raiz_compartilhada:
        raise Erro("A pasta %s serve mais de um domínio. Publique numa subpasta ou passe "
                   "--permitir-raiz-compartilhada." % raiz)
    pasta = raiz + ("/" + sub if sub else "")
    guarda = "%s/.deploys/%s" % (home, slug(a.dominio + ("_" + sub if sub else "")))
    return home, pasta, guarda


def _estado(cp, guarda):
    bruto = cp.ler(guarda, "estado.json")
    try:
        return json.loads(bruto) if bruto else {"deploys": []}
    except ValueError:
        return {"deploys": []}


def _gravar_estado(cp, guarda, estado):
    cp.enviar(guarda, "estado.json", json.dumps(estado, indent=1, ensure_ascii=False).encode("utf-8"))


def _podar(cp, guarda, estado, reter):
    """Mantém os `reter` deploys mais novos e sempre o primeiro (o site de antes da automação).
    Só apaga zips que o próprio deploy criou em .deploys."""
    velhos = [d for d in (estado["deploys"][:-reter] if reter > 0 else []) if not d.get("primeiro")]
    for d in velhos:
        for chave in ("release", "antes"):
            if d.get(chave):
                try:
                    cp.apagar("%s/%s" % (guarda, d[chave]))
                except Erro as e:
                    log("aviso: não apaguei %s: %s" % (d[chave], e))
    estado["deploys"] = [d for d in estado["deploys"] if d not in velhos]


def log(msg):
    print(msg, flush=True)


def resumo(linhas):
    caminho = os.environ.get("GITHUB_STEP_SUMMARY")
    if caminho:
        with open(caminho, "a", encoding="utf-8") as f:
            f.write("\n".join(linhas) + "\n")


def publicar(cp, a, abrir_http=None, agora=None, dormir=time.sleep):
    agora = agora or dt.datetime.now(dt.timezone.utc)
    sha = a.sha or ""
    ident = "%s-%s" % (agora.strftime("%Y%m%d%H%M%S"), (sha[:7] or "local"))
    home, pasta, guarda = _alvo(cp, a)
    log("alvo: %s  (guarda em %s)" % (pasta, guarda))

    dados, arquivos = montar_release(a.pasta, texto_info(a.repo, sha, a.execucao, agora), a.ignorar)
    log("release %s: %d arquivos, %d KB" % (ident, len(arquivos), len(dados) // 1024))
    if a.simular:
        log("simulação: nada foi enviado")
        return 0

    for p in (guarda + "/releases", guarda + "/antes"):
        cp.mkdir_p(p, home)
    existe = cp.listar(pasta)
    if existe is None:
        cp.mkdir_p(pasta, home)
        existe = {}
    topo = sorted({rel.split("/")[0] for rel in arquivos})
    sobrescreve = [n for n in topo if n in existe]
    novos = [n for n in topo if n not in existe]
    antes = None
    if sobrescreve:
        antes = "antes/%s.zip" % ident
        cp.compactar(["%s/%s" % (pasta, n) for n in sobrescreve], "%s/%s" % (guarda, antes))
        log("backup do que vai ser sobrescrito: %s (%s)" % (antes, ", ".join(sobrescreve)))
    release = "releases/%s.zip" % ident
    cp.enviar(guarda + "/releases", ident + ".zip", dados)
    estado = _estado(cp, guarda)
    registro = {"id": ident, "commit": sha, "repo": a.repo, "execucao": a.execucao,
                "quando": agora.strftime("%Y-%m-%dT%H:%M:%SZ"), "release": release, "antes": antes,
                "novos_no_topo": novos, "resultado": "publicando",
                "primeiro": not any(d.get("resultado") == "no_ar" for d in estado["deploys"])}
    cp.extrair("%s/%s" % (guarda, release), pasta)
    log("extraído em %s" % pasta)

    falhas = [] if a.sem_smoke else smoke(a.dominio, a.subpasta, a.caminhos.split(), sha,
                                          abrir=abrir_http, dormir=dormir)
    if not falhas:
        registro["resultado"] = "no_ar"
        estado["deploys"].append(registro)
        _podar(cp, guarda, estado, a.reter)
        _gravar_estado(cp, guarda, estado)
        url = url_publica(a.dominio, a.subpasta, "")
        log("OK: %s no ar com o commit %s" % (url, sha[:7] or "-"))
        resumo(["### Publicado: %s" % url, "", "- commit `%s`" % (sha[:7] or "-"),
                "- pasta `%s`" % pasta, "- backup `%s`" % (antes or "nenhum (pasta nova)"),
                "- %d arquivos" % len(arquivos)])
        return 0

    log("SMOKE FALHOU:\n  " + "\n  ".join(falhas))
    registro["resultado"] = "revertido"
    registro["falhas"] = falhas
    if antes:
        cp.extrair("%s/%s" % (guarda, antes), pasta)
        log("voltei o que estava no ar (%s)" % antes)
    if novos:
        log("ficaram na pasta, sem apagar, os itens novos desta release: %s" % ", ".join(novos))
    estado["deploys"].append(registro)
    _gravar_estado(cp, guarda, estado)
    resumo(["### Deploy revertido: %s" % a.dominio, ""] + ["- %s" % f for f in falhas])
    return 1


def voltar(cp, a, abrir_http=None, dormir=time.sleep):
    home, pasta, guarda = _alvo(cp, a)
    estado = _estado(cp, guarda)
    vivos = [d for d in estado["deploys"] if d.get("resultado") == "no_ar"]
    if not vivos:
        raise Erro("Nenhum deploy no ar registrado em %s/estado.json." % guarda)
    ultimo = vivos[-1]
    if not ultimo.get("antes"):
        raise Erro("O deploy %s criou a pasta do zero: não há versão anterior para voltar." % ultimo["id"])
    cp.extrair("%s/%s" % (guarda, ultimo["antes"]), pasta)
    ultimo["resultado"] = "voltou_atras"
    _gravar_estado(cp, guarda, estado)
    log("voltei para o que estava no ar antes de %s (commit %s)" % (ultimo["id"], (ultimo.get("commit") or "-")[:7]))
    anteriores = [d for d in estado["deploys"] if d.get("resultado") == "no_ar"]
    sha = anteriores[-1].get("commit") if anteriores else None
    falhas = smoke(a.dominio, a.subpasta, a.caminhos.split(), sha, abrir=abrir_http, dormir=dormir) \
        if not a.sem_smoke else []
    if falhas:
        log("depois de voltar, o smoke ainda falha:\n  " + "\n  ".join(falhas))
        return 1
    resumo(["### Voltou atrás: %s" % a.dominio, "", "- desfeito o deploy `%s`" % ultimo["id"]])
    return 0


def args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("acao", choices=("publicar", "voltar"))
    p.add_argument("--dominio", required=True)
    p.add_argument("--pasta", default="public", help="pasta local publicada (padrão public)")
    p.add_argument("--subpasta", default="", help="caminho abaixo da raiz do domínio")
    p.add_argument("--caminhos", default="/", help="caminhos do smoke, separados por espaço")
    p.add_argument("--ignorar", default=IGNORAR_PADRAO)
    p.add_argument("--reter", type=int, default=10, help="deploys guardados em .deploys")
    p.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""))
    p.add_argument("--sha", default=os.environ.get("GITHUB_SHA", ""))
    p.add_argument("--execucao", default="")
    p.add_argument("--permitir-raiz-compartilhada", action="store_true")
    p.add_argument("--sem-smoke", action="store_true")
    p.add_argument("--simular", action="store_true", help="só monta o zip")
    a = p.parse_args(argv)
    if not a.execucao and os.environ.get("GITHUB_RUN_ID"):
        a.execucao = "%s/%s/actions/runs/%s" % (os.environ.get("GITHUB_SERVER_URL", "https://github.com"),
                                                a.repo, os.environ["GITHUB_RUN_ID"])
    return a


def main(argv=None):
    a = args(argv)
    try:
        if a.simular:
            dados, arquivos = montar_release(a.pasta, texto_info(a.repo, a.sha, a.execucao,
                                                                 dt.datetime.now(dt.timezone.utc)), a.ignorar)
            log("simulação: %d arquivos, %d KB\n  %s" % (len(arquivos), len(dados) // 1024,
                                                        "\n  ".join(arquivos[:50])))
            return 0
        cp = CPanel(os.environ.get("CPANEL_HOST"), os.environ.get("CPANEL_USER"),
                    os.environ.get("CPANEL_TOKEN"), os.environ.get("CPANEL_PORT") or 2083)
        return publicar(cp, a) if a.acao == "publicar" else voltar(cp, a)
    except Erro as e:
        log("ERRO: %s" % e)
        resumo(["### Deploy falhou: %s" % a.dominio, "", str(e)])
        return 2


if __name__ == "__main__":
    sys.exit(main())
