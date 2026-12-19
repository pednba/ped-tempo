import json
import shutil
import tempfile
import unittest
from datetime import datetime
from pathlib import Path

import tempo

SP = tempo.SP


def minuto(iso: str) -> int:
    """'2026-11-23 10:00' em São Paulo → minuto epoch."""
    return int(datetime.fromisoformat(iso).replace(tzinfo=SP).timestamp()) // 60


CFG = {
    "projetos": [
        {"id": "a", "nome": "Projeto A", "teto_h_semana": 20, "repos": ["dono/a"],
         "regras": [{"perfil": "trabalho-a"}, {"titulo": "*@a.example*"}, {"pasta": "/home/x/a*"},
                    {"repo": "dono/a"}, {"agenda": "agenda-a"}]},
        {"id": "b", "nome": "Projeto B", "regras": [{"pasta": "/home/x/b*"}, {"dominio": "b.example"}]},
    ],
    "tipos": [{"tipo": "Reuniões", "regras": [{"dominio": "meet.example"}]},
              {"tipo": "Investigação", "regras": [{"app": "chrome.exe"}]}],
    "tipo_padrao": "Desenvolvimento",
    "reuniao": [{"dominio": "meet.example"}],
    "estimativa": {"intervalo_min": 15, "folga_min": 5},
}


def janela(iso, **campos):
    return {"minuto": minuto(iso), "app": None, "perfil": None, "dominio": None, "caminho": None, "titulo": None,
            "ativo_s": 60, "bandeja": None, **campos}


def rastro(fonte, iso, fim=None, **campos):
    ts = minuto(iso) * 60
    return {"fonte": fonte, "ts": ts, "fim": (minuto(fim) * 60) if fim else None, "campos": campos}


class Regras(unittest.TestCase):
    def test_glob_sem_diferenciar_maiusculas(self):
        self.assertTrue(tempo.casa({"titulo": "*@a.example*"}, {"titulo": "Entrada - Eu@A.Example - Gmail"}))
        self.assertFalse(tempo.casa({"titulo": "*@a.example*"}, {"titulo": None}))

    def test_todas_as_chaves_precisam_casar(self):
        self.assertFalse(tempo.casa({"app": "slack.exe", "titulo": "*X*"}, {"app": "slack.exe", "titulo": "Y"}))

    def test_lista_casa_por_qualquer_item(self):
        self.assertTrue(tempo.casa({"etiquetas": "bug"}, {"etiquetas": ["melhoria", "Bug"]}))

    def test_regra_extra_vem_antes_da_config(self):
        reg = {"perfil": "trabalho-a"}
        self.assertEqual(tempo.projeto_de(reg, CFG["projetos"], [("b", {"perfil": "trabalho-*"})]), "b")


class Periodo(unittest.TestCase):
    def test_semana_comeca_na_segunda(self):
        self.assertTrue(tempo.no_periodo("2026-11-23", "semana", "2026-11-29"))   # seg, dom
        self.assertFalse(tempo.no_periodo("2026-11-22", "semana", "2026-11-23"))  # dom anterior

    def test_dia_no_fuso_de_sao_paulo(self):
        # 23h50 de domingo em SP já é segunda em UTC: tem de contar no domingo
        self.assertEqual(tempo.dia_de(minuto("2026-11-22 23:50")), "2026-11-22")


class Blocos(unittest.TestCase):
    def test_rastros_proximos_viram_um_bloco_com_folga(self):
        self.assertEqual(tempo.blocos([100, 110, 124], 15, 5), [(95, 129)])

    def test_intervalo_grande_separa(self):
        self.assertEqual(tempo.blocos([100, 116], 15, 5), [(95, 105), (111, 121)])

    def test_sobreposicao_fica_com_o_rastro_mais_proximo(self):
        r = tempo.minutos_estimados([(100, "a", "Dev"), (110, "b", "Dev")], 5, 5)
        self.assertEqual(r[104][0], "a")
        self.assertEqual(r[106][0], "b")


