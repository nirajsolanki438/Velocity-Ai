import { contextBridge, ipcRenderer, webUtils } from 'electron';

contextBridge.exposeInMainWorld('velocityDesktop', {
  customTitlebar: true,
  pickSourceVideo: (): Promise<string[]> =>
    ipcRenderer.invoke('dialog:pick-source-video'),
  getPathForDroppedFile: (file: File): string => {
    try {
      return webUtils.getPathForFile(file);
    } catch {
      return '';
    }
  },
  pickGameplayFiles: (): Promise<string[]> =>
    ipcRenderer.invoke('dialog:pick-gameplay-files'),
  pickGameplayFolder: (): Promise<string[]> =>
    ipcRenderer.invoke('dialog:pick-gameplay-folder'),
  openExportFolder: (
    targetPath: string,
  ): Promise<{ ok: boolean; error: string | null }> =>
    ipcRenderer.invoke('shell:open-path', targetPath),
  restartEngine: (): Promise<{ alive: boolean }> =>
    ipcRenderer.invoke('engine:restart'),
  installUpdate: (): Promise<{
    ok: boolean;
    canceled: boolean;
    error: string | null;
  }> => ipcRenderer.invoke('app:install-update'),
  notifyJobDone: (title: string, body: string): Promise<boolean> =>
    ipcRenderer.invoke('notify:job-done', { title, body }),
  readClipboardText: (): Promise<string> =>
    ipcRenderer.invoke('clipboard:read-text'),
  writeClipboardText: (text: string): Promise<boolean> =>
    ipcRenderer.invoke('clipboard:write-text', text),
});
