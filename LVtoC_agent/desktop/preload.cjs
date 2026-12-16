const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('lvAgentAppearance', {
  readTheme: () => ipcRenderer.sendSync('lvagent:theme:read'),
  writeTheme: (theme) => ipcRenderer.sendSync('lvagent:theme:write', theme),
});
