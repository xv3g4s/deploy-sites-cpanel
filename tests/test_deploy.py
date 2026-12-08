"""Testes do deploy.py contra um cPanel falso em memória (sem rede)."""
import email.parser
import email.policy
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
import zipfile
import datetime as dt

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import deploy  # noqa: E402

HOME = "/home2/fulano"


class Resp(io.BytesIO):
    def __init__(self, dados, status=200):
        super().__init__(dados)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class CPanelFalso:
    """Sistema de arquivos em dicionário: caminho -> bytes (arquivo) ou None (pasta)."""

    def __init__(self):
        self.fs = {HOME: None, HOME + "/site.com": None, HOME + "/public_html": None}
        self.chamadas = []
        self.token_ok = True

    def _pai(self, p):
        return p.rsplit("/", 1)[0]

    def _filhos(self, pasta):
        return {p[len(pasta) + 1:]: v for p, v in self.fs.items()
                if p.startswith(pasta + "/") and "/" not in p[len(pasta) + 1:]}

    def _gravar(self, caminho, dados):
        partes = caminho.split("/")
        for i in range(2, len(partes)):
            self.fs.setdefault("/".join(partes[:i]), None)
        self.fs[caminho] = dados

    def __call__(self, req, timeout=None):
        if not self.token_ok:
            raise urllib.error.HTTPError(req.full_url, 403, "Access denied", {}, None)
        u = urllib.parse.urlsplit(req.full_url)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        rota = u.path
        self.chamadas.append((rota, q.get("cpanel_jsonapi_func") or q.get("op") or ""))
        if rota == "/execute/DomainInfo/domains_data":
            return self._json({"status": 1, "data": {
                "main_domain": {"domain": "principal.com", "documentroot": HOME + "/public_html", "homedir": HOME},
                "addon_domains": [{"domain": "site.com", "documentroot": HOME + "/site.com"}],
                "sub_domains": [], "parked_domains": ["link.principal.com"]}})
        if rota == "/execute/Fileman/list_files":
            if q["dir"] not in self.fs or self.fs[q["dir"]] is not None:
                return self._json({"status": 0, "errors": ["não existe"]})
            return self._json({"status": 1, "data": [{"file": n, "type": "dir" if v is None else "file"}
                                                     for n, v in self._filhos(q["dir"]).items()]})
        if rota == "/execute/Fileman/get_file_content":
            v = self.fs.get(q["dir"] + "/" + q["file"])
            if v is None:
                return self._json({"status": 0, "errors": ["não existe"]})
            return self._json({"status": 1, "data": {"content": v.decode()}})
        if rota == "/execute/Fileman/upload_files":
            msg = email.parser.BytesParser(policy=email.policy.HTTP).parsebytes(
                b"Content-Type: " + req.headers["Content-type"].encode() + b"\r\n\r\n" + req.data)
            campos, arquivos = {}, []
            for parte in msg.iter_parts():
                nome = parte.get_param("name", header="content-disposition")
                if parte.get_filename():
                    arquivos.append((parte.get_filename(), parte.get_payload(decode=True)))
                else:
                    campos[nome] = parte.get_payload(decode=True).decode()
            for nome, dados in arquivos:
                self._gravar(campos["dir"] + "/" + nome, dados)
            return self._json({"status": 1, "data": {"succeeded": len(arquivos), "failed": 0}})
        if rota == "/json-api/cpanel":
            f = q["cpanel_jsonapi_func"]
            if f == "mkdir":
                p = q["path"] + "/" + q["name"]
                if p in self.fs:
                    return self._api2(erro="File exists")
                self.fs[p] = None
                return self._api2()
            if f == "fileop" and q["op"] == "compress":
                fontes = q["sourcefiles"].split(",")
                base = self._pai(fontes[0])
                buf = io.BytesIO()
                with zipfile.ZipFile(buf, "w") as z:
                    for p, v in sorted(self.fs.items()):
                        if v is not None and any(p == f or p.startswith(f + "/") for f in fontes):
                            z.writestr(p[len(base) + 1:], v)
                self._gravar(q["destfiles"], buf.getvalue())
                return self._api2(data=[{"result": 1}])
            if f == "fileop" and q["op"] == "extract":
                with zipfile.ZipFile(io.BytesIO(self.fs[q["sourcefiles"]])) as z:
                    for n in z.namelist():
                        if not n.endswith("/"):
                            self._gravar(q["destfiles"] + "/" + n, z.read(n))
                return self._api2(data=[{"result": 1}])
            if f == "fileop" and q["op"] == "unlink":
                self.fs.pop(q["sourcefiles"], None)
                return self._api2(data=[{"result": 1}])
        raise AssertionError("rota inesperada %s %s" % (rota, q))

    def _json(self, o):
        return Resp(json.dumps(o).encode())

    def _api2(self, erro=None, data=None):
        return self._json({"cpanelresult": {"event": {"result": 0 if erro else 1}, "error": erro, "data": data or []}})


