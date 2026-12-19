import {
  app,
  BrowserWindow,
  clipboard,
  dialog,
  ipcMain,
  Menu,
  nativeImage,
  Notification,
  shell,
} from 'electron';
import { type ChildProcess, spawn } from 'node:child_process';
import fs from 'node:fs';
import http from 'node:http';
import os from 'node:os';
import path from 'node:path';
import started from 'electron-squirrel-startup';

const VELOCITY_ICON_DATA_URL =
  'data:image/png;base64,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';

// Handle creating/removing shortcuts on Windows when installing/uninstalling.
if (started) {
  app.quit();
}

let mainWindowRef: BrowserWindow | null = null;
let ownedBackendProcess: ChildProcess | null = null;

const isBackendAlive = (): Promise<boolean> =>
  new Promise((resolve) => {
    const req = http.get('http://127.0.0.1:8000/api/health', (res) => {
      res.resume();
      resolve(res.statusCode === 200);
    });
    req.setTimeout(1200, () => {
      req.destroy();
      resolve(false);
    });
    req.on('error', () => resolve(false));
  });

const resolveProjectRoot = (): string | null => {
  const candidates = [
    process.env.VELOCITY_ROOT,
    path.resolve(__dirname, '..', '..', '..'),
    path.resolve(__dirname, '..', '..'),
    path.resolve(process.execPath, '..', '..', '..', '..'),
    'D:\\V AI',
    'D:\\V ai',
  ].filter((p): p is string => Boolean(p));

  for (const dir of candidates) {
    if (fs.existsSync(path.join(dir, 'backend', 'main.py'))) {
      return dir;
    }
  }
  return null;
};

const resolvePythonExecutable = (): string => {
  const candidates = [
    process.env.VELOCITY_PYTHON,
    process.env.LOCALAPPDATA
      ? path.join(
          process.env.LOCALAPPDATA,
          'Programs',
          'Python',
          'Python311',
          'python.exe',
        )
      : undefined,
    'C:\\Users\\NIRAJ SOLANKI\\AppData\\Local\\Programs\\Python\\Python311\\python.exe',
  ].filter((p): p is string => Boolean(p));

  for (const exe of candidates) {
    if (fs.existsSync(exe)) {
      return exe;
    }
  }
  return 'python';
};

const resolveCompiledBackendExe = (): string | null => {
  const candidates = [
    path.join(process.resourcesPath || '', 'engine', 'velocity_engine.exe'),
    path.join(path.dirname(process.execPath), 'engine', 'velocity_engine.exe'),
    path.join(
      path.dirname(process.execPath),
      'resources',
      'engine',
      'velocity_engine.exe',
    ),
  ];
  for (const exe of candidates) {
    if (exe && fs.existsSync(exe)) {
      return exe;
    }
  }
  return null;
};

const ensureBackendRunning = async () => {
  if (ownedBackendProcess || (await isBackendAlive())) {
    return;
  }
  const compiledExe = resolveCompiledBackendExe();
  if (compiledExe) {
    ownedBackendProcess = spawn(compiledExe, [], {
      cwd: path.dirname(compiledExe),
      windowsHide: true,
      stdio: 'ignore',
    });
    ownedBackendProcess.on('exit', () => {
      ownedBackendProcess = null;
    });
    return;
  }
  const projectRoot = resolveProjectRoot();
  if (!projectRoot) {
    return;
  }
  const pythonExe = resolvePythonExecutable();
  ownedBackendProcess = spawn(
    pythonExe,
    [
      '-m',
      'uvicorn',
      'backend.main:app',
      '--host',
      '127.0.0.1',
      '--port',
      '8000',
    ],
    {
      cwd: projectRoot,
      windowsHide: true,
      stdio: 'ignore',
    },
  );
  ownedBackendProcess.on('exit', () => {
    ownedBackendProcess = null;
  });
};

const cleanupUnsavedPreviews = (): Promise<void> =>
  new Promise((resolve) => {
    const req = http.request(
      'http://127.0.0.1:8000/api/cleanup-unsaved',
      { method: 'POST', timeout: 1200 },
      (res) => {
        res.resume();
        resolve();
      },
    );
    req.on('timeout', () => {
      req.destroy();
      resolve();
    });
    req.on('error', () => resolve());
    req.end();
  });

const stopOwnedBackend = () => {
  const proc = ownedBackendProcess;
  if (!proc?.pid) return;
  ownedBackendProcess = null;
  if (process.platform === 'win32') {
    spawn('taskkill', ['/F', '/T', '/PID', String(proc.pid)], {
      windowsHide: true,
      stdio: 'ignore',
    });
  } else {
    proc.kill();
  }
};