class Juncao(unittest.TestCase):
    def juntar(self, minutos=(), rastros=(), extras=()):
        return tempo.juntar(CFG, list(minutos), list(rastros), list(extras))["min"]

    def test_ocioso_nao_conta(self):
        r = self.juntar([janela("2026-11-23 10:00", perfil="trabalho-a", ativo_s=0)])
        self.assertEqual(r, {})

    def test_fracao_do_minuto(self):
        r = self.juntar([janela("2026-11-23 10:00", perfil="trabalho-a", ativo_s=30)])
        self.assertEqual(r[minuto("2026-11-23 10:00")], ("a", "Desenvolvimento", "medido", 0.5))

    def test_reuniao_conta_mesmo_parado(self):
        r = self.juntar([janela("2026-11-23 10:00", app="chrome.exe", perfil="trabalho-a", dominio="meet.example", ativo_s=0)])
        self.assertEqual(r[minuto("2026-11-23 10:00")], ("a", "Reuniões", "medido", 1.0))

    def test_agenda_por_cima_do_medido(self):
        r = self.juntar([janela("2026-11-23 10:00", dominio="b.example")],
                        [rastro("agenda", "2026-11-23 10:00", "2026-11-23 10:30", agenda="agenda-a")])
        self.assertEqual(r[minuto("2026-11-23 10:00")][:3], ("a", "Reuniões", "agenda"))
        self.assertEqual(len(r), 30)  # fim exclusivo

    def test_parado_perto_de_uso_apaga_estimativa(self):
        m = minuto("2026-11-23 10:00")
        r = self.juntar([janela("2026-11-23 09:55", ativo_s=30), janela("2026-11-23 10:00", ativo_s=0)],
                        [rastro("github", "2026-11-23 10:00", repo="dono/a")])
        self.assertNotIn(m, r)
        self.assertEqual(r[m + 1][2], "estimado")

    def test_parado_longe_de_uso_nao_apaga_estimativa(self):
        # Notebook ligado e parado, trabalho numa sessão do Claude em outro aparelho.
        m = minuto("2026-11-23 10:00")
        r = self.juntar([janela("2026-11-23 09:49", ativo_s=30), janela("2026-11-23 10:00", ativo_s=0)],
                        [rastro("claude", "2026-11-23 10:00", pasta="/home/x/b/site")])
        self.assertEqual(r[m][:3], ("b", "Desenvolvimento", "estimado"))

    def test_limite_de_parado_vem_da_config(self):
        m = minuto("2026-11-23 10:00")
        cfg = {**CFG, "estimativa": {**(CFG.get("estimativa") or {}), "presente_min": 30}}
        r = tempo.juntar(cfg, [janela("2026-11-23 09:49", ativo_s=30), janela("2026-11-23 10:00", ativo_s=0)],
                         [rastro("github", "2026-11-23 10:00", repo="dono/a")], [])["min"]
        self.assertNotIn(m, r)

    def test_claude_da_projeto_ao_terminal(self):
        r = self.juntar([janela("2026-11-23 10:02", app="WindowsTerminal.exe")],
                        [rastro("claude", "2026-11-23 10:00", pasta="/home/x/b/site")])
        self.assertEqual(r[minuto("2026-11-23 10:02")][:3], ("b", "Desenvolvimento", "medido"))

    def test_bandeja_por_ultimo(self):
        r = self.juntar([janela("2026-11-23 10:00", app="x.exe", bandeja="b"),
                         janela("2026-11-23 10:01", perfil="trabalho-a", bandeja="b")])
        self.assertEqual(r[minuto("2026-11-23 10:00")][0], "b")
        self.assertEqual(r[minuto("2026-11-23 10:01")][0], "a")

    def test_sem_projeto_agrupado(self):
        j = tempo.juntar(CFG, [janela("2026-11-23 10:00", app="x.exe", titulo="Algo"),
                               janela("2026-11-23 10:01", app="x.exe", titulo="Algo")], [], [])
        self.assertEqual(j["sem_projeto"][0]["app"], "x.exe")
        self.assertEqual(j["sem_projeto"][0]["minutos"], 2.0)

    def test_robo_fica_a_parte(self):
        j = tempo.juntar(CFG, [], [rastro("claude-robo", "2026-11-23 10:00", "2026-11-23 10:09", pasta="/home/x/a/wt")], [])
        self.assertEqual(j["min"], {})
        self.assertEqual(j["robos"]["2026-11-23"]["a"], 10.0)


