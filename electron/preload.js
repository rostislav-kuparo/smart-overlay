// Мост между страницей окна и главным процессом: страница не получает доступа к Node.
const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("overlay", {
  onMessage: (handler) => ipcRenderer.on("answer", (_event, message) => handler(message)),
  contentHeight: (height) => ipcRenderer.send("content-height", height),
  action: (name, payload) => ipcRenderer.send("action", name, payload),
});
