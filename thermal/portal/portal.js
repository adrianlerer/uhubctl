"use strict";
document.querySelector("#connect").addEventListener("submit", (e) => {
  e.preventDefault();
  const value = document.querySelector("#panel-url").value.trim().toLowerCase();
  const status = document.querySelector("#result");
  if (!/^https:\/\/[a-z0-9]([a-z0-9-]*[a-z0-9])?\.[a-z0-9]([a-z0-9-]*[a-z0-9])?\.ts\.net\/?$/.test(value)) {
    status.textContent = "Ingrese la dirección HTTPS de Tailscale Serve, sin ruta ni credenciales.";
    return;
  }
  window.location.assign(value);
});