class Teto(unittest.TestCase):
    def dias(self, horas):
        return {"2026-11-23": {"a": {"agenda": 0.0, "medido": horas * 60, "estimado": 0.0, "tipos": {}}}}

    def test_sinal(self):
        self.assertEqual(tempo.sinal_semana(CFG, self.dias(10), "2026-11-25")[0]["cor"], "verde")
        self.assertEqual(tempo.sinal_semana(CFG, self.dias(17), "2026-11-25")[0]["cor"], "amarelo")
        self.assertEqual(tempo.sinal_semana(CFG, self.dias(21), "2026-11-25")[0]["cor"], "vermelho")

    def test_aviso_uma_vez_e_so_na_semana_corrente(self):
        a = tempo.avisos_devidos(CFG, self.dias(21), "2026-11-25", set())
        self.assertEqual([x["limite"] for x in a], [80, 100])
        self.assertEqual(tempo.avisos_devidos(CFG, self.dias(21), "2026-11-25", {("2026-11-23", "a", 80), ("2026-11-23", "a", 100)}), [])
        self.assertEqual(tempo.avisos_devidos(CFG, self.dias(21), "2026-12-02", set()), [])


class ValorDaHora(unittest.TestCase):
    CFG = {"cambio": {"EUR": 6.0}, "piso_hora": 80, "projetos": [
        {"id": "a", "nome": "A", "faturamento": [
            {"de": "2026-10-01", "ate": "2026-10-31", "valor": 4000},
            {"de": "2026-11-01", "ate": "2026-11-30", "valor": 3000, "nota": "com permuta"}]},
        {"id": "b", "nome": "B", "faturamento": [{"de": "2026-11-01", "ate": "2026-12-31", "valor": 1000, "moeda": "EUR"}]},
        {"id": "c", "nome": "C", "faturamento": [{"de": "2026-11-01", "ate": "2026-11-30", "valor": 10, "moeda": "XYZ"}]}]}

    def cel(self, h, est=0.0):
        return {"agenda": 0.0, "medido": h * 60, "estimado": est * 60, "tipos": {}}

    def test_periodo_fechado_e_pre_contrato_de_fora(self):
        dias = {"2026-10-05": {"a": self.cel(20), "a:pre": self.cel(30)}, "2026-10-20": {"a": self.cel(10, 10)}}
        e = tempo.valor_hora(self.CFG, dias, "2026-11-10")[0]
        self.assertEqual((e["total_h"], e["hora"], e["em_curso"], e["abaixo_piso"]), (40, 100, False, False))

    def test_horas_por_tipo_somam_o_total(self):
        c1, c2 = self.cel(3), self.cel(1)
        c1["tipos"], c2["tipos"] = {"Reuniões": 60.0, "Desenvolvimento": 120.0}, {"Reuniões": 60.0}
        e = tempo.valor_hora(self.CFG, {"2026-10-05": {"a": c1}, "2026-10-06": {"a": c2}}, "2026-11-10")[0]
        self.assertEqual(e["tipos_h"], {"Reuniões": 2.0, "Desenvolvimento": 2.0})
        self.assertEqual(e["dias_periodo"], 31)

    def test_em_curso_projeta_no_ritmo_e_compara_com_o_piso(self):
        dias = {"2026-11-05": {"a": self.cel(20)}, "2026-11-20": {"a": self.cel(5)}, "2026-12-01": {"a": self.cel(99)}}
        e = tempo.valor_hora(self.CFG, dias, "2026-11-15")[1]
        self.assertEqual(e["total_h"], 20)  # o que vem depois de hoje não conta
        self.assertEqual((e["hora"], e["horas_proj"], e["hora_proj"]), (150, 40, 75))
        self.assertTrue(e["abaixo_piso"])
        self.assertEqual(e["folga_piso_h"], 17.5)  # 3000/80 = 37,5 h cabem; usou 20
        self.assertEqual(len(tempo.piso_motivos([e])), 1)
        self.assertEqual(len(tempo.avisos_piso([e], set())), 1)
        self.assertEqual(tempo.avisos_piso([e], {("piso:2026-11-01", "a", 80)}), [])
        self.assertIn("abaixo do piso", tempo.texto_aviso(tempo.avisos_piso([e], set())[0]))

    def test_corpo_do_aviso_leva_a_chave_do_projeto(self):
        cfg = {"projetos": [{"id": "a", "nome": "A", "aviso": "x"}, {"id": "b", "nome": "B"}]}
        aviso = {"projeto": "a", "nome": "A", "limite": 100, "horas": 21.0, "teto": 20}
        self.assertEqual(tempo.corpo_aviso(cfg, aviso)["projeto"], "x")
        self.assertEqual(tempo.corpo_aviso(cfg, {**aviso, "projeto": "a" + tempo.PRE})["projeto"], "x")
        self.assertNotIn("projeto", tempo.corpo_aviso(cfg, {**aviso, "projeto": "b"}))
        self.assertIn("Passou do teto", tempo.corpo_aviso(cfg, aviso)["texto"])

    def test_projecao_cedo_demais_nao_avisa(self):
        e = tempo.valor_hora(self.CFG, {"2026-11-02": {"a": self.cel(30)}}, "2026-11-03")[1]
        self.assertTrue(e["abaixo_piso"])
        self.assertEqual(tempo.piso_motivos([e]), [])
        self.assertEqual(tempo.avisos_piso([e], set()), [])

    def test_cambio(self):
        vh = tempo.valor_hora(self.CFG, {"2026-11-03": {"b": self.cel(30)}}, "2026-11-30")
        b = [e for e in vh if e["projeto"] == "b"][0]
        self.assertEqual((b["reais"], b["hora"]), (6000, 200))
        c = [e for e in vh if e["projeto"] == "c"][0]
        self.assertIsNone(c["reais"])
        self.assertIsNone(c["hora"])


