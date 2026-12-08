// The SideViewer page (sideviewer.html) talks to main.cjs only through this.
const { contextBridge, ipcRenderer } = require("electron");

contextBridge.exposeInMainWorld("tb", {
  ready: () => ipcRenderer.send("host", { cmd: "ready" }),
  save: (state) => ipcRenderer.send("host", { cmd: "save", state }),
  report: (info) => ipcRenderer.send("host", { cmd: "report", info }),
  mode: (guest, mobile) => ipcRenderer.send("host", { cmd: "mode", guest, mobile }),
  permission: (id, allow) => ipcRenderer.send("host", { cmd: "permission", id, allow }),
  onInit: (fn) => ipcRenderer.on("init", (_e, init) => fn(init)),
  onCmd: (fn) => ipcRenderer.on("cmd", (_e, c) => fn(c)),
});
