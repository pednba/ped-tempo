package main

import (
	"os"
	"path/filepath"
	"testing"
	"time"
)

func TestJuntadorFechaNaViradaDoMinuto(t *testing.T) {
	j := novoJuntador()
	base := time.Unix(60*1000, 0)
	ed := Amostra{App: "code.exe", Titulo: "a", Ativo: true}
	nav := Amostra{App: "chrome.exe", Dominio: "x.com", Ativo: false}
	for i := 0; i < 8; i++ {
		if m := j.Somar(base.Add(time.Duration(i*5)*time.Second), ed, 5, "p"); m != nil {
			t.Fatal("fechou cedo")
		}
	}
	for i := 8; i < 12; i++ {
		j.Somar(base.Add(time.Duration(i*5)*time.Second), nav, 5, "p")
	}
	m := j.Somar(base.Add(60*time.Second), ed, 5, "p")
	if m == nil || m.Minuto != 1000 || m.App != "code.exe" || m.AtivoS != 40 || m.Bandeja != "p" {
		t.Fatalf("minuto errado: %+v", m)
	}
}

func TestAtivoNuncaPassaDe60(t *testing.T) {
	j := novoJuntador()
	base := time.Unix(60*5, 0)
	for i := 0; i < 20; i++ {
		j.Somar(base.Add(time.Duration(i)*time.Second), Amostra{App: "a", Ativo: true}, 5, "")
	}
	if m := j.Fechar(""); m.AtivoS != 60 {
		t.Fatalf("ativo %d", m.AtivoS)
	}
}

func TestRelatoMaisRecenteEmFoco(t *testing.T) {
	var r Relatos
	agora := time.Now()
	r.Guardar(Relato{Perfil: "um", Dominio: "a", Foco: true}, agora.Add(-10*time.Second))
	r.Guardar(Relato{Perfil: "dois", Dominio: "b", Foco: true}, agora.Add(-5*time.Second))
	r.Guardar(Relato{Perfil: "tres", Dominio: "c", Foco: false}, agora)
	x, ok := r.EmFoco(agora)
	if !ok || x.Perfil != "dois" {
		t.Fatalf("esperava dois, veio %+v", x)
	}
	if _, ok := r.EmFoco(agora.Add(5 * time.Minute)); ok {
		t.Fatal("relato velho não vale")
	}
}

func TestFilaSobreviveEDevolve(t *testing.T) {
	f := &Fila{arq: filepath.Join(t.TempDir(), "fila.jsonl")}
	f.Pôr(itemFila{M: &Minuto{Minuto: 1, App: "a"}}, itemFila{R: []byte(`{"chave":"k","ts":1}`)})
	itens := f.Tirar()
	if len(itens) != 2 || itens[0].M.App != "a" || string(itens[1].R) != `{"chave":"k","ts":1}` {
		t.Fatalf("fila: %+v", itens)
	}
	if _, err := os.Stat(f.arq); !os.IsNotExist(err) {
		t.Fatal("a fila devia estar vazia")
	}
}
