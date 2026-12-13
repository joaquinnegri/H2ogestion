(() => {
  if (!window.isSecureContext) {
    console.warn("La instalación de la aplicación requiere HTTPS.");
    return;
  }

  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/service-worker.js", { scope: "/" })
      .catch(error => console.error("No se pudo registrar la aplicación instalable:", error));
  }

  let installPrompt;
  window.addEventListener("beforeinstallprompt", event => {
    event.preventDefault();
    installPrompt = event;

    const button = document.createElement("button");
    button.className = "pwa-install";
    button.type = "button";
    button.textContent = "Instalar app";
    button.addEventListener("click", async () => {
      try {
        await installPrompt.prompt();
        await installPrompt.userChoice;
      } catch (error) {
        console.error("No se pudo iniciar la instalación:", error);
      } finally {
        installPrompt = null;
        button.remove();
      }
    });
    document.body.append(button);
  });

  window.addEventListener("appinstalled", () => {
    document.querySelector(".pwa-install")?.remove();
  });
})();