const gotSingleInstanceLock = app.requestSingleInstanceLock();
if (!gotSingleInstanceLock) {
  app.quit();
} else {
  app.on('second-instance', () => {
    void ensureBackendRunning();
    if (mainWindowRef) {
      if (mainWindowRef.isMinimized()) mainWindowRef.restore();
      mainWindowRef.focus();
    }
  });
}

const createWindow = () => {
  Menu.setApplicationMenu(null);
  const appIcon = nativeImage.createFromDataURL(VELOCITY_ICON_DATA_URL);

  // Create the browser window styled as a full-screen Discord/Spotify desktop app.
  const mainWindow = new BrowserWindow({
    width: 1440,
    height: 900,
    minWidth: 1024,
    minHeight: 700,
    show: false,
    title: 'VELOCITY AI — Stream Clipping Studio',
    icon: appIcon,
    backgroundColor: '#090c14',
    autoHideMenuBar: true,
    titleBarStyle: 'hidden',
    titleBarOverlay: {
      color: '#090c14',
      symbolColor: '#cbd5e1',
      height: 36,
    },
    webPreferences: {
      preload: path.join(__dirname, 'preload.cjs'),
    },
  });

  mainWindowRef = mainWindow;
  mainWindow.on('closed', () => {
    if (mainWindowRef === mainWindow) mainWindowRef = null;
  });

  mainWindow.once('ready-to-show', () => {
    mainWindow.maximize();
    mainWindow.show();
    mainWindow.focus();
  });

  mainWindow.webContents.on('before-input-event', (event, input) => {
    if (
      input.type === 'keyDown' &&
      (input.key === 'F12' ||
        (input.control && input.shift && input.key.toUpperCase() === 'I'))
    ) {
      mainWindow.webContents.toggleDevTools();
      event.preventDefault();
    }
  });

  // and load the index.html of the app.
  if (MAIN_WINDOW_VITE_DEV_SERVER_URL) {
    mainWindow.loadURL(MAIN_WINDOW_VITE_DEV_SERVER_URL);
  } else {
    mainWindow.loadFile(
      path.join(__dirname, `../renderer/${MAIN_WINDOW_VITE_NAME}/index.html`),
    );
  }
};

