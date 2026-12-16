import json
import tempfile
import threading
import unittest
import unittest.mock
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import servidor
import tempo
from testes.test_tempo import CFG, janela


class Rotas(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.t = tempo.Tempo({**CFG, "notebook_ips": ["127.0.0.1"]}, Path(self.dir.name), log=lambda *_: None)
        self.srv = ThreadingHTTPServer(("127.0.0.1", 0), servidor.criar(self.t))
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.dir.cleanup()

    def _post(self, rota, corpo, cab=True):
        req = urllib.request.Request(self.base + rota, data=json.dumps(corpo).encode(), method="POST",
                                     headers={"Content-Type": "application/json", **({"X-Painel": "1"} if cab else {})})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())

    def _get(self, rota):
        with urllib.request.urlopen(self.base + rota, timeout=10) as r:
            return json.loads(r.read())

    def test_lote_entra_e_aparece(self):
        r = self._post("/tempo/lote", {"dispositivo": "nb", "minutos": [janela("2026-11-23 10:00", perfil="trabalho-a")]})
        self.assertEqual(r["minutos"], 1)
        self.assertEqual(self._get("/tempo.json")["dias"]["2026-11-23"]["a"]["medido"], 1.0)
        self.assertEqual([p["id"] for p in self._get("/tempo/config")["projetos"]], ["a", "b"])

    def test_post_sem_cabecalho_e_recusado(self):
        with self.assertRaises(urllib.error.HTTPError) as e:
            self._post("/tempo/lote", {"minutos": []}, cab=False)
        self.assertEqual(e.exception.code, 404)

    def test_lote_de_ip_fora_da_lista(self):
        self.t.cfg["notebook_ips"] = ["10.0.0.9"]
        with self.assertRaises(urllib.error.HTTPError) as e:
            self._post("/tempo/lote", {"minutos": []})
        self.assertEqual(e.exception.code, 403)

    def test_classificar_projeto_desconhecido(self):
        with self.assertRaises(urllib.error.HTTPError) as e:
            self._post("/tempo/classificar", {"projeto": "zzz", "regra": {"app": "x"}})
        self.assertEqual(e.exception.code, 400)


class Config(unittest.TestCase):
    def test_aceita_secao_tempo_ou_json_inteiro(self):
        with tempfile.TemporaryDirectory() as d:
            for conteudo in ({"tempo": CFG, "outra": 1}, CFG):
                arq = Path(d) / "c.json"
                arq.write_text(json.dumps(conteudo))
                with unittest.mock.patch.dict("os.environ", {"TEMPO_CONFIG": str(arq), "TEMPO_ESTADO": d}):
                    cfg, estado = tempo.carregar()
                self.assertEqual((cfg["projetos"][0]["id"], estado), ("a", Path(d)))



if __name__ == "__main__":
    unittest.main()
