#!/usr/bin/env python3
"""PED Tempo: quanto tempo você passa em cada projeto, por dia, semana e mês.

Cada minuto vem de uma de três origens, nesta ordem de prioridade:

  agenda   — reunião aceita na agenda, casada com um projeto. Vale pela duração do evento.
  medido   — o agente do notebook viu a janela em foco e houve teclado ou mouse. Minuto parado
             no notebook apaga a estimativa só se houve uso dele a até `presente_min`; parado
             há mais tempo, você pode estar trabalhando em outro aparelho, e a estimativa fica.
  estimado — bloco reconstruído de rastros: commit, mensagem numa sessão do Claude, visita no
             Chrome. Rastros com até `intervalo_min` entre si viram um bloco contínuo.

A tela mostra as três separadas: hora estimada nunca se passa por hora medida.

Robô não conta como hora de gente. No GitHub só entram as contas de `contas_humanas`; no Claude,
só sessão interativa (`entrypoint: cli`) fora das pastas de robô. As sessões dos robôs viram um
número à parte, "horas de robô", que não soma no teto.

O código não sabe de qual projeto se trata: nomes, regras, repos e domínios vêm da seção `tempo`
da configuração, fora do repo.

Configuração: a seção `tempo` do JSON em `TEMPO_CONFIG` (ou o JSON inteiro, se não tiver essa
seção). Estado (`tempo.db`) em `TEMPO_ESTADO`. Fuso em `TEMPO_FUSO` (padrão America/Sao_Paulo).
Sem as variáveis, vale o primeiro que existir: ~/.config/ped-tempo/config.json ou
~/.config/painel/projetos.json; ~/.local/state/ped-tempo ou ~/.local/state/painel.

Uso pela linha de comando (a importação pode ser repetida: não duplica nada):
  python3 tempo.py importar [--desde AAAA-MM-DD] [--sem-github]
  python3 tempo.py importar-arquivo <fonte> <arquivo.json>
  python3 tempo.py publicar-agente <tempo-agente.exe> <versao>
  python3 tempo.py publicar-extensao <pasta-da-extensao>
  python3 tempo.py resumo
"""
from __future__ import annotations

import bisect
import fnmatch
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import unicodedata
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

SP = ZoneInfo(os.environ.get("TEMPO_FUSO", "America/Sao_Paulo"))
SESSOES = Path.home() / ".claude" / "projects"
ORIGENS = ("agenda", "medido", "estimado")
DIAS_LINHA = 14  # dias com a linha do tempo detalhada no /tempo.json
DIAS_SEM_PROJETO = 30

ESQUEMA = """
CREATE TABLE IF NOT EXISTS minutos (
  dispositivo TEXT NOT NULL, minuto INTEGER NOT NULL,
  app TEXT, perfil TEXT, dominio TEXT, caminho TEXT, titulo TEXT,
  ativo_s INTEGER NOT NULL DEFAULT 0, bandeja TEXT,
  PRIMARY KEY (dispositivo, minuto));
CREATE TABLE IF NOT EXISTS rastros (
  fonte TEXT NOT NULL, chave TEXT NOT NULL, ts INTEGER NOT NULL, fim INTEGER,
  campos TEXT NOT NULL DEFAULT '{}',
  PRIMARY KEY (fonte, chave));
CREATE INDEX IF NOT EXISTS rastros_ts ON rastros (ts);
CREATE TABLE IF NOT EXISTS regras_extra (
  id INTEGER PRIMARY KEY AUTOINCREMENT, projeto TEXT NOT NULL, regra TEXT NOT NULL, criada TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS avisos (
  semana TEXT NOT NULL, projeto TEXT NOT NULL, limite INTEGER NOT NULL, enviado TEXT NOT NULL,
  PRIMARY KEY (semana, projeto, limite));
CREATE TABLE IF NOT EXISTS lidos (
  chave TEXT PRIMARY KEY, valor TEXT NOT NULL);
"""


# ============================================================== datas (sempre no fuso de São Paulo)

def dia_de(minuto: int) -> str:
    return datetime.fromtimestamp(minuto * 60, SP).date().isoformat()


def segunda_de(d: date) -> date:
    return d - timedelta(days=d.weekday())


def semana_de(d: date) -> str:
    """A semana é identificada pela segunda-feira em que começa."""
    return segunda_de(d).isoformat()


def no_periodo(dia: str, periodo: str, ref: str) -> bool:
    """Espelho de `noPeriodo` em index.html: as duas regras têm de concordar (há teste).

    periodo: "semana" | "mes" | "tudo"; ref: um dia qualquer do período, AAAA-MM-DD."""
    if periodo == "tudo":
        return True
    if periodo == "mes":
        return dia[:7] == ref[:7]
    seg = segunda_de(date.fromisoformat(ref))
    return seg <= date.fromisoformat(dia) < seg + timedelta(days=7)


def _ts(iso: str) -> int:
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=SP)
    return int(dt.timestamp())


# ============================================================== regras

