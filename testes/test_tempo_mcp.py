import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import tempo_mcp
from testes.test_tempo import CFG, janela

PRIV = {**CFG, "privado": [{"perfil": "pessoal"}, {"titulo": "*segredo*"}]}


class Ferramentas(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.s = tempo_mcp.Servidor(PRIV, Path(self.dir.name))
        self.s._hoje = lambda: "2026-11-24"  # terça: 2 dias úteis na semana
        mins = [janela(f"2026-11-23 10:{m:02d}", perfil="trabalho-a") for m in range(30)]
        mins += [janela(f"2026-11-24 09:{m:02d}", perfil="trabalho-a") for m in range(30)]
        mins += [janela(f"2026-11-24 11:{m:02d}", app="x.exe", titulo="planilha") for m in range(10)]
        mins += [janela(f"2026-11-24 12:{m:02d}", app="chrome.exe", perfil="pessoal", titulo="banco") for m in range(5)]
        mins += [janela(f"2026-11-24 13:{m:02d}", app="y.exe", titulo="meu segredo") for m in range(4)]
        self.s.banco.gravar_minutos("nb", mins)

    def tearDown(self):
        self.dir.cleanup()

    def test_horas_da_semana_por_projeto(self):
        r = self.s.horas({"periodo": "semana", "ref": "2026-11-23"})
        a = next(p for p in r["projetos"] if p["id"] == "a")
        self.assertEqual((a["projeto"], a["total_h"], a["medido_h"]), ("Projeto A", 1.0, 1.0))
        self.assertIn("sem projeto", [p["projeto"] for p in r["projetos"]])

    def test_horas_do_dia_e_projeto_por_nome(self):
        r = self.s.horas({"periodo": "dia", "ref": "2026-11-23", "projeto": "projeto a"})
        self.assertEqual([p["total_h"] for p in r["projetos"]], [0.5])

    def test_projeto_desconhecido_lista_os_projetos(self):
        with self.assertRaisesRegex(tempo_mcp.Erro, "Projeto B"):
            self.s.horas({"projeto": "zzz"})

    def test_teto_projeta_pelos_dias_uteis(self):
        r = self.s.teto({})
        a = next(p for p in r["projetos"] if p["projeto"] == "Projeto A")
        self.assertEqual(r["dias_uteis_passados"], 2)
        self.assertEqual((a["horas"], a["falta_h"], a["projecao_h"]), (1.0, 19.0, 2.5))

    def test_sem_projeto_esconde_o_privado(self):
        r = self.s.sem_projeto({})
        self.assertEqual([g.get("app") for g in r["grupos"]], ["x.exe"])
        self.assertEqual(r["privado_min"], 9.0)
        self.assertNotIn("banco", json.dumps(r))
        self.assertNotIn("titulos", self.s.sem_projeto({"titulos": False})["grupos"][0])

    def test_classificar_e_apagar(self):
        r = self.s.classificar({"projeto": "b", "app": "x.exe"})
        self.assertEqual([g.get("app") for g in self.s.sem_projeto({})["grupos"]], [])
        self.assertEqual(self.s.horas({"periodo": "dia", "ref": "2026-11-24", "projeto": "b"})["projetos"][0]["total_h"], 0.2)
        self.s.classificar({"apagar": r["id"]})
        self.assertEqual(self.s.banco.regras_extra(), [])

    def test_classificar_recusa_regra_vazia(self):
        with self.assertRaises(tempo_mcp.Erro):
            self.s.classificar({"projeto": "b"})


class Protocolo(unittest.TestCase):
    def test_conversa_pela_entrada_padrao(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = Path(d) / "c.json"
            cfg.write_text(json.dumps({"tempo": CFG}))
            msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "horas", "arguments": {"projeto": "zzz"}}},
                    {"jsonrpc": "2.0", "id": 4, "method": "nada"}]
            p = subprocess.run([sys.executable, str(Path(tempo_mcp.__file__))], input="\n".join(map(json.dumps, msgs)) + "\n",
                               capture_output=True, text=True, timeout=60,
                               env={"PAINEL_CONFIG": str(cfg), "PAINEL_ESTADO": d, "PATH": "/usr/bin:/bin"})
            r = [json.loads(x) for x in p.stdout.splitlines()]
        self.assertEqual([x["id"] for x in r], [1, 2, 3, 4])  # a notificação não tem resposta
        self.assertEqual(r[0]["result"]["serverInfo"]["name"], "ped-tempo")
        self.assertEqual(len(r[1]["result"]["tools"]), 4)
        self.assertTrue(r[2]["result"]["isError"])
        self.assertEqual(r[3]["error"]["code"], -32601)


if __name__ == "__main__":
    unittest.main()
