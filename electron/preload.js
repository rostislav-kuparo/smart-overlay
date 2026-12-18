// Мост между страницей окна и главным процессом: страница не получает доступа к Node.
const { contextBridge, ipcRenderer } = require("electron");

const CHANNELS = new Set(["answer-action", "status-action", "content-height", "status-height",
  "subject-action", "subject-height", "card-action", "card-height"]);

contextBridge.exposeInMainWorld("overlay", {
  onMessage: (handler) => ipcRenderer.on("ui", (_event, message) => handler(message)),
  send: (channel, ...args) => {
    if (CHANNELS.has(channel)) ipcRenderer.send(channel, ...args);
  },
});