// This method will be called when Electron has finished
// initialization and is ready to create browser windows.
// Some APIs can only be used after this event occurs.
app.whenReady().then(() => {
  ipcMain.handle('dialog:pick-source-video', async () => {
    const win = BrowserWindow.getFocusedWindow() ?? undefined;
    const result = await dialog.showOpenDialog(win as BrowserWindow, {
      title: 'Select Up to 20 Stream Recordings',
      properties: ['openFile', 'multiSelections'],
      filters: [
        {
          name: 'Videos',
          extensions: ['mp4', 'mkv', 'mov', 'webm', 'flv', 'avi'],
        },
        { name: 'All Files', extensions: ['*'] },
      ],
    });
    return result.canceled ? [] : result.filePaths.slice(0, 20);
  });

  ipcMain.handle('dialog:pick-gameplay-files', async () => {
    const win = BrowserWindow.getFocusedWindow() ?? undefined;
    const result = await dialog.showOpenDialog(win as BrowserWindow, {
      title: 'Select Gameplay Video(s)',
      properties: ['openFile', 'multiSelections'],
      filters: [
        { name: 'Videos', extensions: ['mp4', 'mkv', 'mov', 'webm', 'avi'] },
        { name: 'All Files', extensions: ['*'] },
      ],
    });
    return result.canceled ? [] : result.filePaths;
  });

  ipcMain.handle('dialog:pick-gameplay-folder', async () => {
    const win = BrowserWindow.getFocusedWindow() ?? undefined;
    const result = await dialog.showOpenDialog(win as BrowserWindow, {
      title: 'Select Gameplay Footage Folder',
      properties: ['openDirectory'],
    });
    return result.canceled ? [] : result.filePaths;
  });

  ipcMain.handle('shell:open-path', async (_event, targetPath: string) => {
    const cleaned = (targetPath || '').trim() || 'D:\\V AI\\backend\\output';
    try {
      if (!fs.existsSync(cleaned)) {
        fs.mkdirSync(cleaned, { recursive: true });
      }
      const err = await shell.openPath(cleaned);
      return { ok: !err, error: err || null };
    } catch (error) {
      return {
        ok: false,
        error: error instanceof Error ? error.message : String(error),
      };
    }
  });

  ipcMain.handle('engine:restart', async () => {
    stopOwnedBackend();
    await ensureBackendRunning();
    for (let i = 0; i < 12; i++) {
      if (await isBackendAlive()) {
        return { alive: true };
      }
      await new Promise((resolve) => setTimeout(resolve, 250));
    }
    return { alive: await isBackendAlive() };
  });

  ipcMain.handle('app:install-update', async () => {
    const win = BrowserWindow.getFocusedWindow() ?? undefined;
    const result = await dialog.showOpenDialog(win as BrowserWindow, {
      title: 'Select VELOCITY AI Update File (.exe or .zip)',
      properties: ['openFile'],
      filters: [
        { name: 'Update Package (.exe, .zip)', extensions: ['exe', 'zip'] },
        { name: 'All Files', extensions: ['*'] },
      ],
    });
    if (result.canceled || result.filePaths.length === 0) {
      return { ok: false, canceled: true, error: null };
    }

    const pickedPath = result.filePaths[0];
    const ext = path.extname(pickedPath).toLowerCase();
    if (ext !== '.exe' && ext !== '.zip') {
      return {
        ok: false,
        canceled: false,
        error: 'Please select a .exe installer or .zip update file.',
      };
    }

    const exeDir = path.dirname(process.execPath);
    const isPackagedExe =
      path.basename(process.execPath).toLowerCase() === 'velocity ai.exe' &&
      fs.existsSync(path.join(exeDir, 'VELOCITY AI.exe'));
    const psEscape = (val: string) => val.replace(/'/g, "''");
    const stamp = `${Date.now()}_${Math.random().toString(36).slice(2, 8)}`;
    const psPath = path.join(os.tmpdir(), `velocity_update_${stamp}.ps1`);
    const extractDir = path.join(os.tmpdir(), `velocity_update_ext_${stamp}`);

    const psLines = [
      `$ErrorActionPreference = 'Stop'`,
      `$updateFile = '${psEscape(pickedPath)}'`,
      `$appDir = '${psEscape(isPackagedExe ? exeDir : '')}'`,
      `$extractDir = '${psEscape(extractDir)}'`,
      `Start-Sleep -Milliseconds 1400`,
      `Get-Process -Name 'velocity_engine' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue`,
      `Get-Process -Name 'VELOCITY AI' -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue`,
      `Start-Sleep -Milliseconds 500`,
      `try {`,
      `  if ($updateFile.ToLower().EndsWith('.exe')) {`,
      `    Start-Process -FilePath $updateFile`,
      `  } else {`,
      `    Add-Type -AssemblyName System.IO.Compression.FileSystem`,
      `    New-Item -ItemType Directory -Force -Path $extractDir | Out-Null`,
      `    $normRoot = ([System.IO.Path]::GetFullPath($extractDir)).TrimEnd('\\') + '\\'`,
      `    $zip = [System.IO.Compression.ZipFile]::OpenRead($updateFile)`,
      `    try {`,
      `      foreach ($entry in $zip.Entries) {`,
      `        $destFull = [System.IO.Path]::GetFullPath((Join-Path $extractDir $entry.FullName))`,
      `        if (-not $destFull.StartsWith($normRoot, [System.StringComparison]::OrdinalIgnoreCase)) {`,
      `          throw "Unsafe path inside zip: $($entry.FullName)"`,
      `        }`,
      `      }`,
      `    } finally { $zip.Dispose() }`,
      `    Expand-Archive -LiteralPath $updateFile -DestinationPath $extractDir -Force`,
      `    $setupExe = Get-ChildItem -Path $extractDir -Filter '*.exe' -Recurse | Where-Object { $_.Name -match 'setup' -or ($_.Name -ne 'VELOCITY AI.exe' -and $_.Name -ne 'velocity_engine.exe') } | Select-Object -First 1`,
      `    if ($setupExe) {`,
      `      Start-Process -FilePath $setupExe.FullName -Wait`,
      `    } else {`,
      `      $appExe = Get-ChildItem -Path $extractDir -Filter 'VELOCITY AI.exe' -Recurse | Select-Object -First 1`,
      `      $engExe = Get-ChildItem -Path $extractDir -Filter 'velocity_engine.exe' -Recurse | Select-Object -First 1`,
      `      $srcRoot = $null`,
      `      if ($appExe) { $srcRoot = $appExe.DirectoryName }`,
      `      elseif ($engExe -and $engExe.Directory.Name -eq 'engine' -and $engExe.Directory.Parent.Name -eq 'resources') { $srcRoot = $engExe.Directory.Parent.Parent.FullName }`,
      `      elseif (Test-Path (Join-Path $extractDir 'resources')) { $srcRoot = $extractDir }`,
      `      if (-not $appDir) {`,
      `        Add-Type -AssemblyName PresentationFramework`,
      `        [System.Windows.MessageBox]::Show('To update your dev copy, please run VELOCITY_AI_Setup.exe instead.', 'VELOCITY AI Update') | Out-Null`,
      `      } elseif ($srcRoot) {`,
      `        Copy-Item -Path (Join-Path $srcRoot '*') -Destination $appDir -Recurse -Force`,
      `        $targetExe = Join-Path $appDir 'VELOCITY AI.exe'`,
      `        if (Test-Path $targetExe) { Start-Process -FilePath $targetExe }`,
      `      } elseif ($engExe) {`,
      `        $engTarget = Join-Path $appDir 'resources\\engine'`,
      `        New-Item -ItemType Directory -Force -Path $engTarget | Out-Null`,
      `        Copy-Item -Path (Join-Path $engExe.DirectoryName '*') -Destination $engTarget -Recurse -Force`,
      `        $targetExe = Join-Path $appDir 'VELOCITY AI.exe'`,
      `        if (Test-Path $targetExe) { Start-Process -FilePath $targetExe }`,
      `      } else {`,
      `        Add-Type -AssemblyName PresentationFramework`,
      `        [System.Windows.MessageBox]::Show('No VELOCITY AI setup or app files were found inside the selected .zip file.', 'VELOCITY AI Update') | Out-Null`,
      `      }`,
      `    }`,
      `  }`,
      `} catch {`,
      `  Add-Type -AssemblyName PresentationFramework`,
      `  [System.Windows.MessageBox]::Show("Update failed: $($_.Exception.Message)", 'VELOCITY AI Update') | Out-Null`,
      `} finally {`,
      `  Remove-Item -LiteralPath $extractDir -Recurse -Force -ErrorAction SilentlyContinue`,
      `  Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue`,
      `}`,
    ];

    fs.writeFileSync(psPath, psLines.join('\r\n'), 'utf-8');
    const updater = spawn(
      'powershell.exe',
      [
        '-NoProfile',
        '-ExecutionPolicy',
        'Bypass',
        '-WindowStyle',
        'Hidden',
        '-File',
        psPath,
      ],
      { detached: true, windowsHide: true, stdio: 'ignore' },
    );
    updater.unref();

    stopOwnedBackend();
    setTimeout(() => {
      app.quit();
    }, 250);
    return { ok: true, canceled: false, error: null };
  });

  ipcMain.handle(
    'notify:job-done',
    (_event, payload: { title: string; body: string }) => {
      if (!Notification.isSupported()) return false;
      const appIcon = nativeImage.createFromDataURL(VELOCITY_ICON_DATA_URL);
      const n = new Notification({
        title: payload.title || 'VELOCITY AI',
        body: payload.body || 'Clip processing finished.',
        icon: appIcon,
      });
      n.on('click', () => {
        if (mainWindowRef) {
          if (mainWindowRef.isMinimized()) mainWindowRef.restore();
          mainWindowRef.focus();
        }
      });
      n.show();
      return true;
    },
  );

  ipcMain.handle('clipboard:read-text', () => {
    try {
      return clipboard.readText() || '';
    } catch {
      return '';
    }
  });

  ipcMain.handle('clipboard:write-text', (_event, text: string) => {
    try {
      clipboard.writeText(typeof text === 'string' ? text : '');
      return true;
    } catch {
      return false;
    }
  });

  void ensureBackendRunning();
  createWindow();

  // On OS X it's common to re-create a window in the app when the
  // dock icon is clicked and there are no other windows open.
  app.on('activate', () => {
    if (BrowserWindow.getAllWindows().length === 0) {
      createWindow();
    }
  });
});

let cleanupOnQuitStarted = false;

app.on('before-quit', (event) => {
  if (cleanupOnQuitStarted) return;
  cleanupOnQuitStarted = true;
  event.preventDefault();
  void cleanupUnsavedPreviews().finally(() => {
    stopOwnedBackend();
    app.quit();
  });
});

app.on('will-quit', () => {
  stopOwnedBackend();
});

// Quit when all windows are closed, except on macOS. There, it's common
// for applications and their menu bar to stay active until the user quits
// explicitly with Cmd + Q.
app.on('window-all-closed', () => {
  if (process.platform !== 'darwin') {
    app.quit();
  }
});

// In this file you can include the rest of your app's specific main process
// code. You can also put them in separate files and import them here.