class Contrato(unittest.TestCase):
    def test_antes_do_contrato_fica_a_parte_e_fora_do_teto(self):
        rs = [rastro("agenda", "2026-11-14 10:00", fim="2026-11-14 11:00", agenda="agenda-a"),
              rastro("agenda", "2026-11-17 10:00", fim="2026-11-17 11:00", agenda="agenda-a")]
        junto = tempo.juntar(CFG, [], rs, [])
        ag = tempo.agregar(junto, "2026-11-17", {"a": "2026-11-17"})
        self.assertIn("a:pre", ag["dias"]["2026-11-14"])
        self.assertNotIn("a", ag["dias"]["2026-11-14"])
        self.assertIn("a", ag["dias"]["2026-11-17"])
        # semana de 10 a 16/11: só pré-contrato, então nada conta no teto
        self.assertEqual(tempo.total_semana(ag["dias"], "a", "2026-11-14"), 0)
        self.assertGreater(tempo.total_semana(ag["dias"], "a", "2026-11-17"), 0)


class GrupoDeAbas(unittest.TestCase):
    def test_grupo_vale_mais_que_o_perfil(self):
        projs = [{"id": "a", "regras": [{"perfil": "trabalho-a"}]}, {"id": "b", "regras": [{"grupo": "*b*"}]}]
        self.assertEqual(tempo.projeto_de({"perfil": "trabalho-a", "grupo": "Projeto B"}, projs, []), "b")
        self.assertEqual(tempo.projeto_de({"perfil": "trabalho-a"}, projs, []), "a")
        self.assertIsNone(tempo.projeto_de({"perfil": "pessoal", "grupo": "férias"}, projs, []))

    def test_palavra_no_nome_sem_acento_nem_maiuscula(self):
        projs = [{"id": "m", "regras": [{"grupo": "*cafe*"}]}]
        for nome in ("Café", "CAFE – sprint", "revisão café"):
            self.assertEqual(tempo.projeto_de({"grupo": nome}, projs, []), "m")

    def test_banco_antigo_ganha_a_coluna(self):
        import sqlite3
        d = Path(tempfile.mkdtemp())
        try:
            c = sqlite3.connect(d / "t.db")
            c.execute("CREATE TABLE minutos (dispositivo TEXT NOT NULL, minuto INTEGER NOT NULL, app TEXT, perfil TEXT, "
                      "dominio TEXT, caminho TEXT, titulo TEXT, ativo_s INTEGER NOT NULL DEFAULT 0, bandeja TEXT, "
                      "PRIMARY KEY (dispositivo, minuto))")
            c.commit(); c.close()
            b = tempo.Banco(d / "t.db")
            b.gravar_minutos("nb", [{"minuto": 5, "app": "chrome.exe", "perfil": "pessoal", "grupo": "B", "ativo_s": 60}])
            self.assertEqual(b.ler()[0][0]["grupo"], "B")
        finally:
            shutil.rmtree(d)


