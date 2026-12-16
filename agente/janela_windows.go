//go:build windows

package main

import (
	"io"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"
	"unsafe"

	"golang.org/x/sys/windows"
	"golang.org/x/sys/windows/registry"
)

var (
	user32                  = windows.NewLazySystemDLL("user32.dll")
	kernel32                = windows.NewLazySystemDLL("kernel32.dll")
	pGetForegroundWindow    = user32.NewProc("GetForegroundWindow")
	pGetWindowTextW         = user32.NewProc("GetWindowTextW")
	pGetWindowThreadProcess = user32.NewProc("GetWindowThreadProcessId")
	pGetLastInputInfo       = user32.NewProc("GetLastInputInfo")
	pGetTickCount           = kernel32.NewProc("GetTickCount")
)

// janelaEmFoco devolve o executável e o título da janela em primeiro plano.
func janelaEmFoco() (app, titulo string, ok bool) {
	hwnd, _, _ := pGetForegroundWindow.Call()
	if hwnd == 0 {
		return "", "", false
	}
	buf := make([]uint16, 512)
	n, _, _ := pGetWindowTextW.Call(hwnd, uintptr(unsafe.Pointer(&buf[0])), uintptr(len(buf)))
	titulo = windows.UTF16ToString(buf[:n])
	var pid uint32
	pGetWindowThreadProcess.Call(hwnd, uintptr(unsafe.Pointer(&pid)))
	if pid == 0 {
		return "", titulo, false
	}
	h, err := windows.OpenProcess(windows.PROCESS_QUERY_LIMITED_INFORMATION, false, pid)
	if err != nil {
		return "?", titulo, true
	}
	defer windows.CloseHandle(h)
	nome := make([]uint16, windows.MAX_LONG_PATH)
	tam := uint32(len(nome))
	if err := windows.QueryFullProcessImageName(h, 0, &nome[0], &tam); err != nil {
		return "?", titulo, true
	}
	app = filepath.Base(windows.UTF16ToString(nome[:tam]))
	// LockApp é a tela de bloqueio: não é trabalho.
	if strings.EqualFold(app, "LockApp.exe") {
		return "", "", false
	}
	return app, titulo, true
}

type lastInputInfo struct {
	cbSize uint32
	dwTime uint32
}

// semEntradaHa diz há quanto tempo não há teclado nem mouse. Só o instante, nunca a tecla.
func semEntradaHa() time.Duration {
	li := lastInputInfo{cbSize: uint32(unsafe.Sizeof(lastInputInfo{}))}
	if r, _, _ := pGetLastInputInfo.Call(uintptr(unsafe.Pointer(&li))); r == 0 {
		return 0
	}
	agora, _, _ := pGetTickCount.Call()
	return time.Duration(uint32(agora)-li.dwTime) * time.Millisecond
}

var trava windows.Handle

func instanciaUnica() bool {
	nome, _ := windows.UTF16PtrFromString(`Local\tempo-agente`)
	h, err := windows.CreateMutex(nil, false, nome)
	if err == windows.ERROR_ALREADY_EXISTS {
		if h != 0 {
			windows.CloseHandle(h)
		}
		return false
	}
	trava = h
	return true
}

func liberarInstancia() {
	if trava != 0 {
		windows.CloseHandle(trava)
		trava = 0
	}
}

func reiniciar(exe string) {
	cmd := exec.Command(exe)
	cmd.SysProcAttr = &syscall.SysProcAttr{HideWindow: true}
	if err := cmd.Start(); err != nil {
		log.Printf("reinício: %v", err)
	}
	os.Exit(0)
}

// instalar copia o agente para %LOCALAPPDATA%\tempo e o põe para iniciar com o Windows.
// Rodar o .exe baixado uma vez basta; dali em diante ele se atualiza sozinho.
func instalar(dir string) {
	exe, err := os.Executable()
	if err != nil {
		return
	}
	destino := filepath.Join(dir, "tempo-agente.exe")
	if !strings.EqualFold(filepath.Clean(exe), filepath.Clean(destino)) {
		if err := copiar(exe, destino); err != nil {
			log.Printf("instalação: %v", err)
			return
		}
		k, _, err := registry.CreateKey(registry.CURRENT_USER, `Software\Microsoft\Windows\CurrentVersion\Run`, registry.SET_VALUE)
		if err == nil {
			k.SetStringValue("tempo-agente", `"`+destino+`"`)
			k.Close()
		}
		liberarInstancia()
		reiniciar(destino)
	}
	k, _, err := registry.CreateKey(registry.CURRENT_USER, `Software\Microsoft\Windows\CurrentVersion\Run`, registry.SET_VALUE)
	if err == nil {
		k.SetStringValue("tempo-agente", `"`+destino+`"`)
		k.Close()
	}
}

func copiar(de, para string) error {
	o, err := os.Open(de)
	if err != nil {
		return err
	}
	defer o.Close()
	d, err := os.Create(para + ".tmp")
	if err != nil {
		return err
	}
	if _, err := io.Copy(d, o); err != nil {
		d.Close()
		return err
	}
	d.Close()
	os.Remove(para + ".velho")
	os.Rename(para, para+".velho")
	return os.Rename(para+".tmp", para)
}

func abrir(endereco string) {
	exec.Command("rundll32", "url.dll,FileProtocolHandler", endereco).Start()
}
