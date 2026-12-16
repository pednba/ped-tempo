"""Rotas HTTP do Tempo, sem servidor: quem hospeda (o `servidor.py` daqui ou outro painel) chama
`get` e `post` e devolve a resposta. Assim as rotas que o agente e a extensão usam ficam escritas
uma vez só.

Cada função devolve (código HTTP, corpo em bytes, Content-Type).
"""
from __future__ import annotations

import json

from tempo import Tempo

JSON = "application/json; charset=utf-8"
TEXTO = "text/plain; charset=utf-8"
LOTE_MAX = 20 * 1024 * 1024


def _json(codigo: int, dado) -> tuple[int, bytes, str]:
    return codigo, json.dumps(dado, ensure_ascii=False).encode(), JSON


def rota_get(rota: str) -> bool:
    return rota == "/tempo.json" or rota.startswith("/tempo/")


def rota_post(rota: str) -> bool:
    return rota in ("/tempo/lote", "/tempo/classificar")


def get(t: Tempo, rota: str) -> tuple[int, bytes, str]:
    if rota == "/tempo.json":
        return 200, t.json.encode(), JSON
    if rota == "/tempo/config":
        return _json(200, t.config_agente())
    if rota == "/tempo/semana":
        return _json(200, t.resumo() or {})
    if rota in ("/tempo/agente/versao", "/tempo/extensao/versao"):
        return _json(200, t.versao_de(rota.split("/")[2]))
    if rota.startswith(("/tempo/agente/", "/tempo/extensao/")):
        _, _, qual, nome = rota.split("/", 3)
        arq = t.arquivo_de(qual, nome)
        if not arq or not arq.is_file():
            return 404, b"nada aqui", TEXTO
        tipo = {".js": "text/javascript", ".json": "application/json", ".html": "text/html; charset=utf-8",
                ".png": "image/png"}.get(arq.suffix, "application/octet-stream")
        return 200, arq.read_bytes(), tipo
    return 404, b"nada aqui", TEXTO


def post(t: Tempo, rota: str, ip: str, tamanho: int, ler) -> tuple[int, bytes, str]:
    """`ler(n)` lê n bytes do corpo. Quem chama já conferiu o cabeçalho `X-Painel: 1`, que um
    formulário de outra origem não consegue mandar sem CORS."""
    # O lote só vem dos aparelhos listados: um minuto forjado entraria na conta das horas.
    ips = t.cfg.get("notebook_ips") or []
    if rota == "/tempo/lote" and ips and ip not in ips:
        return 403, b"so o notebook", TEXTO
    if tamanho > LOTE_MAX:
        return _json(413, {"erro": "lote grande demais"})
    try:
        corpo = json.loads(ler(tamanho) or b"{}")
        r = t.receber_lote(corpo) if rota == "/tempo/lote" else t.classificar(corpo)
    except (ValueError, TypeError) as e:
        return _json(400, {"erro": str(e)})
    return _json(200, r)
