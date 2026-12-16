// Extensão do Tempo. Uma cópia instalada em cada perfil do Chrome, com um rótulo dado na
// página de opções (o rótulo fica no próprio perfil, nunca no código). Todos os perfis
// dividem o processo chrome.exe; só daqui dá para saber qual perfil está em foco.
//
// Manda ao agente local só o domínio e o começo do caminho (/mail/u/1), nunca a URL inteira.
const AGENTE = "http://127.0.0.1:47600";
const DIAS_HISTORICO = 120;

async function rotulo() {
  const { perfil } = await chrome.storage.local.get("perfil");
  return (perfil || "").trim();
}

function partes(url) {
  try {
    const u = new URL(url);
    if (!/^https?:$/.test(u.protocol)) return { dominio: u.protocol.replace(":", ""), caminho: "" };
    const segs = u.pathname.split("/").filter(Boolean).slice(0, 3).map(s => s.slice(0, 24));
    return { dominio: u.hostname, caminho: segs.length ? "/" + segs.join("/") : "" };
  } catch { return { dominio: "", caminho: "" }; }
}

async function relatar() {
  const perfil = await rotulo();
  if (!perfil) return;
  let foco = false, dominio = "", caminho = "", grupo = "";
  try {
    const janela = await chrome.windows.getLastFocused();
    foco = !!janela.focused;
    const [aba] = await chrome.tabs.query({ active: true, windowId: janela.id });
    if (aba?.url) ({ dominio, caminho } = partes(aba.url));
    // Grupo de abas: o nome dado ao grupo diz o projeto, mesmo num perfil misto.
    if (aba && aba.groupId >= 0) grupo = ((await chrome.tabGroups.get(aba.groupId)).title || "").slice(0, 60);
  } catch {}
  try {
    await fetch(`${AGENTE}/relato`, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ perfil, grupo, dominio, caminho, foco }) });
  } catch {} // agente fora do ar: nada a fazer, o próximo relato tenta de novo
}

// Histórico do perfil, uma vez: domínio e horário de cada visita dos últimos meses. É a base
// da estimativa dos dias em que o agente ainda não existia.
async function historico() {
  const perfil = await rotulo();
  const { historicoOk } = await chrome.storage.local.get("historicoOk");
  if (!perfil || historicoOk === perfil) return;
  const { historicoTentativa = 0 } = await chrome.storage.local.get("historicoTentativa");
  if (Date.now() - historicoTentativa < 10 * 60000) return; // agente fora: tenta de novo em 10 min
  await chrome.storage.local.set({ historicoTentativa: Date.now() });
  const desde = Date.now() - DIAS_HISTORICO * 86400000;
  const itens = await chrome.history.search({ text: "", startTime: desde, maxResults: 100000 });
  const visitas = [];
  for (const it of itens) {
    const { dominio } = partes(it.url);
    if (!dominio || dominio === "chrome" || dominio === "chrome-extension") continue;
    const vs = await chrome.history.getVisits({ url: it.url });
    for (const v of vs) {
      if (v.visitTime < desde) continue;
      visitas.push({ chave: `${perfil}:${v.visitId}`, ts: Math.floor(v.visitTime / 1000), perfil, dominio });
    }
  }
  for (let i = 0; i < visitas.length; i += 2000) {
    const r = await fetch(`${AGENTE}/historico`, { method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(visitas.slice(i, i + 2000)) });
    if (!r.ok) throw new Error(`agente respondeu ${r.status}`);
  }
  await chrome.storage.local.set({ historicoOk: perfil, historicoQtd: visitas.length });
}

// O agente mantém a pasta da extensão igual à publicada no painel. Versão nova na pasta:
// recarrega, e o Chrome lê os arquivos novos.
async function conferirVersao() {
  try {
    const r = await fetch(`${AGENTE}/extensao/versao`);
    const { versao } = await r.json();
    if (versao && versao !== chrome.runtime.getManifest().version) chrome.runtime.reload();
  } catch {}
}

chrome.runtime.onInstalled.addListener(async ({ reason }) => {
  chrome.alarms.create("tempo", { periodInMinutes: 0.5 });
  if (reason === "install" && !(await rotulo())) chrome.runtime.openOptionsPage();
});
chrome.runtime.onStartup.addListener(() => chrome.alarms.create("tempo", { periodInMinutes: 0.5 }));
chrome.alarms.onAlarm.addListener(async () => {
  await relatar();
  await conferirVersao();
  historico().catch(() => {});
});
chrome.tabs.onActivated.addListener(relatar);
chrome.tabs.onUpdated.addListener((_, mud) => { if (mud.url || mud.status === "complete") relatar(); });
chrome.windows.onFocusChanged.addListener(relatar);
chrome.tabGroups.onUpdated.addListener(relatar);
chrome.storage.onChanged.addListener(m => { if (m.perfil) { relatar(); historico().catch(() => {}); } });
