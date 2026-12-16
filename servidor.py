#!/usr/bin/env python3
"""Servidor do PED Tempo, para quem não tem painel: recebe os minutos do agente, lê as fontes
lentas (sessões do Claude, GitHub, atas) a cada 15 min e responde às rotas `/tempo/*`.

Escuta em 127.0.0.1:8005 por padrão (`TEMPO_ESCUTA=IP:PORTA` muda). Não tem senha nem TLS: deixe
na própria máquina ou numa rede privada (Tailscale, por exemplo) e liste os aparelhos em
`notebook_ips` na config.

  python3 servidor.py
"""
from __future__ import annotations

import os
import sys
import threading
import time
import traceback
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent))
import tempo  # noqa: E402
import tempo_http  # noqa: E402


def _log(msg: str):
    print(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {msg}", file=sys.stderr, flush=True)


def laco(t: tempo.Tempo, intervalo: int):
    while True:
        try:
            t.ler_lento(datetime.now(timezone.utc))
        except Exception:  # noqa: BLE001 — o laço não pode morrer
            _log("ler: " + traceback.format_exc(limit=4))
        time.sleep(intervalo)


def criar(t: tempo.Tempo):
    class Handler(BaseHTTPRequestHandler):
        server_version = "ped-tempo"

        def log_message(self, fmt, *args):
            _log(f"{self.client_address[0]} {fmt % args}")

        def _responder(self, r: tuple[int, bytes, str]):
            codigo, corpo, tipo = r
            self.send_response(codigo)
            self.send_header("Content-Type", tipo)
            self.send_header("Content-Length", str(len(corpo)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(corpo)

        def do_GET(self):
            rota = urlparse(self.path).path
            if rota == "/":
                rota = "/tempo/semana"
            self._responder(tempo_http.get(t, rota) if tempo_http.rota_get(rota) else (404, b"nada aqui", tempo_http.TEXTO))

        def do_POST(self):
            rota = urlparse(self.path).path
            if self.headers.get("X-Painel") != "1" or not tempo_http.rota_post(rota):
                self._responder((404, b"nada aqui", tempo_http.TEXTO))
                return
            self._responder(tempo_http.post(t, rota, self.client_address[0],
                                            int(self.headers.get("Content-Length") or 0), self.rfile.read))

    return Handler


def main():
    cfg, estado = tempo.carregar()
    t = tempo.Tempo(cfg, estado, _log)
    t.atualizar(forcar=True)
    threading.Thread(target=laco, args=(t, int(cfg.get("intervalo_s", 900))), daemon=True).start()
    host, _, porta = os.environ.get("TEMPO_ESCUTA", "127.0.0.1:8005").rpartition(":")
    srv = ThreadingHTTPServer((host or "127.0.0.1", int(porta)), criar(t))
    _log(f"ped-tempo em http://{host}:{porta} (estado em {estado})")
    srv.serve_forever()


if __name__ == "__main__":
    main()
