const campo = document.getElementById("perfil"), estado = document.getElementById("estado");
chrome.storage.local.get(["perfil", "historicoOk", "historicoQtd"]).then(({ perfil, historicoOk, historicoQtd }) => {
  campo.value = perfil || "";
  if (historicoOk) estado.textContent = `Histórico enviado: ${historicoQtd ?? 0} visitas.`;
});
document.getElementById("salvar").addEventListener("click", async () => {
  await chrome.storage.local.set({ perfil: campo.value.trim() });
  estado.textContent = "Salvo. Versão " + chrome.runtime.getManifest().version + ".";
  estado.className = "ok";
});
