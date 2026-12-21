// Start screen of the desktop app: ask for the server, or offer to work without one.
// Talks to Rust through four commands: boot, connect, use_local, back.
"use strict";

const FR = {
  "Connecting…": "Connexion…",
  "Connect to Carnet": "Se connecter à Carnet",
  "Enter the address of your Carnet server, as you open it in your browser.":
    "Saisissez l'adresse de votre serveur Carnet, telle que vous l'ouvrez dans le navigateur.",
  "Server address": "Adresse du serveur",
  "Cancel": "Annuler",
  "Connect": "Se connecter",
  "Or work with your .carnet files alone: AI, grammar and sharing need a server.":
    "Ou travaillez avec vos fichiers .carnet seuls : l'IA, la grammaire et le partage demandent un serveur.",
  "Use without a server": "Utiliser sans serveur",
  "Tip: press Ctrl+, in Carnet to come back here.": "Astuce : dans Carnet, Ctrl+, ramène à cet écran.",
  "Enter an address.": "Saisissez une adresse.",
  "This address is not valid.": "Cette adresse n'est pas valide.",
  "Only http:// and https:// addresses work.": "Seules les adresses http:// et https:// fonctionnent.",
  "No answer from this server. Check the address and that you are on the right network.":
    "Aucune réponse de ce serveur. Vérifiez l'adresse et que vous êtes sur le bon réseau.",
  "The server took too long to answer.": "Le serveur a mis trop de temps à répondre.",
  "This name can't be found. Check the address.": "Ce nom est introuvable. Vérifiez l'adresse.",
  "Secure connection failed (certificate). Try http:// for a server on your local network.":
    "La connexion sécurisée a échoué (certificat). Essayez http:// pour un serveur du réseau local.",
  "A server answers, but it is not Carnet. Check the port and the path (e.g. /notes).":
    "Un serveur répond, mais ce n'est pas Carnet. Vérifiez le port et le chemin (ex. /notes).",
  "The setting could not be saved.": "Le réglage n'a pas pu être enregistré.",
};
const fr = /^fr\b/i.test(navigator.language || "");
const t = (s, vars) => {
  let out = (fr && FR[s]) || s;
  for (const [k, v] of Object.entries(vars || {})) out = out.replace(`{${k}}`, v);
  return out;
};

const ERRORS = {
  empty: "Enter an address.",
  invalid: "This address is not valid.",
  scheme: "Only http:// and https:// addresses work.",
  unreachable: "No answer from this server. Check the address and that you are on the right network.",
  timeout: "The server took too long to answer.",
  dns: "This name can't be found. Check the address.",
  tls: "Secure connection failed (certificate). Try http:// for a server on your local network.",
  not_carnet: "A server answers, but it is not Carnet. Check the port and the path (e.g. /notes).",
  save_failed: "The setting could not be saved.",
  no_config_dir: "The setting could not be saved.",
};
const explain = (code) => t(ERRORS[code] || ERRORS.unreachable);

const invoke = (cmd, args) => window.__TAURI__.core.invoke(cmd, args);
const $ = (sel) => document.querySelector(sel);

document.documentElement.lang = fr ? "fr" : "en";
for (const el of document.querySelectorAll("[data-t]")) el.textContent = t(el.dataset.t);

function show(name, data = {}) {
  for (const s of document.querySelectorAll("[data-screen]")) s.hidden = s.dataset.screen !== name;
  for (const el of document.querySelectorAll(`[data-screen="${name}"] [data-field="server"]`)) el.textContent = data.server || "";
  if (name === "setup") {
    const input = $("#address");
    if (data.server && !input.value) input.value = data.server;
    $("#cancel").hidden = !data.back;
    setError("");
    requestAnimationFrame(() => { input.focus(); input.select(); });
  }
}

function setError(msg) {
  const err = $("#error");
  err.textContent = msg;
  err.hidden = !msg;
  $("#address").setAttribute("aria-invalid", msg ? "true" : "false");
}

function busy(button, on) {
  button.setAttribute("aria-busy", on ? "true" : "false");
  button.disabled = on;
}

function render(screen) {
  if (screen.state === "opening") show("loading", screen);
  else show(screen.state, screen);
}

async function start() {
  const settings = location.hash === "#settings";
  history.replaceState(null, "", location.pathname);
  render(await invoke("boot", { settings }));
}

$("#connect").addEventListener("submit", async (e) => {
  e.preventDefault();
  const button = $("#submit");
  setError("");
  busy(button, true);
  try {
    render(await invoke("connect", { address: $("#address").value }));
  } catch (code) {
    setError(explain(String(code)));
    $("#address").focus();
  } finally {
    busy(button, false);
  }
});
$("#address").addEventListener("input", () => setError(""));
$("#local-only").addEventListener("click", async (e) => {
  const button = e.currentTarget;
  busy(button, true);
  try {
    render(await invoke("use_local"));
  } catch (code) {
    setError(explain(String(code)));
    busy(button, false);
  }
});
$("#cancel").addEventListener("click", () => invoke("back"));
addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !$("#cancel").hidden && !$('[data-screen="setup"]').hidden) invoke("back");
});
// No browser context menu on the start screen, except in the text field.
addEventListener("contextmenu", (e) => { if (e.target.tagName !== "INPUT") e.preventDefault(); });

start();
