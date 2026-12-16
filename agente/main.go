// Agente do Tempo: mede o tempo ativo por janela no Windows e manda ao painel.
//
// Só mede. Projeto, regra, tipo e teto moram no servidor; aqui não há nome de projeto
// nenhum. A cada 5 s olha a janela em foco e o instante da última entrada (teclado ou
// mouse); a cada minuto fecha um registro; a cada 5 min manda o que juntou.
// Nada de captura de tela nem de teclas.
package main

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
)

// Preenchidos no build (-ldflags "-X main.versao=... -X main.painelPadrao=...").
var (
	versao       = "dev"
	painelPadrao = ""
)

const (
	passo        = 5 * time.Second
	envio        = 5 * time.Minute
	leituraCfg   = 15 * time.Minute
	portaLocal   = "127.0.0.1:47600"
	relatoValido = 90 * time.Second
	maxTitulo    = 120
)

// ---------------------------------------------------------------- configuração local

type Config struct {
	Painel      string `json:"painel"`
	Dispositivo string `json:"dispositivo"`
}

type Estado struct {
	Bandeja string `json:"bandeja"`
	Pausado bool   `json:"pausado"`
}

func pasta() string {
	base := os.Getenv("LOCALAPPDATA")
	if base == "" {
		base, _ = os.UserConfigDir()
	}
	return filepath.Join(base, "tempo")
}

func lerJSON(arq string, v any) error {
	b, err := os.ReadFile(arq)
	if err != nil {
		return err
	}
	return json.Unmarshal(b, v)
}

func gravarJSON(arq string, v any) error {
	b, _ := json.MarshalIndent(v, "", "  ")
	tmp := arq + ".tmp"
	if err := os.WriteFile(tmp, b, 0o600); err != nil {
		return err
	}
	return os.Rename(tmp, arq)
}

// ---------------------------------------------------------------- amostra e minuto

// Amostra é o que se vê a cada passo.
type Amostra struct {
	App, Perfil, Grupo, Dominio, Caminho, Titulo string
	Ativo                                        bool
}

func (a Amostra) chave() string {
	return a.App + "\x00" + a.Perfil + "\x00" + a.Grupo + "\x00" + a.Dominio + "\x00" + a.Caminho + "\x00" + a.Titulo
}

// Minuto é o que vai ao painel: a janela que mais apareceu no minuto e quantos segundos
// houve entrada.
type Minuto struct {
	Minuto  int64  `json:"minuto"`
	App     string `json:"app"`
	Perfil  string `json:"perfil,omitempty"`
	Grupo   string `json:"grupo,omitempty"`
	Dominio string `json:"dominio,omitempty"`
	Caminho string `json:"caminho,omitempty"`
	Titulo  string `json:"titulo,omitempty"`
	AtivoS  int    `json:"ativo_s"`
	Bandeja string `json:"bandeja,omitempty"`
}

// Juntador acumula amostras de um minuto.
type Juntador struct {
	minuto  int64
	contas  map[string]int
	exemplo map[string]Amostra
	ativoS  int
}

func novoJuntador() *Juntador {
	return &Juntador{contas: map[string]int{}, exemplo: map[string]Amostra{}}
}

// Somar devolve o minuto anterior fechado quando a amostra cai num minuto novo.
func (j *Juntador) Somar(t time.Time, a Amostra, seg int, bandeja string) *Minuto {
	m := t.Unix() / 60
	var fechado *Minuto
	if j.minuto != 0 && m != j.minuto {
		fechado = j.Fechar(bandeja)
	}
	j.minuto = m
	k := a.chave()
	j.contas[k]++
	j.exemplo[k] = a
	if a.Ativo {
		j.ativoS += seg
	}
	return fechado
}

