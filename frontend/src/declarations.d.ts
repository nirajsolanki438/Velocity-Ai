/// <reference types="@electron-forge/plugin-vite/forge-vite-env" />
declare module '*.css';

interface VelocityDesktopBridge {
  customTitlebar?: boolean;
  pickSourceVideo: () => Promise<string[]>;
  getPathForDroppedFile: (file: File) => string;
  pickGameplayFiles: () => Promise<string[]>;
  pickGameplayFolder: () => Promise<string[]>;
  openExportFolder: (
    targetPath: string,
  ) => Promise<{ ok: boolean; error: string | null }>;
  restartEngine: () => Promise<{ alive: boolean }>;
  installUpdate: () => Promise<{
    ok: boolean;
    canceled: boolean;
    error: string | null;
  }>;
  notifyJobDone: (title: string, body: string) => Promise<boolean>;
  readClipboardText?: () => Promise<string>;
  writeClipboardText?: (text: string) => Promise<boolean>;
}

interface Window {
  velocityDesktop?: VelocityDesktopBridge;
}