class SitePublico:
    """HTTP público falso: serve a pasta do cPanel falso; `quebrado` força 500."""

    def __init__(self, cp, raiz):
        self.cp, self.raiz, self.quebrado = cp, raiz, False

    def __call__(self, req, timeout=None):
        u = urllib.parse.urlsplit(req.full_url)
        caminho = u.path.lstrip("/")
        if not caminho or caminho.endswith("/"):
            caminho += "index.html"
        if self.quebrado:
            raise urllib.error.HTTPError(req.full_url, 500, "erro", {}, None)
        v = self.cp.fs.get(self.raiz + "/" + caminho)
        if v is None:
            raise urllib.error.HTTPError(req.full_url, 404, "nao", {}, None)
        return Resp(v)


def site_local(arquivos):
    d = tempfile.mkdtemp()
    for rel, txt in arquivos.items():
        p = os.path.join(d, rel)
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(txt)
    return d


AGORA = dt.datetime(2026, 12, 8, 12, 0, tzinfo=dt.timezone.utc)


class TestDeploy(unittest.TestCase):
    def setUp(self):
        self.cp = CPanelFalso()
        self.http = SitePublico(self.cp, HOME + "/site.com")
        self.cli = deploy.CPanel("h", "fulano", "tok", abrir=self.cp)

    def pub(self, pasta, sha, quando=AGORA, extra=()):
        a = deploy.args(["publicar", "--dominio", "site.com", "--pasta", pasta, "--sha", sha,
                         "--repo", "x/site"] + list(extra))
        return deploy.publicar(self.cli, a, abrir_http=self.http, agora=quando, dormir=lambda s: None)

    def test_primeiro_deploy_guarda_o_site_antigo_e_nao_apaga_nada(self):
        self.cp.fs[HOME + "/site.com/index.php"] = b"<?php wp"
        self.cp.fs[HOME + "/site.com/index.html"] = b"velho"
        pasta = site_local({"index.html": "novo", ".htaccess": "# h", "img/a.png": "png", ".git/x": "nao"})
        self.assertEqual(self.pub(pasta, "a" * 40), 0)
        fs = self.cp.fs
        self.assertEqual(fs[HOME + "/site.com/index.html"], b"novo")
        self.assertEqual(fs[HOME + "/site.com/index.php"], b"<?php wp")  # intocado
        self.assertNotIn(HOME + "/site.com/.git/x", fs)
        self.assertIn(b"commit " + b"a" * 40, fs[HOME + "/site.com/deploy-info.txt"])
        estado = json.loads(fs[HOME + "/.deploys/site.com/estado.json"])
        d = estado["deploys"][0]
        self.assertEqual((d["resultado"], d["primeiro"]), ("no_ar", True))
        with zipfile.ZipFile(io.BytesIO(fs[HOME + "/.deploys/site.com/" + d["antes"]])) as z:
            self.assertEqual(z.read("index.html"), b"velho")
            self.assertNotIn("index.php", z.namelist())  # só o que seria sobrescrito

    def test_smoke_falho_volta_o_que_estava_no_ar(self):
        self.pub(site_local({"index.html": "v1"}), "1" * 40)
        self.http.quebrado = True
        rc = self.pub(site_local({"index.html": "v2"}), "2" * 40, AGORA + dt.timedelta(hours=1))
        self.assertEqual(rc, 1)
        self.assertEqual(self.cp.fs[HOME + "/site.com/index.html"], b"v1")
        self.assertIn(b"1" * 40, self.cp.fs[HOME + "/site.com/deploy-info.txt"])
        estado = json.loads(self.cp.fs[HOME + "/.deploys/site.com/estado.json"])
        self.assertEqual([d["resultado"] for d in estado["deploys"]], ["no_ar", "revertido"])

    def test_smoke_exige_o_commit_novo_no_deploy_info(self):
        self.pub(site_local({"index.html": "v1"}), "1" * 40)
        velho = self.cp.fs[HOME + "/site.com/deploy-info.txt"]

        class Cache(SitePublico):  # CDN servindo o deploy-info antigo
            def __call__(s, req, timeout=None):
                if "deploy-info" in req.full_url:
                    return Resp(velho)
                return SitePublico.__call__(s, req, timeout)
        self.http = Cache(self.cp, HOME + "/site.com")
        self.assertEqual(self.pub(site_local({"index.html": "v2"}), "2" * 40, AGORA + dt.timedelta(hours=1)), 1)
        self.assertEqual(self.cp.fs[HOME + "/site.com/index.html"], b"v1")

    def test_voltar_desfaz_o_ultimo_deploy(self):
        self.pub(site_local({"index.html": "v1"}), "1" * 40)
        self.pub(site_local({"index.html": "v2"}), "2" * 40, AGORA + dt.timedelta(hours=1))
        a = deploy.args(["voltar", "--dominio", "site.com"])
        self.assertEqual(deploy.voltar(self.cli, a, abrir_http=self.http, dormir=lambda s: None), 0)
        self.assertEqual(self.cp.fs[HOME + "/site.com/index.html"], b"v1")

    def test_poda_mantem_o_primeiro_backup(self):
        self.cp.fs[HOME + "/site.com/index.html"] = b"original"
        for i in range(5):
            self.pub(site_local({"index.html": "v%d" % i}), str(i) * 40, AGORA + dt.timedelta(hours=i),
                     extra=["--reter", "2"])
        estado = json.loads(self.cp.fs[HOME + "/.deploys/site.com/estado.json"])
        self.assertEqual(len(estado["deploys"]), 3)
        primeiro = estado["deploys"][0]
        self.assertTrue(primeiro["primeiro"])
        self.assertIn(HOME + "/.deploys/site.com/" + primeiro["antes"], self.cp.fs)

    def test_subpasta_e_raiz_compartilhada(self):
        a = deploy.args(["publicar", "--dominio", "link.principal.com", "--pasta", site_local({"index.html": "x"})])
        with self.assertRaises(deploy.Erro):
            deploy._alvo(self.cli, a)
        a.subpasta = "sites/_teste"
        home, pasta, guarda = deploy._alvo(self.cli, a)
        self.assertEqual(pasta, HOME + "/public_html/sites/_teste")
        self.assertEqual(guarda, HOME + "/.deploys/link.principal.com_sites-_teste")
        a.subpasta = "../fora"
        with self.assertRaises(deploy.Erro):
            deploy._alvo(self.cli, a)

    def test_dominio_fora_da_conta_e_token_recusado(self):
        a = deploy.args(["publicar", "--dominio", "outro.com"])
        with self.assertRaisesRegex(deploy.Erro, "não está nesta conta"):
            deploy._alvo(self.cli, a)
        self.cp.token_ok = False
        with self.assertRaisesRegex(deploy.Erro, "recusou o token"):
            deploy._alvo(self.cli, a)

    def test_raiz_do_repo_nao_leva_a_ferramenta_nem_o_git(self):
        pasta = site_local({"index.html": "x", ".deploy-sites-cpanel/deploy.py": "x", ".git/HEAD": "x",
                            "README.md": "x", "docs/a.html": "x"})
        _, arquivos = deploy.montar_release(pasta, "info", deploy.IGNORAR_PADRAO)
        self.assertEqual(sorted(arquivos), ["deploy-info.txt", "docs/a.html", "index.html"])
        _, arquivos = deploy.montar_release(pasta, "info", "")
        self.assertNotIn(".deploy-sites-cpanel/deploy.py", arquivos)

    def test_todo_arquivo_sobe_legivel_pelo_servidor(self):
        pasta = site_local({"index.html": "x", "a/b.css": "y"})
        os.chmod(os.path.join(pasta, "a/b.css"), 0o600)
        dados, _ = deploy.montar_release(pasta, "info", "")
        with zipfile.ZipFile(io.BytesIO(dados)) as z:
            for zi in z.infolist():
                self.assertEqual((zi.external_attr >> 16) & 0o777, 0o644, zi.filename)

    def test_pasta_sem_index_nao_publica(self):
        with self.assertRaisesRegex(deploy.Erro, "index.html"):
            deploy.montar_release(site_local({"a.css": "x"}), "info", deploy.IGNORAR_PADRAO)

    def test_token_nunca_aparece_na_saida(self):
        cli = deploy.CPanel("h", "fulano", "SEGREDO123", abrir=self.cp)
        out = io.StringIO()
        antigo, sys.stdout = sys.stdout, out
        try:
            a = deploy.args(["publicar", "--dominio", "site.com", "--pasta", site_local({"index.html": "x"}),
                             "--sha", "9" * 40])
            deploy.publicar(cli, a, abrir_http=self.http, agora=AGORA, dormir=lambda s: None)
        finally:
            sys.stdout = antigo
        self.assertNotIn("SEGREDO123", out.getvalue())


if __name__ == "__main__":
    unittest.main()