func (j *Juntador) Fechar(bandeja string) *Minuto {
	if j.minuto == 0 || len(j.contas) == 0 {
		return nil
	}
	chaves := make([]string, 0, len(j.contas))
	for k := range j.contas {
		chaves = append(chaves, k)
	}
	sort.Slice(chaves, func(x, y int) bool {
		if j.contas[chaves[x]] != j.contas[chaves[y]] {
			return j.contas[chaves[x]] > j.contas[chaves[y]]
		}
		return chaves[x] < chaves[y]
	})
	a := j.exemplo[chaves[0]]
	s := j.ativoS
	if s > 60 {
		s = 60
	}
	out := &Minuto{Minuto: j.minuto, App: a.App, Perfil: a.Perfil, Grupo: a.Grupo, Dominio: a.Dominio, Caminho: a.Caminho,
		Titulo: a.Titulo, AtivoS: s, Bandeja: bandeja}
	j.minuto, j.ativoS = 0, 0
	j.contas, j.exemplo = map[string]int{}, map[string]Amostra{}
	return out
}

// ---------------------------------------------------------------- relatos da extensão

// Relato vem da extensão de um perfil do Chrome. Todos os perfis dividem o processo
// chrome.exe; só a extensão sabe qual perfil está na janela em foco.
type Relato struct {
	Perfil  string `json:"perfil"`
	Grupo   string `json:"grupo"` // nome do grupo de abas da aba ativa, se houver
	Dominio string `json:"dominio"`
	Caminho string `json:"caminho"`
	Foco    bool   `json:"foco"`
	visto   time.Time
}

type Relatos struct {
	mu  sync.Mutex
	por map[string]Relato
}

func (r *Relatos) Guardar(x Relato, agora time.Time) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.por == nil {
		r.por = map[string]Relato{}
	}
	x.visto = agora
	r.por[x.Perfil] = x
}

// EmFoco devolve o relato mais recente de um perfil com janela em foco.
func (r *Relatos) EmFoco(agora time.Time) (Relato, bool) {
	r.mu.Lock()
	defer r.mu.Unlock()
	var melhor Relato
	ok := false
	for _, x := range r.por {
		if !x.Foco || agora.Sub(x.visto) > relatoValido {
			continue
		}
		if !ok || x.visto.After(melhor.visto) {
			melhor, ok = x, true
		}
	}
	return melhor, ok
}

// ---------------------------------------------------------------- fila em disco

// Fila guarda minutos e rastros até o painel confirmar. Sobrevive a reinício e a rede fora.
type Fila struct {
	mu  sync.Mutex
	arq string
}

type itemFila struct {
	M *Minuto         `json:"m,omitempty"`
	R json.RawMessage `json:"r,omitempty"`
}

