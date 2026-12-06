/// <reference types="@electron-forge/plugin-vite/forge-vite-env" />
declare module '*.css';

interface VelocityDesktopBridge {
  customTitlebar?: boolean;
  pickSourceVideo: () => Promise<string | null>;
  getPathForDroppedFile: (file: File) => string;
  pickGameplayFiles: () => Promise<string[]>;
  pickGameplayFolder: () => Promise<string[]>;
  openExportFolder: (
    targetPath: string,
  ) => Promise<{ ok: boolean; error: string | null }>;
  restartEngine: () => Promise<{ alive: boolean }>;
  notifyJobDone: (title: string, body: string) => Promise<boolean>;
}

interface Window {
  velocityDesktop?: VelocityDesktopBridge;
}
