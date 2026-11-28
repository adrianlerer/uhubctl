"use strict";
const heat = {nominal:"Normal",fair:"Elevado",serious:"Serio",critical:"Crítico"};
const cards = [...document.querySelectorAll("[data-machine]")];
const connection = document.querySelector("#connection");
const feedback = document.querySelector("#feedback");
let busy = false, online = false, version = 0;
function disable() {
  for (const card of cards) for (const b of card.querySelectorAll("button")) b.disabled = busy || !online;
}
function draw(data) {
  if (data.mode !== "simulation" || data.physical_control !== false) throw Error("Modo inválido");
  connection.textContent = data.saved === null ? "M2 conectada al panel · Sin ciclo térmico reciente"
    : "Controlador M2 · Último ciclo hace " + data.age_seconds + " s";
  for (const el of cards) {
    const row = data.machines.find((m) => m.id === el.dataset.machine);
    el.hidden = data.m2_only === true && row.id === "M5";
    const t = el.querySelector(".thermal");
    t.textContent = Object.hasOwn(heat,row.state) ? heat[row.state] : "Sin datos";
    t.dataset.heat = row.state ?? "";
    el.querySelector(".decision").textContent = row.decision === "on" ? "Encender"
      : row.decision === "off" ? "Apagar" : "Sin datos";
    el.querySelector(".cpu").textContent = Number.isFinite(row.celsius)
      ? new Intl.NumberFormat("es-AR",{maximumFractionDigits:1}).format(row.celsius) + " °C" : "Sin datos";
    el.querySelector(".reason").textContent = row.reason ?? "Sin lectura térmica reciente.";
    el.querySelector(".preference").textContent = "Preferencia: " + (row.keep_on ? "priorizar encendido" : "automático");
    for (const b of el.querySelectorAll("button")) b.setAttribute("aria-pressed", String((b.dataset.keep === "true") === row.keep_on));
  }
}
async function refresh() {
  const n = ++version;
  try {
    const r = await fetch("/api/status", {cache:"no-store",signal:AbortSignal.timeout(4000)});
    if (!r.ok) throw Error("Acceso");
    const data = await r.json();
    if (n !== version) return;
    draw(data);
    online = true;
  } catch {
    if (n !== version) return;
    connection.textContent = "Panel desconectado · No se conoce el estado actual";
    online = false;
    for (const el of cards) {
      for (const sel of [".thermal",".decision",".cpu"]) el.querySelector(sel).textContent = "Sin datos";
      delete el.querySelector(".thermal").dataset.heat;
      el.querySelector(".reason").textContent = "Sin lectura térmica reciente.";
      el.querySelector(".preference").textContent = "Preferencia: sin datos";
      for (const b of el.querySelectorAll("button")) b.removeAttribute("aria-pressed");
    }
  } finally { disable(); }
}
for (const el of cards) for (const button of el.querySelectorAll("button")) {
  button.addEventListener("click", async () => {
    if (busy || !online) return;
    busy = true;
    disable();
    try {
      const r = await fetch("/api/override", {
        method:"POST",headers:{"Content-Type":"application/json"},
        body:JSON.stringify({machine:el.dataset.machine,keep_on:button.dataset.keep === "true"}),
        signal:AbortSignal.timeout(4000)
      });
      if (!r.ok || !(await r.json()).saved) throw Error("No confirmado");
      feedback.textContent = "Preferencia guardada para " + el.dataset.machine + ". No cambió ningún ventilador.";
    } catch { feedback.textContent = "No se pudo confirmar el cambio. Compruebe el estado antes de repetir."; }
    finally { busy = false; await refresh(); }
  });
}
void refresh();
setInterval(() => { if (!busy) void refresh(); }, 5000);
