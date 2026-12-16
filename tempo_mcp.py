#!/usr/bin/env python3
"""Servidor MCP do Tempo: perguntar as horas por conversa, no Claude ou em outro cliente MCP.

Lê o `tempo.db` direto, pela mesma conta do servidor (`juntar` → `agregar`). Não abre porta:
fala JSON-RPC pela entrada e pela saída padrão (transporte stdio do MCP). Nunca manda aviso;
quem avisa é o servidor.

Ferramentas:
  horas        — horas por projeto num período, separando agenda, medido e estimado
  teto         — a semana contra o teto de cada projeto, e se dá para fechar no ritmo
  sem_projeto  — o que o notebook mediu sem projeto nos últimos 30 dias
  classificar  — cria (ou apaga) uma regra; vale também para o passado

Registro no Claude Code:
  claude mcp add --scope user ped-tempo -- python3 /caminho/do/ped-tempo/tempo_mcp.py

Config e estado: os mesmos do servidor (ver `tempo.carregar`).
"""
from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tempo  # noqa: E402

VERSAO = "0.1.0"
PROTOCOLO = "2025-06-18"
CAMPOS_REGRA = ("app", "perfil", "grupo", "dominio", "titulo", "caminho")

FERRAMENTAS = [
    {"name": "horas",
     "description": "Horas por projeto num período, em horas decimais, separando agenda (reunião), medido "
                    "(notebook) e estimado (reconstruído de commits e sessões do Claude). Traz também as horas "
                    "por tipo de ação, as horas de robô (não somam) e o total sem projeto.",
     "inputSchema": {"type": "object", "properties": {
         "periodo": {"type": "string", "enum": ["dia", "semana", "mes", "tudo"], "default": "semana"},
         "ref": {"type": "string", "description": "Um dia do período, AAAA-MM-DD. Padrão: hoje (São Paulo)."},
         "projeto": {"type": "string", "description": "id ou nome do projeto; sem ele, todos."}}}},
    {"name": "teto",
     "description": "A semana (segunda a domingo) de cada projeto contra o teto semanal: horas feitas, quanto "
                    "falta e a projeção no ritmo dos dias úteis já passados.",
     "inputSchema": {"type": "object", "properties": {
         "ref": {"type": "string", "description": "Um dia da semana, AAAA-MM-DD. Padrão: hoje."}}}},
    {"name": "sem_projeto",
     "description": "Minutos medidos no notebook sem projeto nos últimos 30 dias, agrupados por app, perfil do "
                    "Chrome e domínio, com os títulos de janela mais comuns. O que casar com as regras `privado` da config "
                    "aparece só como soma em privado_min. Lista também as regras criadas "
                    "por conversa ou pela aba.",
     "inputSchema": {"type": "object", "properties": {
         "titulos": {"type": "boolean", "default": True, "description": "incluir os títulos de janela"}}}},
    {"name": "classificar",
     "description": "Cria uma regra que põe num projeto todo minuto que casar com ela, inclusive no passado. "
                    "Padrões são glob sem diferenciar maiúsculas nem acentos (ex.: dominio '*.inpi.gov.br', "
                    "titulo '*nome curto*'). Mais de um campo: todos precisam casar. Para desfazer, passe "
                    "`apagar` com o id da regra (veja `sem_projeto`).",
     "inputSchema": {"type": "object", "properties": {
         "projeto": {"type": "string", "description": "id ou nome do projeto"},
         **{c: {"type": "string"} for c in CAMPOS_REGRA},
         "apagar": {"type": "integer", "description": "id da regra a apagar"}}}},
]


class Erro(Exception):
    """Erro do pedido: volta ao cliente como resultado com isError, não derruba o servidor."""