class AgendaRepetida(unittest.TestCase):
    def test_mesmo_evento_em_duas_agendas_conta_uma_vez(self):
        rs = [rastro("agenda", "2026-11-26 11:00", fim="2026-11-26 12:00", agenda="agenda-a"),
              rastro("agenda", "2026-11-26 11:00", fim="2026-11-26 12:00", agenda="agenda-a", titulo="outra cópia")]
        ag = tempo.agregar(tempo.juntar(CFG, [], rs, []), "2026-11-26")
        self.assertEqual(ag["dias"]["2026-11-26"]["a"]["agenda"], 60)


class Claude(unittest.TestCase):
    def linha(self, **d):
        base = {"type": "user", "timestamp": "2026-11-23T13:00:00Z", "uuid": "u1", "sessionId": "s1",
                "cwd": "/home/x/a", "entrypoint": "cli", "message": {"content": "oi"}}
        return json.dumps({**base, **d})

    def test_mensagem_humana_vira_rastro(self):
        h, r = tempo.ler_sessao([self.linha()], "-home-x-a", False)
        self.assertEqual(len(h), 1)
        self.assertIsNone(r)

    def test_resultado_de_ferramenta_nao_conta(self):
        h, _ = tempo.ler_sessao([self.linha(message={"content": [{"type": "tool_result", "content": "x"}]})], "p", False)
        self.assertEqual(h, [])

    def test_sdk_cli_e_robo(self):
        h, r = tempo.ler_sessao([self.linha(entrypoint="sdk-cli")], "p", False)
        self.assertEqual(h, [])
        self.assertEqual(r["fonte"], "claude-robo")

    def test_pasta_de_robo(self):
        h, r = tempo.ler_sessao([self.linha()], "-home-x-wt-1", True)
        self.assertEqual(h, [])
        self.assertIsNotNone(r)


class GitHub(unittest.TestCase):
    def test_so_conta_humana(self):
        commits = [{"sha": "1", "author": {"login": "Eu"}, "commit": {"author": {"date": "2026-11-23T13:00:00Z"}}},
                   {"sha": "2", "author": {"login": "robo"}, "commit": {"author": {"date": "2026-11-23T13:00:00Z"}}}]
        issues = [{"number": 5, "user": {"login": "eu"}, "created_at": "2026-11-23T13:00:00Z", "labels": [{"name": "bug"}]}]
        r = tempo.rastros_github("dono/a", {"eu"}, commits, issues, [])
        self.assertEqual([x["chave"] for x in r], ["dono/a@1", "dono/a#5"])
        self.assertEqual(r[1]["campos"]["etiquetas"], ["bug"])


