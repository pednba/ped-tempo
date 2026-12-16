//go:build windows

package main

import (
	_ "embed"
	"fmt"
	"strings"
	"sync"

	"github.com/getlantern/systray"
)

//go:embed icone.ico
var icone []byte

// bandeja mostra o projeto atual, pausa e o estado da semana. A lista de projetos vem do
// painel; projeto novo aparece aqui sem reinstalar nada.
func bandeja(a *Agente) {
	systray.Run(func() { montar(a) }, func() {})
}

const maxProjetos = 12

func montar(a *Agente) {
	systray.SetIcon(icone)
	systray.SetTitle("Tempo")
	systray.SetTooltip("Tempo")

	semana := systray.AddMenuItem("Semana: lendo…", "")
	semana.Disable()
	systray.AddSeparator()
	rotulo := systray.AddMenuItem("Projeto atual", "Vale para o que nenhuma regra identificar")
	rotulo.Disable()
	nenhum := systray.AddMenuItemCheckbox("Nenhum", "", false)
	itens := make([]*systray.MenuItem, maxProjetos)
	for i := range itens {
		itens[i] = systray.AddMenuItemCheckbox("", "", false)
		itens[i].Hide()
	}
	systray.AddSeparator()
	pausa := systray.AddMenuItemCheckbox("Pausar medição", "", false)
	painel := systray.AddMenuItem("Abrir painel", "")
	sair := systray.AddMenuItem("Sair", "")

	var mu sync.Mutex
	ids := make([]string, maxProjetos)
	redesenhar := func() {
		mu.Lock()
		defer mu.Unlock()
		e := a.Estado()
		a.mu.Lock()
		projs, sem := a.projetos, a.semana
		a.mu.Unlock()
		for i, it := range itens {
			if i < len(projs) {
				ids[i] = projs[i].ID
				it.SetTitle(projs[i].Nome)
				it.Show()
				if projs[i].ID == e.Bandeja {
					it.Check()
				} else {
					it.Uncheck()
				}
			} else {
				ids[i] = ""
				it.Hide()
			}
		}
		if e.Bandeja == "" {
			nenhum.Check()
		} else {
			nenhum.Uncheck()
		}
		if e.Pausado {
			pausa.Check()
		} else {
			pausa.Uncheck()
		}
		texto := "Semana: sem dados"
		if len(sem.Sinal.Motivos) > 0 {
			texto = strings.Join(sem.Sinal.Motivos, " · ")
		}
		semana.SetTitle(corta(texto, 90))
		dica := fmt.Sprintf("Tempo %s", versao)
		if e.Pausado {
			dica += " — pausado"
		}
		systray.SetTooltip(dica + "\n" + corta(texto, 100))
	}
	a.mudou = redesenhar
	redesenhar()

	go func() { for range nenhum.ClickedCh { a.MudarEstado(func(e *Estado) { e.Bandeja = "" }) } }()
	for i := range itens {
		i := i
		go func() {
			for range itens[i].ClickedCh {
				mu.Lock()
				id := ids[i]
				mu.Unlock()
				a.MudarEstado(func(e *Estado) { e.Bandeja = id })
			}
		}()
	}
	go func() { for range pausa.ClickedCh { a.MudarEstado(func(e *Estado) { e.Pausado = !e.Pausado }) } }()
	go func() { for range painel.ClickedCh { abrir(a.url("/#tempo")) } }()
	go func() { <-sair.ClickedCh; systray.Quit() }()
}