def _sem_acento(t: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", t) if not unicodedata.combining(c)).lower()


def casa(regra: dict, reg: dict) -> bool:
    """Toda chave da regra precisa casar com o campo de mesmo nome (glob, sem diferenciar
    maiúsculas nem acentos). Campo em lista (etiquetas) casa se qualquer item casar."""
    if not regra:
        return False
    for campo, padrao in regra.items():
        valor = reg.get(campo)
        if valor is None or valor == "":
            return False
        p = _sem_acento(str(padrao))
        valores = valor if isinstance(valor, list) else [valor]
        if not any(fnmatch.fnmatchcase(_sem_acento(str(v)), p) for v in valores):
            return False
    return True


def projeto_de(reg: dict, projetos: list[dict], extras: list[tuple[str, dict]]) -> str | None:
    """Correção manual (regras extras, gravadas pela aba) vem antes das regras da configuração.
    Depois, regra de grupo de abas: o grupo é escolha explícita e vale mais que o perfil."""
    for pid, regra in extras:
        if casa(regra, reg):
            return pid
    if reg.get("grupo"):
        for p in projetos:
            if any("grupo" in r and casa(r, reg) for r in p.get("regras") or []):
                return p["id"]
    for p in projetos:
        if any(casa(r, reg) for r in p.get("regras") or []):
            return p["id"]
    return None


def tipo_de(reg: dict, tipos: list[dict], padrao: str) -> str:
    for t in tipos:
        if any(casa(r, reg) for r in t.get("regras") or []):
            return t["tipo"]
    return padrao


# ============================================================== estimativa por blocos

def blocos(marcas: list[int], intervalo: int, folga: int) -> list[tuple[int, int]]:
    """Minutos de rastro → blocos [início, fim] em minutos. Rastros com até `intervalo` minutos
    entre si ficam no mesmo bloco; cada bloco ganha `folga` antes do primeiro rastro e depois do último."""
    if not marcas:
        return []
    marcas = sorted(marcas)
    saida, ini, ult = [], marcas[0], marcas[0]
    for m in marcas[1:]:
        if m - ult <= intervalo:
            ult = m
            continue
        saida.append((ini - folga, ult + folga))
        ini = ult = m
    saida.append((ini - folga, ult + folga))
    return saida


def minutos_estimados(rastros: list[tuple[int, str, str]], intervalo: int, folga: int) -> dict[int, tuple[str, str]]:
    """rastros: (minuto, projeto, tipo). Devolve minuto → (projeto, tipo).

    Blocos de projetos diferentes podem se sobrepor; o minuto fica com o projeto do rastro mais
    próximo, e o tipo é o desse rastro."""
    por_proj: dict[str, list[tuple[int, str]]] = {}
    for m, p, t in rastros:
        por_proj.setdefault(p, []).append((m, t))
    melhor: dict[int, tuple[int, str, str]] = {}
    for p, lista in por_proj.items():
        lista.sort()
        ms = [m for m, _ in lista]
        for ini, fim in blocos(ms, intervalo, folga):
            for m in range(ini, fim + 1):
                i = bisect.bisect_left(ms, m)
                cands = [j for j in (i - 1, i) if 0 <= j < len(ms)]
                j = min(cands, key=lambda k: abs(ms[k] - m))
                d = abs(ms[j] - m)
                atual = melhor.get(m)
                if atual is None or d < atual[0]:
                    melhor[m] = (d, p, lista[j][1])
    return {m: (p, t) for m, (_, p, t) in melhor.items()}


# ============================================================== junção

def juntar(cfg: dict, minutos: list[dict], rastros: list[dict], extras: list[tuple[str, dict]]) -> dict:
    """Tudo o que a aba mostra sai daqui. Função pura: recebe as linhas do banco já como dicts.

    minutos: {minuto, app, perfil, dominio, caminho, titulo, ativo_s, bandeja}
    rastros: {fonte, ts, fim, campos}
    Devolve {"min": {minuto: (projeto|None, tipo, origem, fração)}, "robos": {dia: {proj: min}}, "sem_projeto": [...]}"""
    projetos = cfg.get("projetos") or []
    ids = {p["id"] for p in projetos}
    tipos = cfg.get("tipos") or []
    padrao = cfg.get("tipo_padrao", "Desenvolvimento")
    reuniao = cfg.get("reuniao") or []
    est = cfg.get("estimativa") or {}
    intervalo, folga = int(est.get("intervalo_min", 15)), int(est.get("folga_min", 5))
    presente = int(est.get("presente_min", 10))

    saida: dict[int, tuple[str | None, str, str, float]] = {}
    robos: dict[str, dict[str, float]] = {}

    # 1) rastros: agenda vira intervalo; robô vira número à parte; o resto, ponto de estimativa
    pontos: list[tuple[int, str, str]] = []
    pontos_claude: list[tuple[int, str, str]] = []
    agenda: list[tuple[int, int, str]] = []
    for r in rastros:
        reg = {"fonte": r["fonte"], **r["campos"]}
        pid = projeto_de(reg, projetos, extras)
        if r["fonte"] == "claude-robo":
            if pid and r.get("fim"):
                ini, fim = r["ts"] // 60, r["fim"] // 60
                for m in range(ini, fim + 1):
                    robos.setdefault(dia_de(m), {}).setdefault(pid, 0.0)
                    robos[dia_de(m)][pid] += 1.0
            continue
        if pid is None:
            continue  # rastro sem projeto (agenda pessoal, repo de fora) não vira hora
        tipo = tipo_de(reg, tipos, padrao)
        if r.get("fim") and r["fim"] > r["ts"]:
            agenda.append((r["ts"] // 60, (r["fim"] - 1) // 60, pid))
            continue
        pontos.append((r["ts"] // 60, pid, tipo))
        if r["fonte"] == "claude":
            pontos_claude.append((r["ts"] // 60, pid, tipo))

    estimados = minutos_estimados(pontos, intervalo, folga)
    # Sessão do Claude no mesmo minuto dá projeto ao terminal que o notebook vê sem contexto.
    do_claude = minutos_estimados(pontos_claude, intervalo, folga)

    # 2) estimado (prioridade mais baixa)
    for m, (pid, tipo) in estimados.items():
        saida[m] = (pid, tipo, "estimado", 1.0)

    # 3) medido: minuto com uso do notebook apaga a estimativa. Minuto parado só apaga se houve uso
    #    a até `presente` minutos: parado há mais tempo, o notebook não diz se você parou, e a
    #    estimativa (de uma sessão do Claude em outro aparelho, por exemplo) fica.
    usados = sorted(x["minuto"] for x in minutos if (x.get("ativo_s") or 0) > 0)

    def perto_de_uso(m: int) -> bool:
        i = bisect.bisect_left(usados, m - presente)
        return i < len(usados) and usados[i] <= m + presente

    sem_proj: dict[tuple, dict] = {}
    corte_sem = (max((x["minuto"] for x in minutos), default=0)) - DIAS_SEM_PROJETO * 1440
    for x in minutos:
        m = x["minuto"]
        reg = {"fonte": "notebook", **{k: x.get(k) for k in ("app", "perfil", "grupo", "dominio", "caminho", "titulo")}}
        em_reuniao = any(casa(r, reg) for r in reuniao)
        fracao = 1.0 if em_reuniao else min(max(x.get("ativo_s") or 0, 0), 60) / 60
        if fracao <= 0:
            if perto_de_uso(m):
                saida.pop(m, None)
            continue
        saida.pop(m, None)
        pid = projeto_de(reg, projetos, extras)
        if pid is None and m in do_claude:
            pid = do_claude[m][0]
        if pid is None and x.get("bandeja") in ids:
            pid = x["bandeja"]
        tipo = tipo_de(reg, tipos, padrao)
        saida[m] = (pid, tipo, "medido", fracao)
        if pid is None and m >= corte_sem:
            chave = (x.get("app") or "", x.get("perfil") or "", x.get("dominio") or "")
            g = sem_proj.setdefault(chave, {"app": chave[0], "perfil": chave[1], "dominio": chave[2],
                                             "minutos": 0.0, "titulos": {}})
            g["minutos"] += fracao
            t = (x.get("titulo") or "")[:80]
            if t:
                g["titulos"][t] = g["titulos"].get(t, 0) + 1

    # 4) agenda por cima de tudo
    for ini, fim, pid in agenda:
        for m in range(ini, fim + 1):
            saida[m] = (pid, "Reuniões", "agenda", 1.0)

    lista_sem = sorted(sem_proj.values(), key=lambda g: -g["minutos"])[:40]
    for g in lista_sem:
        g["minutos"] = round(g["minutos"], 1)
        g["titulos"] = [t for t, _ in sorted(g["titulos"].items(), key=lambda kv: -kv[1])[:3]]
    return {"min": saida, "robos": robos, "sem_projeto": lista_sem}


PRE = ":pre"


def agregar(junto: dict, hoje: str, contratos: dict[str, str] | None = None) -> dict:
    """Minuto a minuto → por dia, projeto, origem e tipo; mais a linha do tempo dos últimos dias.

    `contratos` dá, por projeto, o dia em que o contrato começou. O que veio antes (negociação,
    proposta) fica na chave `<projeto>:pre`: aparece na tela, mas não conta no teto."""
    contratos = contratos or {}
    dias: dict[str, dict] = {}
    linha: dict[str, list] = {}
    limite_linha = (date.fromisoformat(hoje) - timedelta(days=DIAS_LINHA - 1)).isoformat()
    for m in sorted(junto["min"]):
        pid, tipo, origem, fr = junto["min"][m]
        d = dia_de(m)
        chave = pid or "_sem"
        if pid in contratos and d < contratos[pid]:
            chave = pid + PRE
        cel = dias.setdefault(d, {}).setdefault(chave, {"agenda": 0.0, "medido": 0.0, "estimado": 0.0, "tipos": {}})
        cel[origem] += fr
        cel["tipos"][tipo] = cel["tipos"].get(tipo, 0.0) + fr
        if d >= limite_linha:
            seg = linha.setdefault(d, [])
            hm = datetime.fromtimestamp(m * 60, SP)
            minuto_do_dia = hm.hour * 60 + hm.minute
            if seg and seg[-1][1] == minuto_do_dia and seg[-1][2] == chave and seg[-1][3] == origem:
                seg[-1][1] = minuto_do_dia + 1
            else:
                seg.append([minuto_do_dia, minuto_do_dia + 1, chave, origem])
    for d in dias.values():
        for cel in d.values():
            for o in ORIGENS:
                cel[o] = round(cel[o], 1)
            cel["tipos"] = {k: round(v, 1) for k, v in cel["tipos"].items()}
    robos = {d: {p: round(v, 1) for p, v in x.items()} for d, x in junto["robos"].items()}
    return {"dias": dias, "linha": linha, "robos": robos, "sem_projeto": junto["sem_projeto"]}


def total_semana(dias: dict, pid: str, ref: str) -> float:
    """Minutos do projeto na semana de `ref`, somando as três origens."""
    return sum(sum(cel[o] for o in ORIGENS) for d, x in dias.items() if no_periodo(d, "semana", ref)
               for p, cel in x.items() if p == pid)


def sinal_semana(cfg: dict, dias: dict, hoje: str) -> tuple[dict, list[dict]]:
    """Sinaleira do chip do menu e a lista da semana. Amarelo a partir de `alerta_pct` do teto,
    vermelho ao passar do teto."""
    alerta = float(cfg.get("alerta_pct", 80)) / 100
    semana, motivos, cor = [], [], "verde"
    for p in cfg.get("projetos") or []:
        h = total_semana(dias, p["id"], hoje) / 60
        teto = p.get("teto_h_semana")
        semana.append({"id": p["id"], "nome": p["nome"], "horas": round(h, 1), "teto": teto})
        if not teto:
            continue
        if h > teto:
            cor = "vermelho"
            motivos.append(f"{p['nome']}: {h:.1f} h de {teto} h nesta semana, acima do teto".replace(".", ","))
        elif h >= alerta * teto:
            cor = "amarelo" if cor == "verde" else cor
            motivos.append(f"{p['nome']}: {h:.1f} h de {teto} h nesta semana".replace(".", ","))
        else:
            motivos.append(f"{p['nome']}: {h:.1f} h de {teto} h, dentro do teto".replace(".", ","))
    if not any(p.get("teto_h_semana") for p in cfg.get("projetos") or []):
        cor, motivos = "cinza", ["nenhum projeto com teto"]
    return {"cor": cor, "motivos": motivos}, semana


def avisos_devidos(cfg: dict, dias: dict, hoje: str, ja: set[tuple[str, str, int]]) -> list[dict]:
    """Limites cruzados na semana corrente que ainda não foram avisados. Só a semana corrente:
    importar o histórico não pode disparar aviso de semana passada."""
    sem = semana_de(date.fromisoformat(hoje))
    saida = []
    limites = sorted({int(cfg.get("alerta_pct", 80)), 100})
    for p in cfg.get("projetos") or []:
        teto = p.get("teto_h_semana")
        if not teto:
            continue
        h = total_semana(dias, p["id"], hoje) / 60
        for lim in limites:
            if h >= teto * lim / 100 and (sem, p["id"], lim) not in ja:
                saida.append({"semana": sem, "projeto": p["id"], "nome": p["nome"], "limite": lim,
                              "horas": round(h, 1), "teto": teto})
    return saida


def valor_hora(cfg: dict, dias: dict, hoje: str) -> list[dict]:
    """Valor da hora por período faturado: o valor em reais dividido pelas horas do projeto no
    período (só depois do contrato; o pré-contrato fica de fora). Período em curso ganha a projeção
    no ritmo atual, por dia corrido. Moeda estrangeira vira real pela taxa fixa em `cambio`."""
    cambio = {"BRL": 1.0, **(cfg.get("cambio") or {})}
    piso = cfg.get("piso_hora")
    out = []
    for p in cfg.get("projetos") or []:
        for f in p.get("faturamento") or []:
            de, ate = f["de"], f["ate"]
            moeda = f.get("moeda", "BRL")
            taxa = cambio.get(moeda)
            horas = {o: 0.0 for o in ORIGENS}
            tipos: dict[str, float] = {}
            for d, x in dias.items():
                if de <= d <= ate and d <= hoje and p["id"] in x:
                    for o in ORIGENS:
                        horas[o] += x[p["id"]][o] / 60
                    for t, v in x[p["id"]]["tipos"].items():
                        tipos[t] = tipos.get(t, 0.0) + v / 60
            total = sum(horas.values())
            reais = f["valor"] * taxa if taxa else None
            e = {"projeto": p["id"], "nome": p["nome"], "de": de, "ate": ate, "rotulo": f.get("rotulo"),
                 "valor": f["valor"], "moeda": moeda, "taxa": taxa, "reais": reais,
                 "previsto": bool(f.get("previsto")), "nota": f.get("nota"),
                 "horas": {o: round(v, 1) for o, v in horas.items()}, "total_h": round(total, 1),
                 "tipos_h": {t: round(v, 2) for t, v in tipos.items()},
                 "dias_periodo": (date.fromisoformat(ate) - date.fromisoformat(de)).days + 1,
                 "hora": round(reais / total, 2) if reais and total else None,
                 "em_curso": de <= hoje < ate, "corridos": None, "horas_proj": None, "hora_proj": None,
                 "piso": piso, "abaixo_piso": False, "folga_piso_h": None}
            if e["em_curso"] and total:
                e["corridos"] = (date.fromisoformat(hoje) - date.fromisoformat(de)).days + 1
                inteiro = (date.fromisoformat(ate) - date.fromisoformat(de)).days + 1
                e["horas_proj"] = round(total * inteiro / e["corridos"], 1)
                e["hora_proj"] = round(reais / e["horas_proj"], 2) if reais else None
            if piso and reais:
                ref = e["hora_proj"] if e["em_curso"] else e["hora"]
                e["abaixo_piso"] = ref is not None and ref < piso
                if e["em_curso"]:  # horas que ainda cabem no período antes de a hora cair abaixo do piso
                    e["folga_piso_h"] = round(reais / piso - total, 1)
            out.append(e)
    return sorted(out, key=lambda e: (e["projeto"], e["de"]))


PISO_DIAS_MIN = 7  # antes disso a projeção do período oscila demais para virar aviso


def piso_motivos(vh: list[dict]) -> list[str]:
    """Motivos do chip: período em curso que, no ritmo, fecha abaixo do piso."""
    return [f"{e['nome']}: no ritmo, a hora fecha em R$ {e['hora_proj']:.0f}, abaixo do piso de R$ {e['piso']:.0f}"
            for e in vh if e["em_curso"] and e["abaixo_piso"] and (e["corridos"] or 0) >= PISO_DIAS_MIN]


def avisos_piso(vh: list[dict], ja: set[tuple[str, str, int]]) -> list[dict]:
    """Um aviso por período faturado, quando a projeção cai abaixo do piso. A chave do período é
    `piso:<início>`, guardada na mesma tabela dos avisos de teto."""
    return [{"semana": f"piso:{e['de']}", "projeto": e["projeto"], "nome": e["nome"], "limite": int(e["piso"]),
             "piso": e["piso"], "hora_proj": e["hora_proj"], "tipo": "piso"}
            for e in vh if e["em_curso"] and e["abaixo_piso"] and (e["corridos"] or 0) >= PISO_DIAS_MIN
            and (f"piso:{e['de']}", e["projeto"], int(e["piso"])) not in ja]


def corpo_aviso(cfg: dict, a: dict) -> dict:
    """Corpo do POST para o webhook de aviso (`aviso_webhook`; uma ponte para o Telegram, por exemplo). A chave `aviso` do projeto na config diz à ponte
    qual emoji pôr na 1ª linha; sem ela, vai só o texto."""
    corpo = {"texto": texto_aviso(a)}
    pid = (a.get("projeto") or "").removesuffix(PRE)
    if chave := next((p.get("aviso") for p in cfg.get("projetos") or [] if p.get("id") == pid), None):
        corpo["projeto"] = chave
    return corpo


def texto_aviso(a: dict) -> str:
    if a.get("tipo") == "piso":
        return f"⏱ {a['nome']}: no ritmo atual, a hora deste período fecha em R$ {a['hora_proj']:.0f}, abaixo do piso de R$ {a['piso']:.0f}."
    h = f"{a['horas']:.1f}".replace(".", ",")
    if a["limite"] >= 100:
        return f"⏱ {a['nome']}: {h} h nesta semana. Passou do teto de {a['teto']} h."
    return f"⏱ {a['nome']}: {h} h nesta semana, {a['limite']}% do teto de {a['teto']} h."


# ============================================================== leitura das sessões do Claude

def _texto_humano(d: dict) -> bool:
    """Mensagem escrita pela pessoa: não é resultado de ferramenta, lembrete do sistema nem saída
    de comando local."""
    if d.get("type") != "user" or d.get("isMeta") or d.get("isSidechain") or d.get("userType", "external") != "external":
        return False
    c = (d.get("message") or {}).get("content")
    if isinstance(c, str):
        s = c.lstrip()
        return bool(s) and not s.startswith(("<local-command", "<system-reminder", "<command-message", "<bash-stdout",
                                             "<bash-stderr", "Caveat:"))
    if isinstance(c, list):
        tipos = {x.get("type") for x in c if isinstance(x, dict)}
        if not tipos or "tool_result" in tipos:
            return False
        textos = [x.get("text", "") for x in c if isinstance(x, dict) and x.get("type") == "text"]
        return not textos or not all(t.lstrip().startswith("<system-reminder") for t in textos)
    return False


def ler_sessao(linhas, pasta: str, robo_pasta: bool) -> tuple[list[dict], dict | None]:
    """Uma sessão → (rastros humanos, rastro de robô). A sessão é de robô se a pasta é de robô ou
    se alguma linha veio de `claude -p` (entrypoint sdk-cli)."""
    humanos, robo, cwd, sessao = [], robo_pasta, None, None
    primeiro = ultimo = None
    for linha in linhas:
        try:
            d = json.loads(linha)
        except (json.JSONDecodeError, ValueError):
            continue
        if not isinstance(d, dict):
            continue
        if d.get("entrypoint") == "sdk-cli":
            robo = True
        ts = d.get("timestamp")
        if not ts:
            continue
        try:
            t = _ts(ts)
        except ValueError:
            continue
        cwd = d.get("cwd") or cwd
        sessao = d.get("sessionId") or sessao
        primeiro = t if primeiro is None else min(primeiro, t)
        ultimo = t if ultimo is None else max(ultimo, t)
        if _texto_humano(d) and d.get("uuid"):
            humanos.append({"fonte": "claude", "chave": d["uuid"], "ts": t, "fim": None,
                            "campos": {"pasta": cwd or "", "pasta_sessao": pasta}})
    if robo:
        if primeiro is None or not sessao:
            return [], None
        return [], {"fonte": "claude-robo", "chave": sessao, "ts": primeiro, "fim": ultimo,
                    "campos": {"pasta": cwd or "", "pasta_sessao": pasta}}
    return humanos, None


# ============================================================== banco

class Banco:
    def __init__(self, caminho: Path):
        caminho.parent.mkdir(parents=True, exist_ok=True)
        self.caminho = caminho
        self.trava = threading.Lock()
        with self._con() as c:
            c.executescript(ESQUEMA)
            # coluna que chegou depois da primeira versão
            if "grupo" not in {x[1] for x in c.execute("PRAGMA table_info(minutos)")}:
                c.execute("ALTER TABLE minutos ADD COLUMN grupo TEXT")

    def _con(self) -> sqlite3.Connection:
        c = sqlite3.connect(self.caminho, timeout=30)
        c.execute("PRAGMA journal_mode=WAL")
        return c

    def gravar_minutos(self, dispositivo: str, lista: list[dict]) -> int:
        linhas = []
        for x in lista:
            try:
                linhas.append((dispositivo, int(x["minuto"]), _corta(x.get("app"), 80), _corta(x.get("perfil"), 60),
                               _corta(x.get("dominio"), 120), _corta(x.get("caminho"), 80), _corta(x.get("titulo"), 120),
                               max(0, min(60, int(x.get("ativo_s") or 0))), _corta(x.get("bandeja"), 40),
                               _corta(x.get("grupo"), 60)))
            except (KeyError, TypeError, ValueError):
                continue
        with self.trava, self._con() as c:
            c.executemany("INSERT OR REPLACE INTO minutos (dispositivo, minuto, app, perfil, dominio, caminho, titulo, "
                          "ativo_s, bandeja, grupo) VALUES (?,?,?,?,?,?,?,?,?,?)", linhas)
        return len(linhas)

    def gravar_rastros(self, lista: list[dict]) -> int:
        linhas = []
        for r in lista:
            try:
                linhas.append((str(r["fonte"])[:30], str(r["chave"])[:200], int(r["ts"]),
                               int(r["fim"]) if r.get("fim") else None,
                               json.dumps(r.get("campos") or {}, ensure_ascii=False)[:2000]))
            except (KeyError, TypeError, ValueError):
                continue
        with self.trava, self._con() as c:
            c.executemany("INSERT OR REPLACE INTO rastros VALUES (?,?,?,?,?)", linhas)
        return len(linhas)

    def ler(self) -> tuple[list[dict], list[dict], list[tuple[str, dict]]]:
        with self._con() as c:
            mins = [dict(zip(("minuto", "app", "perfil", "dominio", "caminho", "titulo", "ativo_s", "bandeja", "grupo"), x))
                    for x in c.execute("SELECT minuto, app, perfil, dominio, caminho, titulo, MAX(ativo_s), bandeja, grupo "
                                       "FROM minutos GROUP BY minuto")]
            ras = [{"fonte": f, "ts": ts, "fim": fim, "campos": json.loads(cp)}
                   for f, ts, fim, cp in c.execute("SELECT fonte, ts, fim, campos FROM rastros")]
            ext = [(p, json.loads(r)) for p, r in c.execute("SELECT projeto, regra FROM regras_extra ORDER BY id DESC")]
        return mins, ras, ext

    def assinatura(self) -> tuple:
        """Muda sempre que algo entra no banco: evita refazer a conta sem necessidade."""
        with self._con() as c:
            return tuple(c.execute("SELECT (SELECT COUNT(*) FROM minutos), (SELECT MAX(rowid) FROM minutos), "
                                   "(SELECT COUNT(*) FROM rastros), (SELECT MAX(rowid) FROM rastros), "
                                   "(SELECT COUNT(*) FROM regras_extra)").fetchone())

    def rastro(self, fonte: str, chave: str) -> dict | None:
        with self._con() as c:
            x = c.execute("SELECT ts, fim, campos FROM rastros WHERE fonte=? AND chave=?", (fonte, chave)).fetchone()
        return {"fonte": fonte, "chave": chave, "ts": x[0], "fim": x[1], "campos": json.loads(x[2])} if x else None

    def lido(self, chave: str) -> str | None:
        with self._con() as c:
            x = c.execute("SELECT valor FROM lidos WHERE chave=?", (chave,)).fetchone()
        return x[0] if x else None

    def marcar_lido(self, chave: str, valor: str):
        with self.trava, self._con() as c:
            c.execute("INSERT OR REPLACE INTO lidos VALUES (?,?)", (chave, valor))

    def avisados(self) -> set[tuple[str, str, int]]:
        with self._con() as c:
            return {(s, p, int(l)) for s, p, l in c.execute("SELECT semana, projeto, limite FROM avisos")}

    def marcar_aviso(self, a: dict):
        with self.trava, self._con() as c:
            c.execute("INSERT OR IGNORE INTO avisos VALUES (?,?,?,?)",
                      (a["semana"], a["projeto"], a["limite"], datetime.now(timezone.utc).isoformat()))

    def nova_regra(self, projeto: str, regra: dict):
        with self.trava, self._con() as c:
            c.execute("INSERT INTO regras_extra (projeto, regra, criada) VALUES (?,?,?)",
                      (projeto, json.dumps(regra, ensure_ascii=False), datetime.now(timezone.utc).isoformat()))

    def regras_extra(self) -> list[dict]:
        with self._con() as c:
            return [{"id": i, "projeto": p, "regra": json.loads(r), "criada": cr}
                    for i, p, r, cr in c.execute("SELECT id, projeto, regra, criada FROM regras_extra ORDER BY id DESC")]

    def apagar_regra(self, rid: int):
        with self.trava, self._con() as c:
            c.execute("DELETE FROM regras_extra WHERE id=?", (rid,))


def _corta(v, n: int):
    return None if v is None else str(v)[:n]


# ============================================================== importadores

def importar_claude(banco: Banco, cfg: dict, raiz: Path = SESSOES) -> int:
    """Lê as sessões desta máquina. O Claude apaga transcrições antigas, então isto roda todo dia:
    o que entrou no banco fica, mesmo depois que o arquivo some."""
    globs = (cfg.get("claude") or {}).get("pastas_robo") or []
    n = 0
    for pasta in sorted(raiz.iterdir()) if raiz.is_dir() else ():
        if not pasta.is_dir():
            continue
        robo_pasta = any(fnmatch.fnmatchcase(pasta.name, g) for g in globs)
        for arq in pasta.glob("*.jsonl"):
            try:
                mtime = str(arq.stat().st_mtime)
            except OSError:
                continue
            chave = f"claude:{arq}"
            if banco.lido(chave) == mtime:
                continue
            try:
                with arq.open(errors="replace") as f:
                    humanos, robo = ler_sessao(f, pasta.name, robo_pasta)
            except OSError:
                continue
            n += banco.gravar_rastros(humanos + ([robo] if robo else []))
            banco.marcar_lido(chave, mtime)
    return n


def _gh(caminho: str) -> list:
    """`gh api --paginate` devolve uma lista JSON por página, coladas; junta tudo."""
    p = subprocess.run(["gh", "api", "--paginate", "-H", "Accept: application/vnd.github+json", caminho],
                       capture_output=True, text=True, timeout=1800)
    if p.returncode != 0:
        raise RuntimeError(f"gh api {caminho}: {p.stderr.strip()[:300]}")
    saida, dec, s, i = [], json.JSONDecoder(), p.stdout, 0
    while i < len(s):
        while i < len(s) and s[i].isspace():
            i += 1
        if i >= len(s):
            break
        obj, i = dec.raw_decode(s, i)
        saida.extend(obj if isinstance(obj, list) else [obj])
    return saida


def rastros_github(repo: str, humanos: set[str], commits: list, issues: list, comentarios: list) -> list[dict]:
    """Só conta o que uma conta humana escreveu. Robô tem conta própria e fica de fora."""
    saida = []
    for c in commits:
        login = ((c.get("author") or {}).get("login") or "").lower()
        if login not in humanos:
            continue
        quando = ((c.get("commit") or {}).get("author") or {}).get("date")  # autoria: o rebase não mexe
        if quando:
            saida.append({"fonte": "github", "chave": f"{repo}@{c['sha']}", "ts": _ts(quando), "fim": None,
                          "campos": {"repo": repo, "evento": "commit"}})
    for i in issues:
        if ((i.get("user") or {}).get("login") or "").lower() not in humanos:
            continue
        evento = "pr" if i.get("pull_request") else "issue"
        saida.append({"fonte": "github", "chave": f"{repo}#{i['number']}", "ts": _ts(i["created_at"]), "fim": None,
                      "campos": {"repo": repo, "evento": evento,
                                 "etiquetas": [x.get("name", "") for x in i.get("labels") or []]}})
    for c in comentarios:
        if ((c.get("user") or {}).get("login") or "").lower() not in humanos:
            continue
        saida.append({"fonte": "github", "chave": f"{repo}/c{c['id']}", "ts": _ts(c["created_at"]), "fim": None,
                      "campos": {"repo": repo, "evento": "comentario"}})
    return saida


def importar_github(banco: Banco, cfg: dict, desde: str | None, log=print) -> int:
    humanos = {x.lower() for x in cfg.get("contas_humanas") or []}
    n = 0
    for p in cfg.get("projetos") or []:
        inicio = desde or p.get("inicio") or "2020-01-01"
        for repo in p.get("repos") or []:
            chave = f"github:{repo}"
            ultimo = banco.lido(chave)
            ref = ultimo or f"{inicio}T00:00:00Z"
            agora = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            commits = []
            for h in humanos:
                commits += _gh(f"repos/{repo}/commits?author={h}&since={ref}&per_page=100")
            issues = [i for h in humanos for i in _gh(f"repos/{repo}/issues?state=all&creator={h}&since={ref}&per_page=100")]
            coment = _gh(f"repos/{repo}/issues/comments?since={ref}&per_page=100")
            coment += _gh(f"repos/{repo}/pulls/comments?since={ref}&per_page=100")
            k = banco.gravar_rastros(rastros_github(repo, humanos, commits, issues, coment))
            banco.marcar_lido(chave, agora)
            log(f"github {repo}: {k} rastros desde {ref[:10]}")
            n += k
    return n


def importar_arquivo(banco: Banco, fonte: str, caminho: Path) -> int:
    """Lista JSON de {chave, inicio, fim?, campos}. É como a agenda e o Granola entram no banco."""
    lista = json.loads(caminho.read_text())
    rastros = []
    for x in lista:
        try:
            ts = _ts(x["inicio"])
            fim = _ts(x["fim"]) if x.get("fim") else None
        except (KeyError, ValueError):
            continue
        rastros.append({"fonte": fonte, "chave": str(x["chave"]), "ts": ts, "fim": fim, "campos": x.get("campos") or {}})
    return banco.gravar_rastros(rastros)


_ATA_ID = re.compile(r"ID Granola:\s*([0-9a-f][0-9a-f-]{7,})", re.I)
_ATA_DATA = re.compile(r"Data/hora:\s*(\d{2})/(\d{2})/(\d{4})\s+(\d{1,2}):(\d{2})")
_ATA_EVENTO = re.compile(r"evento de calend[aá]rio\s+\"[^\"]*\",\s*(\d{1,2}):(\d{2})\s*[–-]\s*(\d{1,2}):(\d{2})")


def texto_doc(doc: dict) -> str:
    """Texto corrido de um documento do Google Docs (só parágrafos; basta para o cabeçalho da ata)."""
    return "".join(e.get("textRun", {}).get("content", "")
                   for b in (doc.get("body") or {}).get("content") or []
                   for e in (b.get("paragraph") or {}).get("elements") or [])


def rastro_de_ata(texto: str, doc_id: str, rotulo: str, duracao_min: int = 60) -> dict | None:
    """Cabeçalho da ata → rastro de reunião. Início e fim saem do evento da agenda citado na ata;
    sem evento, início = Data/hora e fim suposto (duracao_min), marcado em `fim_por`."""
    d = _ATA_DATA.search(texto)
    if not d:
        return None
    dia, mes, ano, h, m = (int(x) for x in d.groups())
    inicio = datetime(ano, mes, dia, h, m, tzinfo=SP)
    ev = _ATA_EVENTO.search(texto)
    if ev:
        h1, m1, h2, m2 = (int(x) for x in ev.groups())
        inicio = inicio.replace(hour=h1, minute=m1)
        fim, fim_por = inicio.replace(hour=h2, minute=m2), "agenda"
        if fim <= inicio:
            fim += timedelta(days=1)
    else:
        fim, fim_por = inicio + timedelta(minutes=duracao_min), "suposto"
    gid = _ATA_ID.search(texto)
    chave = "g-" + gid.group(1)[:8] if gid else "d-" + doc_id[:12]
    return {"fonte": "agenda", "chave": chave, "ts": int(inicio.timestamp()), "fim": int(fim.timestamp()),
            "campos": {"agenda": "ata", "pasta_ata": rotulo, "fim_por": fim_por}}


def _ponte(base: str, gancho: str, corpo: dict) -> dict:
    r = urllib.request.Request(f"{base.rstrip('/')}/{gancho}", data=json.dumps(corpo).encode(), method="POST",
                               headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(r, timeout=60) as resp:
        x = json.loads(resp.read() or b"{}")
    return x[0] if isinstance(x, list) and x else x


def importar_atas(banco: Banco, cfg: dict, chamar=_ponte, log=print) -> int:
    """Lê as pastas de atas (Drive, pela ponte do n8n). A pasta diz o projeto: o rastro leva o rótulo
    da pasta em `pasta_ata`, e a regra do projeto casa por ele. Só relê documento que mudou.
    Rastro que já existe (importado à mão, com horário da gravação) mantém início e fim."""
    atas = cfg.get("atas") or {}
    base = atas.get("ponte")
    if not base:
        return 0
    n = 0
    for pasta in atas.get("pastas") or []:
        arquivos = (chamar(base, "drive-list", {"parentId": pasta["id"]}) or {}).get("files") or []
        for f in arquivos:
            if not str(f.get("mimeType", "")).endswith(".document"):
                continue
            marca = f"{pasta['id']}|{f.get('modifiedTime')}"
            if banco.lido(f"ata:{f['id']}") == marca:
                continue
            r = rastro_de_ata(texto_doc(chamar(base, "docs-get", {"docId": f["id"]})), f["id"],
                              pasta["rotulo"], int(atas.get("duracao_min", 60)))
            if r:
                velho = banco.rastro(r["fonte"], r["chave"])
                if velho:
                    velho["campos"]["pasta_ata"] = pasta["rotulo"]
                    r = velho
                n += banco.gravar_rastros([r])
            banco.marcar_lido(f"ata:{f['id']}", marca)
    if n:
        log(f"tempo: {n} atas lidas")
    return n


# ============================================================== distribuição do agente e da extensão

def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def publicar_agente(dist: Path, exe: Path, versao: str):
    d = dist / "agente"
    d.mkdir(parents=True, exist_ok=True)
    shutil.copy2(exe, d / "tempo-agente.exe.tmp")
    os.replace(d / "tempo-agente.exe.tmp", d / "tempo-agente.exe")
    (d / "versao.json").write_text(json.dumps({"versao": versao, "sha256": _sha(d / "tempo-agente.exe")}))


def publicar_extensao(dist: Path, origem: Path):
    d = dist / "extensao"
    if d.exists():
        shutil.rmtree(d)
    d.mkdir(parents=True)
    arquivos = {}
    for f in sorted(origem.iterdir()):
        if f.is_file() and not f.name.startswith("."):
            shutil.copy2(f, d / f.name)
            arquivos[f.name] = _sha(f)
    versao = json.loads((origem / "manifest.json").read_text())["version"]
    (d / "versao.json").write_text(json.dumps({"versao": versao, "arquivos": arquivos}))


# ============================================================== o serviço

class Tempo:
    def __init__(self, cfg: dict, estado_dir: Path, log=print):
        self.cfg = cfg
        self.log = log
        self.banco = Banco(estado_dir / "tempo.db")
        self.dist = estado_dir / "tempo" / "distribuicao"
        self.json = "{}"
        self.resumo_atual: dict | None = None
        self._assinatura = None
        self._dia = None
        self._trava = threading.Lock()
        self.erro = None
        self.avisar = None  # quem hospeda (o painel, por exemplo) liga aqui um gancho de "mudou"

    # --- configuração que o agente lê
    def config_agente(self) -> dict:
        return {"projetos": [{"id": p["id"], "nome": p["nome"]} for p in self.cfg.get("projetos") or []],
                "ocioso_s": int(self.cfg.get("ocioso_s", 120)),
                "historico_desde": min((p.get("inicio") for p in self.cfg.get("projetos") or [] if p.get("inicio")),
                                       default=None)}

    def versao_de(self, qual: str) -> dict:
        arq = self.dist / qual / "versao.json"
        return json.loads(arq.read_text()) if arq.exists() else {"versao": None}

    def arquivo_de(self, qual: str, nome: str) -> Path | None:
        if qual == "agente":
            p = self.dist / "agente" / "tempo-agente.exe"
            return p if p.exists() else None
        permitidos = set((self.versao_de("extensao").get("arquivos") or {}).keys())
        return self.dist / "extensao" / nome if nome in permitidos else None

    # --- entrada
    def receber_lote(self, corpo: dict) -> dict:
        disp = str(corpo.get("dispositivo") or "notebook")[:40]
        n = self.banco.gravar_minutos(disp, corpo.get("minutos") or [])
        r = self.banco.gravar_rastros([{**x, "fonte": "chrome"} for x in corpo.get("rastros") or []])
        self.atualizar()
        return {"minutos": n, "rastros": r}

    def classificar(self, corpo: dict) -> dict:
        if corpo.get("apagar"):
            self.banco.apagar_regra(int(corpo["apagar"]))
        else:
            pid = corpo.get("projeto")
            if pid not in {p["id"] for p in self.cfg.get("projetos") or []}:
                raise ValueError("projeto desconhecido")
            regra = {k: str(v) for k, v in (corpo.get("regra") or {}).items()
                     if k in ("app", "perfil", "grupo", "dominio", "titulo", "caminho") and v}
            if not regra:
                raise ValueError("regra vazia")
            self.banco.nova_regra(pid, regra)
        self.atualizar(forcar=True)
        return {"ok": True}

    # --- leitura lenta (laço de quem hospeda, a cada 15 min)
    def ler_lento(self, agora: datetime):
        try:
            n = importar_claude(self.banco, self.cfg)
            if n:
                self.log(f"tempo: {n} rastros novos das sessões do Claude")
            ultimo = self.banco.lido("github:rodada")
            if not ultimo or (agora - datetime.fromisoformat(ultimo)).total_seconds() > 3600:
                importar_github(self.banco, self.cfg, None, log=self.log)
                self.banco.marcar_lido("github:rodada", agora.isoformat())
            ultimo = self.banco.lido("atas:rodada")
            if not ultimo or (agora - datetime.fromisoformat(ultimo)).total_seconds() > 3600:
                self.banco.marcar_lido("atas:rodada", agora.isoformat())
                importar_atas(self.banco, self.cfg, log=self.log)
            self.erro = None
        except Exception as e:  # noqa: BLE001 — a falha aparece na aba, a conta segue com o que tem
            self.erro = f"{type(e).__name__}: {e}"[:300]
            self.log(f"tempo/ler: {self.erro}")
        self.atualizar()

    def atualizar(self, forcar: bool = False):
        with self._trava:
            hoje = datetime.now(SP).date().isoformat()
            ass = self.banco.assinatura()
            if not forcar and ass == self._assinatura and hoje == self._dia:
                return
            mins, ras, ext = self.banco.ler()
            projs = self.cfg.get("projetos") or []
            contratos = {p["id"]: p["contrato_desde"] for p in projs if p.get("contrato_desde")}
            ag = agregar(juntar(self.cfg, mins, ras, ext), hoje, contratos)
            sinal, semana = sinal_semana(self.cfg, ag["dias"], hoje)
            vh = valor_hora(self.cfg, ag["dias"], hoje)
            if pm := piso_motivos(vh):
                sinal["motivos"] += pm
                if sinal["cor"] in ("verde", "cinza"):
                    sinal["cor"] = "amarelo"
            ultimo_min = max((x["minuto"] for x in mins), default=None)
            dados = {
                "hoje": hoje,
                "projetos": [{"id": p["id"], "nome": p["nome"], "cor": p.get("cor"), "teto": p.get("teto_h_semana"),
                              "inicio": p.get("inicio"), "contrato_desde": p.get("contrato_desde")} for p in projs]
                            + [{"id": p["id"] + PRE, "nome": p["nome"] + " (pré-contrato)", "cor": p.get("cor"),
                                "pre_de": p["id"], "contrato_desde": p["contrato_desde"]}
                               for p in projs if p.get("contrato_desde")],
                "tipos": [t["tipo"] for t in self.cfg.get("tipos") or []] + [self.cfg.get("tipo_padrao", "Desenvolvimento")],
                "alerta_pct": self.cfg.get("alerta_pct", 80),
                **ag,
                "valor_hora": vh, "piso_hora": self.cfg.get("piso_hora"),
                "regras_extra": self.banco.regras_extra(),
                "notebook_visto": datetime.fromtimestamp(ultimo_min * 60, timezone.utc).isoformat() if ultimo_min else None,
                "erro": self.erro,
            }
            self.json = json.dumps(dados, ensure_ascii=False)
            self._assinatura, self._dia = ass, hoje
            self.resumo_atual = {"versao": hashlib.sha1(self.json.encode()).hexdigest()[:12], "sinal": sinal,
                                 "semana": semana, "notebook_visto": dados["notebook_visto"]}
            ja = self.banco.avisados()
            devidos = avisos_devidos(self.cfg, ag["dias"], hoje, ja) + avisos_piso(vh, ja)
        for a in devidos:
            if self._mandar_aviso(corpo_aviso(self.cfg, a)):
                self.banco.marcar_aviso(a)
        if self.avisar:
            self.avisar()

    def _mandar_aviso(self, corpo: dict) -> bool:
        url = self.cfg.get("aviso_webhook") or self.cfg.get("telegram_webhook")
        if not url:
            return False
        try:
            r = urllib.request.Request(url, data=json.dumps(corpo).encode(), method="POST",
                                       headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(r, timeout=20):
                return True
        except Exception as e:  # noqa: BLE001 — tenta de novo na próxima conta
            self.log(f"tempo/aviso: {type(e).__name__}: {e}")
            return False

    def resumo(self) -> dict | None:
        if self.resumo_atual is None:
            self.atualizar()
        return self.resumo_atual


# ============================================================== configuração e estado

def _primeiro(var: str, *candidatos: Path) -> Path:
    if v := os.environ.get(var):
        return Path(v).expanduser()
    return next((c for c in candidatos if c.exists()), candidatos[0])


def carregar() -> tuple[dict, Path]:
    """Config e diretório de estado, sem depender de quem chama (servidor, MCP ou linha de comando)."""
    casa = Path.home()
    arq = _primeiro("TEMPO_CONFIG", casa / ".config" / "ped-tempo" / "config.json",
                    casa / ".config" / "painel" / "projetos.json")
    if "TEMPO_CONFIG" not in os.environ and "PAINEL_CONFIG" in os.environ:
        arq = Path(os.environ["PAINEL_CONFIG"])
    if not arq.exists():
        sys.exit(f"Configuração ausente: {arq}. Copie exemplo.json para lá e preencha.")
    bruto = json.loads(arq.read_text())
    estado = _primeiro("TEMPO_ESTADO", casa / ".local" / "state" / "ped-tempo", casa / ".local" / "state" / "painel")
    if "TEMPO_ESTADO" not in os.environ and "PAINEL_ESTADO" in os.environ:
        estado = Path(os.environ["PAINEL_ESTADO"])
    return (bruto.get("tempo") if isinstance(bruto.get("tempo"), dict) else bruto), estado


# ============================================================== linha de comando

def _cli():
    import argparse
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    im = sub.add_parser("importar")
    im.add_argument("--desde")
    im.add_argument("--sem-github", action="store_true")
    ia_ = sub.add_parser("importar-arquivo")
    ia_.add_argument("fonte")
    ia_.add_argument("arquivo", type=Path)
    pa = sub.add_parser("publicar-agente")
    pa.add_argument("exe", type=Path)
    pa.add_argument("versao")
    pe = sub.add_parser("publicar-extensao")
    pe.add_argument("pasta", type=Path)
    sub.add_parser("resumo")
    a = ap.parse_args()

    cfg, estado = carregar()
    banco = Banco(estado / "tempo.db")
    dist = estado / "tempo" / "distribuicao"
    if a.cmd == "importar":
        print(f"claude: {importar_claude(banco, cfg)} rastros")
        if not a.sem_github:
            print(f"github: {importar_github(banco, cfg, a.desde)} rastros")
    elif a.cmd == "importar-arquivo":
        print(f"{a.fonte}: {importar_arquivo(banco, a.fonte, a.arquivo)} rastros")
    elif a.cmd == "publicar-agente":
        publicar_agente(dist, a.exe, a.versao)
        print(json.dumps(json.loads((dist / "agente" / "versao.json").read_text())))
    elif a.cmd == "publicar-extensao":
        publicar_extensao(dist, a.pasta)
        print((dist / "extensao" / "versao.json").read_text())
    elif a.cmd == "resumo":
        t = Tempo(cfg, estado)
        t.atualizar(forcar=True)
        d = json.loads(t.json)
        print(json.dumps(t.resumo_atual, ensure_ascii=False, indent=1))
        por_mes: dict[str, dict[str, float]] = {}
        for dia, x in d["dias"].items():
            for p, cel in x.items():
                m = por_mes.setdefault(dia[:7], {})
                for o in ORIGENS:
                    m[f"{p}/{o}"] = m.get(f"{p}/{o}", 0) + cel[o] / 60
        for mes in sorted(por_mes):
            print(mes, {k: round(v, 1) for k, v in sorted(por_mes[mes].items()) if v >= 0.05})


if __name__ == "__main__":
    _cli()
