//go:build !windows

// Fora do Windows o agente não mede nada: estes stubs existem só para o código compilar e
// os testes rodarem no servidor.
package main

import (
	"os"
	"time"
)

func janelaEmFoco() (string, string, bool) { return "", "", false }
func semEntradaHa() time.Duration           { return 0 }
func instanciaUnica() bool                  { return true }
func liberarInstancia()                     {}
func reiniciar(string)                      { os.Exit(0) }
func instalar(string)                       {}
func abrir(string)                          {}
func bandeja(*Agente)                       { select {} }