func (f *Fila) Pôr(itens ...itemFila) {
	f.mu.Lock()
	defer f.mu.Unlock()
	fh, err := os.OpenFile(f.arq, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err != nil {
		log.Printf("fila: %v", err)
		return
	}
	defer fh.Close()
	w := bufio.NewWriter(fh)
	for _, it := range itens {
		b, _ := json.Marshal(it)
		w.Write(b)
		w.WriteByte('\n')
	}
	w.Flush()
}

// Tirar lê tudo e zera a fila; se o envio falhar, quem chamou devolve com Pôr.
func (f *Fila) Tirar() []itemFila {
	f.mu.Lock()
	defer f.mu.Unlock()
	b, err := os.ReadFile(f.arq)
	if err != nil || len(b) == 0 {
		return nil
	}
	var out []itemFila
	sc := bufio.NewScanner(bytes.NewReader(b))
	sc.Buffer(make([]byte, 64*1024), 4*1024*1024)
	for sc.Scan() {
		var it itemFila
		if json.Unmarshal(sc.Bytes(), &it) == nil {
			out = append(out, it)
		}
	}
	os.Remove(f.arq)
	return out
}

// ---------------------------------------------------------------- conversa com o painel

type Agente struct {
	dir      string
	cfg      Config
	cli      *http.Client
	fila     *Fila
	relatos  Relatos
	mu       sync.Mutex
	estado   Estado
	projetos []Projeto
	semana   Semana
	ociosoS  int
	mudou    func() // a bandeja redesenha
}

type Projeto struct {
	ID   string `json:"id"`
	Nome string `json:"nome"`
}

type Semana struct {
	Sinal struct {
		Cor     string   `json:"cor"`
		Motivos []string `json:"motivos"`
	} `json:"sinal"`
}

func (a *Agente) url(rota string) string {
	return strings.TrimRight(a.cfg.Painel, "/") + rota
}

func (a *Agente) get(rota string, v any) error {
	resp, err := a.cli.Get(a.url(rota))
	if err != nil {
		return err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return fmt.Errorf("%s: %s", rota, resp.Status)
	}
	return json.NewDecoder(resp.Body).Decode(v)
}

func (a *Agente) baixar(rota string) ([]byte, error) {
	resp, err := a.cli.Get(a.url(rota))
	if err != nil {
		return nil, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != 200 {
		return nil, fmt.Errorf("%s: %s", rota, resp.Status)
	}
	return io.ReadAll(io.LimitReader(resp.Body, 64<<20))
}

func (a *Agente) Enviar() {
	itens := a.fila.Tirar()
	if len(itens) == 0 {
		return
	}
	// lotes de até 5000 itens para não passar do limite do painel
	for ini := 0; ini < len(itens); ini += 5000 {
		fim := ini + 5000
		if fim > len(itens) {
			fim = len(itens)
		}
		parte := itens[ini:fim]
		corpo := map[string]any{"dispositivo": a.cfg.Dispositivo, "versao": versao,
			"minutos": []*Minuto{}, "rastros": []json.RawMessage{}}
		var ms []*Minuto
		var rs []json.RawMessage
		for _, it := range parte {
			if it.M != nil {
				ms = append(ms, it.M)
			} else if len(it.R) > 0 {
				rs = append(rs, it.R)
			}
		}
		if ms != nil {
			corpo["minutos"] = ms
		}
		if rs != nil {
			corpo["rastros"] = rs
		}
		b, _ := json.Marshal(corpo)
		req, _ := http.NewRequest("POST", a.url("/tempo/lote"), bytes.NewReader(b))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("X-Painel", "1")
		resp, err := a.cli.Do(req)
		if err == nil {
			io.Copy(io.Discard, resp.Body)
			resp.Body.Close()
			if resp.StatusCode != 200 {
				err = errors.New(resp.Status)
			}
		}
		if err != nil {
			log.Printf("envio: %v (guardo para depois)", err)
			a.fila.Pôr(itens[ini:]...)
			return
		}
	}
}

func (a *Agente) LerConfig() {
	var c struct {
		Projetos []Projeto `json:"projetos"`
		OciosoS  int       `json:"ocioso_s"`
	}
	if err := a.get("/tempo/config", &c); err != nil {
		log.Printf("config: %v", err)
	} else {
		a.mu.Lock()
		a.projetos = c.Projetos
		if c.OciosoS > 0 {
			a.ociosoS = c.OciosoS
		}
		a.mu.Unlock()
	}
	var s Semana
	if err := a.get("/tempo/semana", &s); err == nil {
		a.mu.Lock()
		a.semana = s
		a.mu.Unlock()
	}
	if a.mudou != nil {
		a.mudou()
	}
}

func (a *Agente) Estado() Estado {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.estado
}

func (a *Agente) MudarEstado(f func(*Estado)) {
	a.mu.Lock()
	f(&a.estado)
	e := a.estado
	a.mu.Unlock()
	if err := gravarJSON(filepath.Join(a.dir, "estado.json"), e); err != nil {
		log.Printf("estado: %v", err)
	}
	if a.mudou != nil {
		a.mudou()
	}
}

// ---------------------------------------------------------------- autoatualização

func (a *Agente) Atualizar() {
	var v struct {
		Versao string `json:"versao"`
		Sha256 string `json:"sha256"`
	}
	if err := a.get("/tempo/agente/versao", &v); err != nil || v.Versao == "" || v.Versao == versao {
		return
	}
	b, err := a.baixar("/tempo/agente/tempo-agente.exe")
	if err != nil {
		log.Printf("atualização: %v", err)
		return
	}
	soma := sha256.Sum256(b)
	if hex.EncodeToString(soma[:]) != v.Sha256 {
		log.Printf("atualização: SHA-256 não confere, ignoro")
		return
	}
	exe, err := os.Executable()
	if err != nil {
		return
	}
	novo, velho := exe+".novo", exe+".velho"
	if err := os.WriteFile(novo, b, 0o755); err != nil {
		log.Printf("atualização: %v", err)
		return
	}
	os.Remove(velho)
	// O Windows deixa renomear o executável em uso, não apagar.
	if err := os.Rename(exe, velho); err != nil {
		log.Printf("atualização: %v", err)
		return
	}
	if err := os.Rename(novo, exe); err != nil {
		os.Rename(velho, exe)
		log.Printf("atualização: %v", err)
		return
	}
	log.Printf("atualizado para %s, reiniciando", v.Versao)
	a.Enviar()
	liberarInstancia()
	reiniciar(exe)
}

// SincronizarExtensao mantém %LOCALAPPDATA%\tempo\extensao igual à publicada no painel.
// O Chrome carrega a extensão sem empacotar dessa pasta; ela mesma se recarrega quando a
// versão muda (pergunta ao agente em /extensao/versao).
func (a *Agente) SincronizarExtensao() {
	var v struct {
		Versao   string            `json:"versao"`
		Arquivos map[string]string `json:"arquivos"`
	}
	if err := a.get("/tempo/extensao/versao", &v); err != nil || v.Versao == "" {
		return
	}
	dir := filepath.Join(a.dir, "extensao")
	os.MkdirAll(dir, 0o755)
	for nome, sha := range v.Arquivos {
		if strings.ContainsAny(nome, `/\`) {
			continue
		}
		arq := filepath.Join(dir, nome)
		if atual, err := os.ReadFile(arq); err == nil {
			s := sha256.Sum256(atual)
			if hex.EncodeToString(s[:]) == sha {
				continue
			}
		}
		b, err := a.baixar("/tempo/extensao/" + url.PathEscape(nome))
		if err != nil {
			log.Printf("extensão: %v", err)
			return
		}
		s := sha256.Sum256(b)
		if hex.EncodeToString(s[:]) != sha {
			log.Printf("extensão: SHA-256 de %s não confere", nome)
			return
		}
		os.WriteFile(arq+".tmp", b, 0o644)
		os.Rename(arq+".tmp", arq)
	}
	a.mu.Lock()
	versaoExtensao = v.Versao
	a.mu.Unlock()
}

var versaoExtensao string

// ---------------------------------------------------------------- servidor local da extensão

func (a *Agente) ServirLocal() {
	mux := http.NewServeMux()
	mux.HandleFunc("/relato", func(w http.ResponseWriter, r *http.Request) {
		var x Relato
		if r.Method != "POST" || json.NewDecoder(io.LimitReader(r.Body, 1<<16)).Decode(&x) != nil || x.Perfil == "" {
			http.Error(w, "relato inválido", 400)
			return
		}
		x.Dominio = corta(x.Dominio, 120)
		x.Caminho = corta(x.Caminho, 80)
		x.Grupo = corta(x.Grupo, 60)
		a.relatos.Guardar(x, time.Now())
		w.WriteHeader(204)
	})
	// Histórico do Chrome, mandado uma vez pela extensão de cada perfil: só domínio,
	// horário e perfil. Vira rastro no painel (base da estimativa dos dias sem agente).
	mux.HandleFunc("/historico", func(w http.ResponseWriter, r *http.Request) {
		var lista []struct {
			Chave   string `json:"chave"`
			Ts      int64  `json:"ts"`
			Perfil  string `json:"perfil"`
			Dominio string `json:"dominio"`
		}
		if r.Method != "POST" || json.NewDecoder(io.LimitReader(r.Body, 32<<20)).Decode(&lista) != nil {
			http.Error(w, "histórico inválido", 400)
			return
		}
		itens := make([]itemFila, 0, len(lista))
		for _, h := range lista {
			b, _ := json.Marshal(map[string]any{"chave": corta(h.Chave, 200), "ts": h.Ts,
				"campos": map[string]string{"perfil": corta(h.Perfil, 60), "dominio": corta(h.Dominio, 120)}})
			itens = append(itens, itemFila{R: b})
		}
		a.fila.Pôr(itens...)
		w.WriteHeader(204)
	})
	mux.HandleFunc("/extensao/versao", func(w http.ResponseWriter, r *http.Request) {
		a.mu.Lock()
		v := versaoExtensao
		a.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		json.NewEncoder(w).Encode(map[string]string{"versao": v, "agente": versao})
	})
	ln, err := net.Listen("tcp", portaLocal)
	if err != nil {
		log.Printf("servidor local: %v", err)
		return
	}
	http.Serve(ln, mux)
}

func corta(s string, n int) string {
	r := []rune(s)
	if len(r) > n {
		return string(r[:n])
	}
	return s
}

// ---------------------------------------------------------------- laços

func (a *Agente) Medir() {
	j := novoJuntador()
	t := time.NewTicker(passo)
	defer t.Stop()
	for agora := range t.C {
		e := a.Estado()
		a.mu.Lock()
		ocioso := time.Duration(a.ociosoS) * time.Second
		a.mu.Unlock()
		if e.Pausado {
			if m := j.Fechar(e.Bandeja); m != nil {
				a.fila.Pôr(itemFila{M: m})
			}
			continue
		}
		app, titulo, ok := janelaEmFoco()
		if !ok {
			continue // tela bloqueada ou sem janela: não é tempo de trabalho
		}
		am := Amostra{App: strings.ToLower(app), Titulo: corta(titulo, maxTitulo), Ativo: semEntradaHa() < ocioso}
		if am.App == "chrome.exe" {
			if r, ok := a.relatos.EmFoco(agora); ok {
				am.Perfil, am.Grupo, am.Dominio, am.Caminho = r.Perfil, r.Grupo, r.Dominio, r.Caminho
			}
		}
		if m := j.Somar(agora, am, int(passo/time.Second), e.Bandeja); m != nil {
			a.fila.Pôr(itemFila{M: m})
		}
	}
}

func (a *Agente) Laços() {
	go a.ServirLocal()
	go a.Medir()
	go func() {
		a.LerConfig()
		a.SincronizarExtensao()
		a.Atualizar()
		tEnvio := time.NewTicker(envio)
		tCfg := time.NewTicker(leituraCfg)
		tAtual := time.NewTicker(24 * time.Hour)
		for {
			select {
			case <-tEnvio.C:
				a.Enviar()
			case <-tCfg.C:
				a.LerConfig()
				a.SincronizarExtensao()
			case <-tAtual.C:
				a.Atualizar()
			}
		}
	}()
}

func main() {
	dir := pasta()
	os.MkdirAll(dir, 0o755)
	if !instanciaUnica() {
		return
	}
	lf, err := os.OpenFile(filepath.Join(dir, "agente.log"), os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0o600)
	if err == nil {
		if st, _ := lf.Stat(); st != nil && st.Size() > 5<<20 {
			lf.Truncate(0)
		}
		log.SetOutput(lf)
	}
	exe, _ := os.Executable()
	os.Remove(exe + ".velho")
	instalar(dir)

	cfg := Config{Painel: painelPadrao, Dispositivo: "notebook"}
	if err := lerJSON(filepath.Join(dir, "config.json"), &cfg); err != nil {
		gravarJSON(filepath.Join(dir, "config.json"), cfg)
	}
	a := &Agente{dir: dir, cfg: cfg, cli: &http.Client{Timeout: 60 * time.Second},
		fila: &Fila{arq: filepath.Join(dir, "fila.jsonl")}, ociosoS: 120}
	lerJSON(filepath.Join(dir, "estado.json"), &a.estado)
	log.Printf("agente %s, painel %s", versao, cfg.Painel)
	a.Laços()
	bandeja(a) // bloqueia até "Sair"
	a.Enviar()
}