class Banco(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.t = tempo.Tempo(CFG, Path(self.dir.name), log=lambda *_: None)

    def tearDown(self):
        self.dir.cleanup()

    def test_lote_repetido_nao_duplica(self):
        lote = {"dispositivo": "nb", "minutos": [{**janela("2026-11-23 10:00", perfil="trabalho-a")}]}
        self.t.receber_lote(lote)
        self.t.receber_lote(lote)
        d = json.loads(self.t.json)
        self.assertEqual(d["dias"]["2026-11-23"]["a"]["medido"], 1.0)

    def test_classificar_vale_para_o_passado(self):
        self.t.receber_lote({"minutos": [janela("2026-11-23 10:00", app="x.exe")]})
        self.assertIn("_sem", json.loads(self.t.json)["dias"]["2026-11-23"])
        self.t.classificar({"projeto": "b", "regra": {"app": "x.exe"}})
        self.assertIn("b", json.loads(self.t.json)["dias"]["2026-11-23"])

    def test_classificar_recusa_projeto_desconhecido(self):
        with self.assertRaises(ValueError):
            self.t.classificar({"projeto": "zzz", "regra": {"app": "x.exe"}})


if __name__ == "__main__":
    unittest.main()


def _doc(texto: str) -> dict:
    return {"body": {"content": [{"paragraph": {"elements": [{"textRun": {"content": texto}}]}}]}}


class Atas(unittest.TestCase):
    COM_EVENTO = ("# ata\nID Granola: 1234abcd-0000-0000-0000-000000000000\n"
                  'Data/hora: 26/11/2026 16:00 (GMT-3); evento de calendário "Conversa", 16:00–17:00\n')
    SEM_EVENTO = "ID Granola: 9999ffff-1111\nData/hora: 04/11/2026 19:09 (GMT-3)\n"

    def test_evento_da_agenda_da_inicio_e_fim(self):
        r = tempo.rastro_de_ata(self.COM_EVENTO, "doc1", "Pasta A")
        self.assertEqual(r["chave"], "g-1234abcd")
        self.assertEqual(r["ts"] // 60, minuto("2026-11-26 16:00"))
        self.assertEqual(r["fim"] // 60, minuto("2026-11-26 17:00"))
        self.assertEqual(r["campos"], {"agenda": "ata", "pasta_ata": "Pasta A", "fim_por": "agenda"})

    def test_sem_evento_o_fim_e_suposto(self):
        r = tempo.rastro_de_ata(self.SEM_EVENTO, "doc2", "Pasta A", duracao_min=45)
        self.assertEqual(r["fim"] // 60, minuto("2026-11-04 19:54"))
        self.assertEqual(r["campos"]["fim_por"], "suposto")

    def test_sem_data_nao_vira_rastro(self):
        self.assertIsNone(tempo.rastro_de_ata("ata sem cabeçalho", "doc3", "Pasta A"))

    def test_importa_pela_pasta_e_nao_rele_o_que_nao_mudou(self):
        with tempfile.TemporaryDirectory() as d:
            banco = tempo.Banco(Path(d) / "t.db")
            # rastro já importado à mão, com o horário da gravação: mantém início e fim
            banco.gravar_rastros([{"fonte": "agenda", "chave": "g-1234abcd", "ts": 100, "fim": 200,
                                   "campos": {"agenda": "manual"}}])
            chamadas = []

            def ponte(base, gancho, corpo):
                chamadas.append(gancho)
                if gancho == "drive-list":
                    return {"files": [
                        {"id": "doc1", "mimeType": "application/vnd.google-apps.document", "modifiedTime": "t1"},
                        {"id": "doc2", "mimeType": "application/vnd.google-apps.document", "modifiedTime": "t1"},
                        {"id": "sub", "mimeType": "application/vnd.google-apps.folder"}]}
                return _doc(self.COM_EVENTO if corpo["docId"] == "doc1" else self.SEM_EVENTO)

            cfg = {"atas": {"ponte": "http://x", "pastas": [{"id": "P", "rotulo": "Pasta A"}]}}
            self.assertEqual(tempo.importar_atas(banco, cfg, chamar=ponte, log=lambda *_: None), 2)
            velho = banco.rastro("agenda", "g-1234abcd")
            self.assertEqual((velho["ts"], velho["fim"]), (100, 200))
            self.assertEqual(velho["campos"], {"agenda": "manual", "pasta_ata": "Pasta A"})
            self.assertEqual(banco.rastro("agenda", "g-9999ffff")["campos"]["pasta_ata"], "Pasta A")
            chamadas.clear()
            tempo.importar_atas(banco, cfg, chamar=ponte, log=lambda *_: None)
            self.assertEqual(chamadas, ["drive-list"])

    def test_regra_do_projeto_casa_pela_pasta(self):
        projs = [{"id": "a", "regras": [{"fonte": "agenda", "pasta_ata": "*pasta a*"}]}]
        reg = {"fonte": "agenda", "agenda": "ata", "pasta_ata": "Pasta A"}
        self.assertEqual(tempo.projeto_de(reg, projs, []), "a")