class Servidor:
    def __init__(self, cfg: dict, estado: Path):
        self.cfg = cfg
        self.banco = tempo.Banco(estado / "tempo.db")
        self._cache: tuple | None = None

    # ------------------------------------------------------------ conta
    def _hoje(self) -> str:
        return datetime.now(tempo.SP).date().isoformat()

    def _dados(self) -> dict:
        """A conta inteira leva alguns segundos; refaz só quando o banco muda."""
        hoje = self._hoje()
        chave = (self.banco.assinatura(), hoje)
        if not self._cache or self._cache[0] != chave:
            mins, ras, ext = self.banco.ler()
            projs = self.cfg.get("projetos") or []
            contratos = {p["id"]: p["contrato_desde"] for p in projs if p.get("contrato_desde")}
            self._cache = (chave, tempo.agregar(tempo.juntar(self.cfg, mins, ras, ext), hoje, contratos))
        return self._cache[1]

    def _projetos(self) -> list[dict]:
        return self.cfg.get("projetos") or []

    def _nome(self, chave: str) -> str:
        if chave == "_sem":
            return "sem projeto"
        base = chave.removesuffix(tempo.PRE)
        nome = next((p["nome"] for p in self._projetos() if p["id"] == base), base)
        return nome + " (pré-contrato)" if chave.endswith(tempo.PRE) else nome

    def _achar(self, quem: str) -> str:
        alvo = tempo._sem_acento(quem.strip())
        for p in self._projetos():
            if alvo in (tempo._sem_acento(p["id"]), tempo._sem_acento(p["nome"])):
                return p["id"]
        nomes = ", ".join(f"{p['nome']} ({p['id']})" for p in self._projetos())
        raise Erro(f"projeto desconhecido: {quem}. Projetos: {nomes}")

    @staticmethod
    def _ref(a: dict, hoje: str) -> str:
        ref = a.get("ref") or hoje
        try:
            date.fromisoformat(ref)
        except ValueError:
            raise Erro("ref precisa ser AAAA-MM-DD") from None
        return ref

    # ------------------------------------------------------------ ferramentas
    def horas(self, a: dict) -> dict:
        d = self._dados()
        hoje = self._hoje()
        periodo, ref = a.get("periodo") or "semana", self._ref(a, hoje)
        if periodo not in ("dia", "semana", "mes", "tudo"):
            raise Erro("periodo: dia, semana, mes ou tudo")
        so = self._achar(a["projeto"]) if a.get("projeto") else None

        def dentro(dia: str) -> bool:
            return dia == ref if periodo == "dia" else tempo.no_periodo(dia, periodo, ref)

        por: dict[str, dict] = {}
        dias_vistos = sorted(dia for dia in d["dias"] if dentro(dia))
        for dia in dias_vistos:
            for chave, cel in d["dias"][dia].items():
                if so and chave.removesuffix(tempo.PRE) != so:
                    continue
                e = por.setdefault(chave, {"agenda": 0.0, "medido": 0.0, "estimado": 0.0, "tipos": {}})
                for o in tempo.ORIGENS:
                    e[o] += cel[o]
                for t, v in cel["tipos"].items():
                    e["tipos"][t] = e["tipos"].get(t, 0.0) + v
        robos: dict[str, float] = {}
        for dia, x in d["robos"].items():
            if dentro(dia):
                for p, v in x.items():
                    if not so or p == so:
                        robos[p] = robos.get(p, 0.0) + v

        def h(m: float) -> float:
            return round(m / 60, 1)

        linhas = []
        for chave, e in sorted(por.items(), key=lambda kv: -sum(kv[1][o] for o in tempo.ORIGENS)):
            total = sum(e[o] for o in tempo.ORIGENS)
            if total < 3:
                continue
            linhas.append({"projeto": self._nome(chave), "id": chave, "total_h": h(total),
                           **{f"{o}_h": h(e[o]) for o in tempo.ORIGENS},
                           "tipos_h": {t: h(v) for t, v in sorted(e["tipos"].items(), key=lambda kv: -kv[1]) if v >= 3}})
        return {"periodo": periodo, "ref": ref,
                "de": dias_vistos[0] if dias_vistos else None, "ate": dias_vistos[-1] if dias_vistos else None,
                "projetos": linhas,
                "robos_h": {self._nome(p): h(v) for p, v in robos.items() if v >= 3},
                "obs": "agenda + medido + estimado = total. Estimado é reconstrução, não medição. "
                       "Horas de robô não entram no total."}

    def teto(self, a: dict) -> dict:
        d = self._dados()
        hoje = self._hoje()
        ref = self._ref(a, hoje)
        seg = tempo.segunda_de(date.fromisoformat(ref))
        # dias úteis já passados na semana (hoje conta); semana passada inteira conta 5
        uteis = sum(1 for i in range(5) if (seg + timedelta(days=i)).isoformat() <= hoje)
        sinal, semana = tempo.sinal_semana(self.cfg, d["dias"], ref)
        linhas = []
        for s in semana:
            e = {"projeto": s["nome"], "horas": s["horas"], "teto": s["teto"]}
            if s["teto"]:
                e["falta_h"] = round(s["teto"] - s["horas"], 1)
                e["pct"] = round(100 * s["horas"] / s["teto"])
                if 0 < uteis < 5:
                    proj = s["horas"] * 5 / uteis
                    e["projecao_h"] = round(proj, 1)
                    e["no_ritmo"] = "passa do teto" if proj > s["teto"] else "fecha dentro do teto"
            linhas.append(e)
        return {"semana": seg.isoformat(), "dias_uteis_passados": uteis, "sinal": sinal["cor"],
                "projetos": linhas, "alerta_pct": self.cfg.get("alerta_pct", 80)}

    def sem_projeto(self, a: dict) -> dict:
        """O que sai daqui vai para o modelo. Grupo ou título que casar com uma regra de `privado`
        (seção `tempo` da config) some da lista e vira só uma soma de minutos."""
        d = self._dados()
        privado = self.cfg.get("privado") or []
        com_titulos = a.get("titulos", True)
        grupos, oculto = [], 0.0
        for g in d["sem_projeto"]:
            base = {"app": g["app"], "perfil": g["perfil"], "dominio": g["dominio"]}
            if any(tempo.casa(r, base) for r in privado):
                oculto += g["minutos"]
                continue
            titulos = [t for t in g["titulos"] if not any(tempo.casa(r, {**base, "titulo": t}) for r in privado)]
            if g["titulos"] and not titulos:
                oculto += g["minutos"]
                continue
            e = {k: v for k, v in base.items() if v}
            e["minutos"] = g["minutos"]
            if com_titulos and titulos:
                e["titulos"] = titulos
            grupos.append(e)
        return {"janela_dias": tempo.DIAS_SEM_PROJETO, "grupos": grupos, "privado_min": round(oculto, 1),
                "regras_extra": [{"id": r["id"], "projeto": self._nome(r["projeto"]), "regra": r["regra"],
                                  "criada": r["criada"][:10]} for r in self.banco.regras_extra()]}

    def classificar(self, a: dict) -> dict:
        if a.get("apagar") is not None:
            rid = int(a["apagar"])
            if rid not in {r["id"] for r in self.banco.regras_extra()}:
                raise Erro(f"não há regra com id {rid}")
            self.banco.apagar_regra(rid)
            return {"ok": True, "apagada": rid}
        if not a.get("projeto"):
            raise Erro("diga o projeto")
        pid = self._achar(a["projeto"])
        regra = {c: str(a[c]) for c in CAMPOS_REGRA if a.get(c)}
        if not regra:
            raise Erro(f"regra vazia: use ao menos um de {', '.join(CAMPOS_REGRA)}")
        self.banco.nova_regra(pid, regra)
        rid = self.banco.regras_extra()[0]["id"]
        return {"ok": True, "id": rid, "projeto": self._nome(pid), "regra": regra,
                "obs": "o servidor recalcula sozinho na próxima leitura"}

    # ------------------------------------------------------------ protocolo
    def tratar(self, msg: dict) -> dict | None:
        metodo, mid = msg.get("method"), msg.get("id")
        if mid is None:
            return None  # notificação (ex.: notifications/initialized): não tem resposta
        try:
            if metodo == "initialize":
                res = {"protocolVersion": (msg.get("params") or {}).get("protocolVersion") or PROTOCOLO,
                       "capabilities": {"tools": {}},
                       "serverInfo": {"name": "ped-tempo", "version": VERSAO}}
            elif metodo == "ping":
                res = {}
            elif metodo == "tools/list":
                res = {"tools": FERRAMENTAS}
            elif metodo == "tools/call":
                p = msg.get("params") or {}
                nome = p.get("name")
                if nome not in {f["name"] for f in FERRAMENTAS}:
                    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"ferramenta desconhecida: {nome}"}}
                try:
                    texto, erro = json.dumps(getattr(self, nome)(p.get("arguments") or {}), ensure_ascii=False), False
                except Erro as e:
                    texto, erro = str(e), True
                res = {"content": [{"type": "text", "text": texto}], "isError": erro}
            else:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"método desconhecido: {metodo}"}}
        except Exception as e:  # noqa: BLE001 — falha interna vira erro do pedido, o servidor segue
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": f"{type(e).__name__}: {e}"[:300]}}
        return {"jsonrpc": "2.0", "id": mid, "result": res}


def main():
    srv = Servidor(*tempo.carregar())
    for linha in sys.stdin:
        if not linha.strip():
            continue
        try:
            msg = json.loads(linha)
        except json.JSONDecodeError:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "JSON inválido"}}
        else:
            resp = srv.tratar(msg)
        if resp is not None:
            sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
