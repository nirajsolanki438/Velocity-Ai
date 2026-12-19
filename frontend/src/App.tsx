import { useState, useCallback, useRef, useEffect } from 'react';
import './index.css';

const API = 'http://127.0.0.1:8000';

interface Moment {
  id: string;
  start_time: number;
  end_time: number;
  score: number;
  category: string;
  description: string;
  transcript_segment: string;
  hook_text?: string | null;
}

interface ReviewMomentItem extends Moment {
  selected: boolean;
}

interface ActivityLogEntry {
  ts?: string;
  step?: string;
  message?: string;
}

interface JobTelemetry {
  step?: string;
  phase?: string;
  detail?: string;
  speed_bps?: number;
  downloaded_bytes?: number;
  total_bytes?: number;
  dl_eta_sec?: number;
  fragment_index?: number;
  fragment_count?: number;
  sections_done?: number;
  sections_total?: number;
  active_downloads?: number;
  whisper_model?: string;
  segments_found?: number;
  clips_done?: number;
  clips_total?: number;
  clips_count?: number;
  batch_video_index?: number;
  batch_video_total?: number;
  avg_clip_sec?: number;
  failed_count?: number;
  layout?: string;
  resolution?: string;
  quality?: string;
  encoder?: string;
  facecam_locked?: boolean;
  activity_log?: ActivityLogEntry[];
}

interface ClipJob {
  id: string;
  status: string;
  progress: number;
  current_step: string;
  moments: Moment[];
  clips: string[];
  failed_clip_indices?: number[];
  error: string | null;
  video_duration: number | null;
  source_video_path?: string;
  created_at?: string;
  updated_at?: string;
  message?: string | null;
  telemetry?: JobTelemetry | null;
  input?: {
    extra_file_paths?: string[];
    clip_config?: {
      enable_hook_banner?: boolean;
      target_count?: number;
    };
  };
}

interface EtaSample {
  runStartMs: number;
  lastProgress: number;
  lastUpdateMs: number;
  renderStartMs: number | null;
  renderStartPct: number | null;
  smoothedRate: number | null;
  finishedAtMs: number | null;
}

const formatDurationCompact = (totalSec: number) => {
  const sec = Math.max(0, Math.round(totalSec));
  if (sec < 60) return `${sec}s`;
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  if (h > 0) return `${h}h ${m}m`;
  return s > 0 ? `${m}m ${s}s` : `${m}m`;
};

interface GameplayPoolItem {
  name: string;
  path: string;
  size_bytes: number;
}

interface LocalVideoItem {
  id: string;
  name: string;
  path?: string;
  file?: File;
  size?: number;
}

const MAX_LOCAL_VIDEOS = 20;

interface AuthStatus {
  checked: boolean;
  authenticated: boolean;
  allowed: boolean;
  user_id?: string | null;
  email?: string | null;
  role?: string | null;
  expires_at?: string | null;
  device_id?: string | null;
  offline?: boolean;
  error?: string | null;
}

interface AdminUserRow {
  id: string;
  email: string;
  role: string;
  is_active: boolean;
  max_devices: number;
  device_ids: string[];
  expires_at?: string | null;
  last_seen_at?: string | null;
  created_at?: string | null;
}

const PREFS_STORAGE_KEY = 'velocity_studio_prefs_v2';

const KICK_STREAMER_LAYERS = [
  { value: 'lospollostv', label: 'LosPollosTV' },
  { value: 'cuffem', label: 'Cuffem' },
  { value: 'n3on', label: 'N3on' },
  { value: 'adinross', label: 'AdinRoss' },
] as const;

const inferKickOverlayFromUrl = (rawUrl: string): string => {
  const lower = rawUrl.trim().toLowerCase();
  if (!lower.includes('kick.com')) return '';
  const match = lower.match(/kick\.com\/([a-z0-9_-]+)/);
  const slug = match?.[1] || '';
  if (slug === 'lospollostv' || slug === 'lospollos') return 'lospollostv';
  if (slug === 'cuffem') return 'cuffem';
  if (slug === 'n3on' || slug === 'neon') return 'n3on';
  if (slug === 'adinross' || slug === 'adin') return 'adinross';
  return '';
};

const loadSavedPrefs = (): Record<string, any> => {
  try {
    const raw = window.localStorage.getItem(PREFS_STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch {
    return {};
  }
};

const formatHmsClock = (totalSec: number): string => {
  const sec = Math.max(0, Math.floor(totalSec));
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  return `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
};

const looksLikeClipMomentsReply = (
  raw: string,
  transcriptPrompt?: string,
): boolean => {
  const text = (raw || '').trim();
  if (!text || text.length < 18) return false;
  if (transcriptPrompt && text === transcriptPrompt.trim()) return false;
  // Never misclassify the copied transcript instructions block itself
  if (
    /Instructions for AI:/i.test(text) &&
    /Timestamp:\s*MM:SS\s*-\s*MM:SS/i.test(text)
  ) {
    return false;
  }
  const hasRealTimestamp =
    /(?:Timestamp|Time)\s*:\s*(?:\d{1,2}:)?\d{1,2}:\d{2}\s*(?:-|–|—|to)\s*(?:\d{1,2}:)?\d{1,2}:\d{2}/i.test(
      text,
    );
  const hasVideoHeaderOrCaption =
    /(?:^|\n)\s*VIDEO\s*\d+/i.test(text) ||
    /(?:^|\n)\s*Caption\s*:/i.test(text);
  return hasRealTimestamp && hasVideoHeaderOrCaption;
};

const readClipboardSafe = async (): Promise<string> => {
  try {
    if (window.velocityDesktop?.readClipboardText) {
      return (await window.velocityDesktop.readClipboardText()) || '';
    }
    if (navigator.clipboard?.readText && document.hasFocus()) {
      return (await navigator.clipboard.readText()) || '';
    }
  } catch {
    // Clipboard unavailable or permission declined.
  }
  return '';
};

const writeClipboardSafe = async (text: string): Promise<boolean> => {
  try {
    if (window.velocityDesktop?.writeClipboardText) {
      return await window.velocityDesktop.writeClipboardText(text);
    }
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // Ignore clipboard write failure.
  }
  return false;
};

const splitHmsParts = (totalSec: number | null) => {
  if (totalSec === null || totalSec < 0) {
    return {
      h: null as number | null,
      m: null as number | null,
      s: null as number | null,
    };
  }
  const sec = Math.floor(totalSec);
  return {
    h: Math.floor(sec / 3600),
    m: Math.floor((sec % 3600) / 60),
    s: sec % 60,
  };
};

const SECTION_PRESETS = [
  { label: '0–30m', start: 0, end: 1800 },
  { label: '30m–1h', start: 1800, end: 3600 },
  { label: '1h–1h30', start: 3600, end: 5400 },
  { label: '1h30–2h', start: 5400, end: 7200 },
] as const;

const HOURS_OPTIONS = Array.from({ length: 13 }, (_, i) => i);
const MINUTE_SECOND_OPTIONS = Array.from({ length: 60 }, (_, i) => i);

const SUBTITLE_GLOW_SWATCHES = [
  { label: 'Gold', hex: '#FACC15' },
  { label: 'Cyan', hex: '#22D3EE' },
  { label: 'Green', hex: '#4ADE80' },
  { label: 'Pink', hex: '#F472B6' },
  { label: 'White', hex: '#FFFFFF' },
];

const TERMINAL_STATUSES = new Set([
  'completed',
  'partially_completed',
  'cancelled',
  'failed',
  'interrupted',
]);

const SSE_SETTLE_STATUSES = new Set([
  ...TERMINAL_STATUSES,
  'awaiting_review',
  'awaiting_transcript',
]);

export default function App() {
  const initialPrefs = useRef<Record<string, any> | null>(null);
  if (initialPrefs.current === null) {
    initialPrefs.current = loadSavedPrefs();
  }
  const p0 = initialPrefs.current;

  const [sourceType, setSourceType] = useState<'local' | 'url'>('local');
  const [localVideos, setLocalVideos] = useState<LocalVideoItem[]>([]);
  const [url, setUrl] = useState('');
  const [clipRangeStartSec, setClipRangeStartSec] = useState<number | null>(
    null,
  );
  const [clipRangeEndSec, setClipRangeEndSec] = useState<number | null>(null);
  const [minDuration, setMinDuration] = useState<number>(p0.minDuration ?? 15);
  const [maxDuration, setMaxDuration] = useState<number>(p0.maxDuration ?? 45);
  const [targetCount, setTargetCount] = useState<number>(p0.targetCount ?? 10);
  const [enableEmojis, setEnableEmojis] = useState<boolean>(
    p0.enableEmojis ?? true,
  );
  const [enableHookBanner, setEnableHookBanner] = useState<boolean>(
    p0.enableHookBanner ?? true,
  );
  const [enableFacecam, setEnableFacecam] = useState<boolean>(
    p0.enableFacecam ?? true,
  );
  const [censorProfanity, setCensorProfanity] = useState<boolean>(
    p0.censorProfanity ?? false,
  );
  const [normalizeAudio, setNormalizeAudio] = useState<boolean>(
    p0.normalizeAudio ?? true,
  );
  const [colorPop, setColorPop] = useState<boolean>(p0.colorPop ?? false);
  const [renderQuality, setRenderQuality] = useState<'fast' | 'high'>(
    p0.renderQuality === 'high' ? 'high' : 'fast',
  );
  const [ollamaModel, setOllamaModel] = useState<string>(
    p0.ollamaModel ?? 'qwen2.5:7b',
  );
  const [availableModels, setAvailableModels] = useState<string[]>([
    'qwen2.5:7b',
    'gemma3:4b',
    'gemma2:9b',
  ]);
  const [topicFocus, setTopicFocus] = useState<string>(p0.topicFocus ?? '');
  const [creatorHints, setCreatorHints] = useState<string>(
    p0.creatorHints ?? '',
  );
  const [reviewBeforeRender, setReviewBeforeRender] = useState<boolean>(
    p0.reviewBeforeRender ?? false,
  );
  const [transcribeFirstMode, setTranscribeFirstMode] = useState<boolean>(
    p0.transcribeFirstMode ?? true,
  );
  const [autoClipboardSync, setAutoClipboardSync] = useState<boolean>(
    p0.autoClipboardSync ?? true,
  );
  const [autoClipboardNotice, setAutoClipboardNotice] = useState<string | null>(
    null,
  );
  const [transcriptText, setTranscriptText] = useState<string>('');
  const [transcriptCount, setTranscriptCount] = useState<number>(0);
  const [transcriptTargetCount, setTranscriptTargetCount] =
    useState<number>(targetCount);
  const [transcriptCopied, setTranscriptCopied] = useState<boolean>(false);
  const [txtMomentsInput, setTxtMomentsInput] = useState<string>('');
  const [txtParseErrors, setTxtParseErrors] = useState<string[]>([]);
  const [parsingTxt, setParsingTxt] = useState<boolean>(false);
  const autoCopiedJobIdRef = useRef<string | null>(null);
  const lastImportedClipboardRef = useRef<string>('');
  const [hookVerticalPos, setHookVerticalPos] = useState<number>(
    p0.hookVerticalPos ?? 0.5,
  );
  const [hookHorizontalPos, setHookHorizontalPos] = useState<number>(
    p0.hookHorizontalPos ?? 0.5,
  );
  const [hookWidthPercent, setHookWidthPercent] = useState<number>(
    p0.hookWidthPercent ?? 80,
  );
  const [hookFontSize, setHookFontSize] = useState<number>(
    p0.hookFontSize ?? 44,
  );
  const [hookBgOpacity, setHookBgOpacity] = useState<number>(
    p0.hookBgOpacity ?? 0.9,
  );
  const [hookCornerRadius, setHookCornerRadius] = useState<number>(
    p0.hookCornerRadius ?? 18,
  );
  const [hookDuration, setHookDuration] = useState<number>(
    p0.hookDuration ?? 60,
  );
  const [enableSubtitles, setEnableSubtitles] = useState<boolean>(
    p0.enableSubtitles ?? false,
  );
  const [subtitleFont, setSubtitleFont] = useState<string>(
    p0.subtitleFont ?? 'Arial',
  );
  const [subtitleFontSize, setSubtitleFontSize] = useState<number>(
    p0.subtitleFontSize ?? 48,
  );
  const [subtitleVerticalPos, setSubtitleVerticalPos] = useState<number>(
    p0.subtitleVerticalPos ?? 0.42,
  );
  const [subtitleBgOpacity, setSubtitleBgOpacity] = useState<number>(
    p0.subtitleBgOpacity ?? 0.6,
  );
  const [subtitleStyle, setSubtitleStyle] = useState<string>(
    p0.subtitleStyle ?? 'word_pop',
  );
  const [subtitleHighlightColor, setSubtitleHighlightColor] = useState<string>(
    p0.subtitleHighlightColor ?? '#FACC15',
  );
  const [hookTheme, setHookTheme] = useState<'light' | 'dark'>(
    p0.hookTheme === 'dark' ? 'dark' : 'light',
  );
  const [kickFullFrameStreamer, setKickFullFrameStreamer] = useState<boolean>(
    p0.kickFullFrameStreamer ?? false,
  );
  const [kickStreamerOverlay, setKickStreamerOverlay] = useState<string>('');
  const [localKickLayerEnabled, setLocalKickLayerEnabled] =
    useState<boolean>(false);
  const [localKickLayerStreamer, setLocalKickLayerStreamer] =
    useState<string>('lospollostv');

  useEffect(() => {
    const low = localVideos
      .map((v) => v.path || v.name || '')
      .join(' ')
      .toLowerCase();
    if (!low) return;
    if (low.includes('lospollostv') || low.includes('lospollos')) {
      setLocalKickLayerStreamer('lospollostv');
    } else if (low.includes('cuffem')) {
      setLocalKickLayerStreamer('cuffem');
    } else if (low.includes('n3on') || /\bneon\b/.test(low)) {
      setLocalKickLayerStreamer('n3on');
    } else if (low.includes('adinross') || /\badin\b/.test(low)) {
      setLocalKickLayerStreamer('adinross');
    }
  }, [localVideos]);
  const [gameplayFolder, setGameplayFolder] = useState('');
  const [gameplayPool, setGameplayPool] = useState<GameplayPoolItem[]>([]);
  const [selectedGameplayPaths, setSelectedGameplayPaths] = useState<string[]>(
    [],
  );
  const [uploadingGameplay, setUploadingGameplay] = useState(false);
  const [browsingGameplay, setBrowsingGameplay] = useState(false);
  const [outputDir, setOutputDir] = useState<string>(p0.outputDir ?? '');
  const [browsingOutputDir, setBrowsingOutputDir] = useState(false);
  const [savingBatch, setSavingBatch] = useState(false);
  const [downloadingClipIdx, setDownloadingClipIdx] = useState<number | null>(
    null,
  );
  const [discardingUnsaved, setDiscardingUnsaved] = useState(false);
  const [batchSaveNotice, setBatchSaveNotice] = useState<string | null>(null);
  const [jobSearch, setJobSearch] = useState('');
  const [activePreset, setActivePreset] = useState<'gaming' | 'external'>(
    p0.activePreset === 'external' ? 'external' : 'gaming',
  );
  const [attachGameplayOnly, setAttachGameplayOnly] = useState<boolean>(
    p0.attachGameplayOnly ?? false,
  );
  const [clipSort, setClipSort] = useState<'timeline' | 'score'>('timeline');
  const [copiedClipKey, setCopiedClipKey] = useState<string | null>(null);
  const [restartingEngine, setRestartingEngine] = useState(false);
  const [installingUpdate, setInstallingUpdate] = useState(false);
  const [cancellingJob, setCancellingJob] = useState(false);
  const [togglingPause, setTogglingPause] = useState(false);
  const [renderingApproved, setRenderingApproved] = useState(false);
  const [reviewMoments, setReviewMoments] = useState<ReviewMomentItem[]>([]);
  const [introStage, setIntroStage] = useState<'active' | 'exiting' | 'done'>(
    'active',
  );

  useEffect(() => {
    const exitTimer = window.setTimeout(() => {
      setIntroStage((prev) => (prev === 'active' ? 'exiting' : prev));
    }, 1850);
    const doneTimer = window.setTimeout(() => {
      setIntroStage('done');
    }, 2350);
    return () => {
      window.clearTimeout(exitTimer);
      window.clearTimeout(doneTimer);
    };
  }, []);

  const [job, setJob] = useState<ClipJob | null>(null);
  const [recentJobs, setRecentJobs] = useState<ClipJob[]>([]);
  const [activeTab, setActiveTab] = useState<'create' | 'workspace' | 'admin'>(
    'create',
  );
  const [authStatus, setAuthStatus] = useState<AuthStatus>({
    checked: false,
    authenticated: false,
    allowed: false,
  });
  const [authMode, setAuthMode] = useState<'login' | 'signup'>('login');
  const [authEmail, setAuthEmail] = useState('');
  const [authPassword, setAuthPassword] = useState('');
  const [authBusy, setAuthBusy] = useState(false);
  const [authError, setAuthError] = useState<string | null>(null);
  const [authNotice, setAuthNotice] = useState<string | null>(null);
  const [adminUsers, setAdminUsers] = useState<AdminUserRow[]>([]);
  const [adminBusy, setAdminBusy] = useState(false);
  const [adminNotice, setAdminNotice] = useState<string | null>(null);
  const [newFriendEmail, setNewFriendEmail] = useState('');
  const [newFriendPassword, setNewFriendPassword] = useState('');
  const [newFriendMaxDevices, setNewFriendMaxDevices] = useState(1);
  const [backendOnline, setBackendOnline] = useState<boolean | null>(null);
  const [draggingFile, setDraggingFile] = useState(false);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [etaSamples, setEtaSamples] = useState<Record<string, EtaSample>>({});
  const [nowMs, setNowMs] = useState<number>(() => Date.now());

  const eventSourceRef = useRef<EventSource | null>(null);

  const recordEtaSample = useCallback(
    (
      jobId: string,
      rawProgress: number,
      status: string,
      createdAt?: string,
      updatedAt?: string,
      forceReset = false,
    ) => {
      const now = Date.now();
      const progress = Math.max(0, Math.min(1, Number(rawProgress || 0)));
      const isDone = TERMINAL_STATUSES.has(status);
      setEtaSamples((prevMap) => {
        const prev = forceReset ? undefined : prevMap[jobId];
        if (!prev || progress < prev.lastProgress - 0.05) {
          let anchorMs = now;
          if (!prev && progress >= 0.05 && createdAt) {
            const cMs = Date.parse(createdAt);
            const uMs = updatedAt ? Date.parse(updatedAt) : cMs;
            const isRetriedOldJob =
              Number.isFinite(cMs) &&
              Number.isFinite(uMs) &&
              uMs - cMs > 120_000 &&
              progress < 0.25;
            if (
              !isRetriedOldJob &&
              Number.isFinite(cMs) &&
              cMs > 0 &&
              cMs < now &&
              now - cMs < 6 * 3600_000
            ) {
              anchorMs = cMs;
            }
          }
          return {
            ...prevMap,
            [jobId]: {
              runStartMs: anchorMs,
              lastProgress: progress,
              lastUpdateMs: now,
              renderStartMs: progress >= 0.75 ? now : null,
              renderStartPct: progress >= 0.75 ? progress : null,
              smoothedRate: null,
              finishedAtMs: isDone ? now : null,
            },
          };
        }

        if (isDone && prev.finishedAtMs === null) {
          return {
            ...prevMap,
            [jobId]: {
              ...prev,
              lastProgress: Math.max(prev.lastProgress, progress),
              lastUpdateMs: now,
              finishedAtMs: now,
            },
          };
        }

        if (progress <= prev.lastProgress + 0.0005) {
          return prevMap;
        }

        const dtSec = Math.max(0.25, (now - prev.lastUpdateMs) / 1000);
        const dp = progress - prev.lastProgress;
        const instRate = dp / dtSec;
        const enteringRender = prev.renderStartMs === null && progress >= 0.75;
        return {
          ...prevMap,
          [jobId]: {
            ...prev,
            lastProgress: progress,
            lastUpdateMs: now,
            renderStartMs: enteringRender
              ? prev.lastUpdateMs
              : prev.renderStartMs,
            renderStartPct: enteringRender
              ? Math.max(0.75, prev.lastProgress)
              : prev.renderStartPct,
            smoothedRate:
              instRate > 0.0001
                ? prev.smoothedRate === null
                  ? instRate
                  : prev.smoothedRate * 0.45 + instRate * 0.55
                : prev.smoothedRate,
            finishedAtMs: isDone ? (prev.finishedAtMs ?? now) : null,
          },
        };
      });
    },
    [],
  );

  const refreshJobs = useCallback(async () => {
    try {
      const res = await fetch(`${API}/api/jobs`);
      if (res.ok) {
        const list: ClipJob[] = await res.json();
        setRecentJobs(list);
        setBackendOnline(true);
      } else {
        setBackendOnline(false);
      }
    } catch {
      setBackendOnline(false);
    }
  }, []);

  const refreshGameplayPool = useCallback(async () => {
    try {
      const res = await fetch(`${API}/api/gameplay-pool`);
      if (res.ok) {
        const data = await res.json();
        setGameplayPool(data.clips || []);
      }
    } catch {
      // Backend may still be starting up.
    }
  }, []);

  const refreshModels = useCallback(async () => {
    try {
      const res = await fetch(`${API}/api/models`);
      if (res.ok) {
        const data = await res.json();
        if (Array.isArray(data.models) && data.models.length > 0) {
          setAvailableModels(data.models);
        }
      }
    } catch {
      // Backend or Ollama may still be booting.
    }
  }, []);

  const refreshAuthStatus = useCallback(async () => {
    try {
      const res = await fetch(`${API}/api/auth/status`);
      if (res.ok) {
        const data = await res.json();
        setAuthStatus({ checked: true, ...data });
      }
    } catch {
      // Backend still starting up.
    }
  }, []);

  const refreshAdminUsers = useCallback(async () => {
    setAdminBusy(true);
    try {
      const res = await fetch(`${API}/api/auth/admin/users`);
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || 'Could not load users');
      }
      setAdminUsers(Array.isArray(data.users) ? data.users : []);
    } catch (e: any) {
      setAdminNotice(e.message || 'Failed to load users');
    } finally {
      setAdminBusy(false);
    }
  }, []);

  const submitAuthForm = async (e: React.FormEvent) => {
    e.preventDefault();
    setAuthError(null);
    setAuthNotice(null);
    setAuthBusy(true);
    try {
      const endpoint =
        authMode === 'login' ? '/api/auth/login' : '/api/auth/signup';
      const res = await fetch(`${API}${endpoint}`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          email: authEmail.trim(),
          password: authPassword,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || 'Authentication failed');
      }
      if (authMode === 'signup') {
        setAuthNotice(
          data.message || 'Account created! Ask the Admin to activate it.',
        );
        setAuthMode('login');
        setAuthPassword('');
      } else {
        setAuthStatus({ checked: true, ...data });
        setAuthPassword('');
        setAuthNotice(null);
      }
    } catch (err: any) {
      setAuthError(err.message || 'Sign in failed');
    } finally {
      setAuthBusy(false);
    }
  };

  const handleLogout = async () => {
    try {
      await fetch(`${API}/api/auth/logout`, { method: 'POST' });
    } catch {
      // Ignore network errors on logout.
    }
    setAuthStatus((prev) => ({
      checked: true,
      authenticated: false,
      allowed: false,
      device_id: prev.device_id,
    }));
    setAdminUsers([]);
    if (activeTab === 'admin') {
      setActiveTab('create');
    }
  };

  const handleInstallUpdate = async () => {
    if (!window.velocityDesktop?.installUpdate) return;
    setError(null);
    setAuthError(null);
    setInstallingUpdate(true);
    try {
      const res = await window.velocityDesktop.installUpdate();
      if (!res.ok && !res.canceled && res.error) {
        setError(res.error);
        setAuthError(res.error);
      }
    } catch (err: any) {
      const msg = err?.message || 'Failed to launch update';
      setError(msg);
      setAuthError(msg);
    } finally {
      setInstallingUpdate(false);
    }
  };

  const handleAddFriend = async (e: React.FormEvent) => {
    e.preventDefault();
    setAdminNotice(null);
    setAdminBusy(true);
    try {
      const res = await fetch(`${API}/api/auth/admin/add-friend`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          email: newFriendEmail.trim(),
          password: newFriendPassword,
          max_devices: newFriendMaxDevices,
        }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || 'Could not add friend');
      }
      setNewFriendEmail('');
      setNewFriendPassword('');
      setNewFriendMaxDevices(1);
      setAdminNotice(
        `Added & activated ${data.user?.email || 'friend'}. Remember: if Confirm Email is ON in Supabase Auth, ask them to confirm their email link once.`,
      );
      await refreshAdminUsers();
    } catch (err: any) {
      setAdminNotice(err.message || 'Failed to add friend');
      setAdminBusy(false);
    }
  };

  const handleUpdateFriend = async (
    userId: string,
    patch: {
      is_active?: boolean;
      max_devices?: number;
      reset_devices?: boolean;
    },
  ) => {
    setAdminNotice(null);
    setAdminBusy(true);
    try {
      const res = await fetch(`${API}/api/auth/admin/update-user`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ user_id: userId, ...patch }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || 'Update failed');
      }
      await refreshAdminUsers();
    } catch (err: any) {
      setAdminNotice(err.message || 'Update failed');
      setAdminBusy(false);
    }
  };

  const handleDeleteFriend = async (userId: string, email: string) => {
    setAdminNotice(null);
    setAdminBusy(true);
    try {
      const res = await fetch(`${API}/api/auth/admin/users/${userId}`, {
        method: 'DELETE',
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || 'Remove failed');
      }
      setAdminNotice(`Removed access for ${email}.`);
      await refreshAdminUsers();
    } catch (err: any) {
      setAdminNotice(err.message || 'Remove failed');
      setAdminBusy(false);
    }
  };

  useEffect(() => {
    void refreshJobs();
    void refreshGameplayPool();
    void refreshModels();
    void refreshAuthStatus();
    return () => {
      eventSourceRef.current?.close();
    };
  }, [refreshJobs, refreshGameplayPool, refreshModels, refreshAuthStatus]);

  useEffect(() => {
    if (backendOnline === true) {
      void refreshAuthStatus();
    }
  }, [backendOnline, refreshAuthStatus]);

  useEffect(() => {
    if (
      backendOnline === true &&
      authStatus.allowed &&
      authStatus.role === 'admin' &&
      activeTab === 'admin'
    ) {
      void refreshAdminUsers();
    }
  }, [
    backendOnline,
    authStatus.allowed,
    authStatus.role,
    activeTab,
    refreshAdminUsers,
  ]);

  useEffect(() => {
    try {
      window.localStorage.setItem(
        PREFS_STORAGE_KEY,
        JSON.stringify({
          minDuration,
          maxDuration,
          targetCount,
          enableEmojis,
          enableHookBanner,
          enableFacecam,
          censorProfanity,
          normalizeAudio,
          colorPop,
          renderQuality,
          ollamaModel,
          topicFocus,
          creatorHints,
          reviewBeforeRender,
          transcribeFirstMode,
          autoClipboardSync,
          subtitleFont,
          subtitleFontSize,
          subtitleVerticalPos,
          subtitleBgOpacity,
          subtitleStyle,
          subtitleHighlightColor,
          hookTheme,
          hookVerticalPos,
          hookHorizontalPos,
          hookWidthPercent,
          hookFontSize,
          hookBgOpacity,
          hookCornerRadius,
          hookDuration,
          kickFullFrameStreamer,
          outputDir,
          activePreset,
          attachGameplayOnly,
        }),
      );
    } catch {
      // Ignore storage quota issues.
    }
  }, [
    minDuration,
    maxDuration,
    targetCount,
    enableEmojis,
    enableHookBanner,
    enableFacecam,
    censorProfanity,
    normalizeAudio,
    colorPop,
    renderQuality,
    ollamaModel,
    topicFocus,
    creatorHints,
    reviewBeforeRender,
    transcribeFirstMode,
    autoClipboardSync,
    subtitleFont,
    subtitleFontSize,
    subtitleVerticalPos,
    subtitleBgOpacity,
    subtitleStyle,
    subtitleHighlightColor,
    hookTheme,
    hookVerticalPos,
    hookHorizontalPos,
    hookWidthPercent,
    hookFontSize,
    hookBgOpacity,
    hookCornerRadius,
    hookDuration,
    kickFullFrameStreamer,
    outputDir,
    activePreset,
    attachGameplayOnly,
  ]);

  useEffect(() => {
    if (backendOnline === true) return undefined;
    const timer = window.setInterval(() => {
      void refreshJobs();
      void refreshGameplayPool();
      void refreshModels();
    }, 2000);
    return () => window.clearInterval(timer);
  }, [backendOnline, refreshJobs, refreshGameplayPool, refreshModels]);

  useEffect(() => {
    if (job?.status === 'awaiting_review' && Array.isArray(job.moments)) {
      setReviewMoments(
        job.moments.map((m) => ({
          ...m,
          selected: true,
        })),
      );
    }
  }, [job?.id, job?.status, job?.moments]);

  useEffect(() => {
    if (!job || job.status !== 'awaiting_transcript') {
      return;
    }
    setReviewMoments([]);
    setTxtParseErrors([]);
    setAutoClipboardNotice(null);
    lastImportedClipboardRef.current = '';
    setTranscriptText('');
    setTranscriptCount(0);
    setTranscriptTargetCount(
      Number(job.input?.clip_config?.target_count || targetCount || 10),
    );
    let cancelled = false;
    void fetch(`${API}/api/jobs/${job.id}/transcript`)
      .then((r) => (r.ok ? r.json() : null))
      .then(async (data) => {
        if (!cancelled && data && typeof data.text === 'string') {
          setTranscriptText(data.text);
          setTranscriptCount(Number(data.segment_count || 0));
          if (data.target_count) {
            setTranscriptTargetCount(Number(data.target_count));
          }
          if (
            autoClipboardSync &&
            data.text.trim() &&
            autoCopiedJobIdRef.current !== job.id
          ) {
            autoCopiedJobIdRef.current = job.id;
            const ok = await writeClipboardSafe(data.text);
            if (!cancelled && ok) {
              setTranscriptCopied(true);
              setAutoClipboardNotice(
                'Transcript auto-copied! Paste in ChatGPT, copy the VIDEO 1 reply, and switch back here.',
              );
              window.setTimeout(() => setTranscriptCopied(false), 2500);
            }
          }
        }
      })
      .catch(() => {});
    return () => {
      cancelled = true;
    };
  }, [job?.id, job?.status]);

  useEffect(() => {
    if (!job || job.status !== 'awaiting_transcript' || !autoClipboardSync) {
      return undefined;
    }
    let cancelled = false;
    let checking = false;

    const syncFromClipboard = async () => {
      if (cancelled || checking) return;
      checking = true;
      try {
        const rawClip = await readClipboardSafe();
        const trimmed = rawClip.trim();
        if (!trimmed || trimmed === lastImportedClipboardRef.current) {
          return;
        }
        if (!looksLikeClipMomentsReply(trimmed, transcriptText)) {
          return;
        }
        lastImportedClipboardRef.current = trimmed;
        setTxtMomentsInput(rawClip);
        setParsingTxt(true);
        setTxtParseErrors([]);
        setError(null);
        try {
          const res = await fetch(
            `${API}/api/jobs/${job.id}/parse-moments-txt`,
            {
              method: 'POST',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ raw_text: rawClip }),
            },
          );
          const data = await res.json().catch(() => ({}));
          if (!res.ok) {
            throw new Error(
              data.detail || `Failed to parse TXT (${res.status})`,
            );
          }
          const parsed: Moment[] = Array.isArray(data.moments)
            ? data.moments
            : [];
          const errs: string[] = Array.isArray(data.errors) ? data.errors : [];
          if (!cancelled) {
            setTxtParseErrors(errs);
            setReviewMoments(parsed.map((m) => ({ ...m, selected: true })));
            if (parsed.length > 0) {
              setAutoClipboardNotice(
                `Auto-imported ${parsed.length} clip${parsed.length === 1 ? '' : 's'} from clipboard! Review below & export.`,
              );
            }
          }
        } catch (err: any) {
          if (!cancelled) {
            setTxtParseErrors([
              err?.message || 'Failed to parse clipboard TXT',
            ]);
          }
        } finally {
          if (!cancelled) {
            setParsingTxt(false);
          }
        }
      } finally {
        checking = false;
      }
    };

    const onFocus = () => {
      void syncFromClipboard();
    };
    const onVisChange = () => {
      if (document.visibilityState === 'visible') {
        void syncFromClipboard();
      }
    };
    window.addEventListener('focus', onFocus);
    document.addEventListener('visibilitychange', onVisChange);
    const intervalId = window.setInterval(() => {
      void syncFromClipboard();
    }, 1200);
    return () => {
      cancelled = true;
      window.removeEventListener('focus', onFocus);
      document.removeEventListener('visibilitychange', onVisChange);
      window.clearInterval(intervalId);
    };
  }, [job?.id, job?.status, autoClipboardSync, transcriptText]);

  useEffect(() => {
    const hasActiveJob =
      (job !== null && !SSE_SETTLE_STATUSES.has(job.status)) ||
      recentJobs.some((item) => !SSE_SETTLE_STATUSES.has(item.status));
    if (!hasActiveJob) return undefined;
    const timer = window.setInterval(() => {
      setNowMs(Date.now());
    }, 1000);
    const pollTimer = window.setInterval(() => {
      void refreshJobs();
    }, 3000);
    return () => {
      window.clearInterval(timer);
      window.clearInterval(pollTimer);
    };
  }, [job, recentJobs, refreshJobs]);

  const subscribeToProgress = useCallback(
    (jobId: string) => {
      eventSourceRef.current?.close();
      const evtSource = new EventSource(`${API}/api/jobs/${jobId}/progress`);
      eventSourceRef.current = evtSource;
      evtSource.onmessage = (e) => {
        const progress = JSON.parse(e.data);
        recordEtaSample(jobId, progress.progress ?? 0, progress.status ?? '');
        let shouldFetchClips = false;
        setJob((prev) => {
          if (!prev || prev.id !== jobId) return prev;
          const liveCount = Number(progress.telemetry?.clips_count ?? 0);
          if (liveCount > (prev.clips?.length ?? 0)) {
            shouldFetchClips = true;
          }
          return { ...prev, ...progress };
        });
        if (shouldFetchClips && !SSE_SETTLE_STATUSES.has(progress.status)) {
          void fetch(`${API}/api/jobs/${jobId}`)
            .then((r) => (r.ok ? r.json() : null))
            .then((partialJob) => {
              if (partialJob) {
                setJob((cur) =>
                  cur && cur.id === jobId
                    ? {
                        ...partialJob,
                        progress: Math.max(
                          partialJob.progress ?? 0,
                          cur.progress ?? 0,
                        ),
                        telemetry: cur.telemetry || partialJob.telemetry,
                      }
                    : cur,
                );
              }
            })
            .catch(() => {});
        }
        if (SSE_SETTLE_STATUSES.has(progress.status)) {
          evtSource.close();
          if (eventSourceRef.current === evtSource) {
            eventSourceRef.current = null;
          }
          setLoading(false);
          setRenderingApproved(false);
          if (
            progress.status === 'completed' ||
            progress.status === 'partially_completed'
          ) {
            void window.velocityDesktop?.notifyJobDone(
              'VELOCITY AI — Clips Ready',
              progress.message || 'Your clip previews are ready to review.',
            );
          } else if (progress.status === 'awaiting_transcript') {
            void window.velocityDesktop?.notifyJobDone(
              'VELOCITY AI — Transcript Ready',
              'Copy your transcript and import VIDEO / Timestamp / Caption TXT.',
            );
          } else if (progress.status === 'awaiting_review') {
            void window.velocityDesktop?.notifyJobDone(
              'VELOCITY AI — Moments Detected',
              'Moments are ready for your review & hook edits.',
            );
          }
          void fetch(`${API}/api/jobs/${jobId}`)
            .then((r) => (r.ok ? r.json() : null))
            .then((fullJob) => {
              if (fullJob) setJob(fullJob);
              void refreshJobs();
            });
        }
      };
      evtSource.onerror = () => {
        evtSource.close();
        if (eventSourceRef.current === evtSource) {
          eventSourceRef.current = null;
        }
        setLoading(false);
        setError('Lost live progress connection to backend');
      };
    },
    [refreshJobs, recordEtaSample],
  );

  const appendLocalVideos = useCallback((incoming: LocalVideoItem[]) => {
    if (incoming.length === 0) return;
    setLocalVideos((prev) => {
      const seen = new Set(prev.map((item) => item.id));
      const merged = [...prev];
      let overflow = false;
      for (const item of incoming) {
        if (seen.has(item.id)) continue;
        if (merged.length >= MAX_LOCAL_VIDEOS) {
          overflow = true;
          break;
        }
        seen.add(item.id);
        merged.push(item);
      }
      if (overflow || incoming.length + prev.length > MAX_LOCAL_VIDEOS) {
        setError(
          `Maximum ${MAX_LOCAL_VIDEOS} local videos can be imported at once.`,
        );
      }
      return merged;
    });
  }, []);

  const toLocalVideoItems = (fileList: FileList | null): LocalVideoItem[] => {
    if (!fileList) return [];
    const items: LocalVideoItem[] = [];
    for (let i = 0; i < fileList.length; i++) {
      const f = fileList[i];
      if (!f) continue;
      const directPath = window.velocityDesktop?.getPathForDroppedFile?.(f);
      if (directPath) {
        items.push({
          id: `path:${directPath.toLowerCase()}`,
          name: directPath.split(/[\\/]/).pop() || f.name,
          path: directPath,
          size: f.size,
        });
      } else {
        items.push({
          id: `file:${f.name}:${f.size}:${f.lastModified}`,
          name: f.name,
          file: f,
          size: f.size,
        });
      }
    }
    return items;
  };

  const handleFileChange = useCallback(
    (e: React.ChangeEvent<HTMLInputElement>) => {
      setError(null);
      const items = toLocalVideoItems(e.target.files);
      appendLocalVideos(items);
      e.target.value = '';
    },
    [appendLocalVideos],
  );

  const browseSourceVideo = useCallback(async () => {
    if (!window.velocityDesktop?.pickSourceVideo) return;
    setError(null);
    const picked = await window.velocityDesktop.pickSourceVideo();
    if (Array.isArray(picked) && picked.length > 0) {
      const items: LocalVideoItem[] = picked.map((p) => ({
        id: `path:${p.toLowerCase()}`,
        name: p.split(/[\\/]/).pop() || p,
        path: p,
      }));
      appendLocalVideos(items);
    }
  }, [appendLocalVideos]);

  const handleFileDrop = useCallback(
    (e: React.DragEvent<HTMLElement>) => {
      e.preventDefault();
      setDraggingFile(false);
      setError(null);
      const items = toLocalVideoItems(e.dataTransfer.files);
      appendLocalVideos(items);
    },
    [appendLocalVideos],
  );

  const removeLocalVideo = (id: string) => {
    setLocalVideos((prev) => prev.filter((item) => item.id !== id));
  };

  const handleGameplayUpload = async (
    e: React.ChangeEvent<HTMLInputElement>,
  ) => {
    const files = e.target.files;
    if (!files || files.length === 0) return;
    setError(null);
    setUploadingGameplay(true);
    try {
      const fd = new FormData();
      for (let i = 0; i < files.length; i++) {
        fd.append('files', files[i]);
      }
      const res = await fetch(`${API}/api/gameplay-pool/upload`, {
        method: 'POST',
        body: fd,
      });
      if (!res.ok) throw new Error(`Gameplay upload failed (${res.status})`);
      await refreshGameplayPool();
    } catch (err: any) {
      setError(err.message || 'Failed to upload gameplay clips');
    } finally {
      setUploadingGameplay(false);
      e.target.value = '';
    }
  };

  const deleteGameplayClip = async (name: string) => {
    try {
      await fetch(`${API}/api/gameplay-pool/${encodeURIComponent(name)}`, {
        method: 'DELETE',
      });
      await refreshGameplayPool();
    } catch {
      // ignore
    }
  };

  const clearGameplayPool = async () => {
    setSelectedGameplayPaths([]);
    setGameplayFolder('');
    try {
      await fetch(`${API}/api/gameplay-pool`, { method: 'DELETE' });
      await refreshGameplayPool();
    } catch {
      // ignore
    }
  };

  const pickSystemGameplay = async (
    mode: 'files' | 'folder',
  ): Promise<string[]> => {
    if (window.velocityDesktop) {
      return mode === 'folder'
        ? window.velocityDesktop.pickGameplayFolder()
        : window.velocityDesktop.pickGameplayFiles();
    }
    const res = await fetch(`${API}/api/gameplay-dialog/browse?mode=${mode}`, {
      method: 'POST',
    });
    if (!res.ok) {
      throw new Error(`Could not open system picker (${res.status})`);
    }
    const data: { paths?: string[] } = await res.json();
    return Array.isArray(data.paths) ? data.paths : [];
  };

  const browseGameplayFiles = async () => {
    setError(null);
    setBrowsingGameplay(true);
    try {
      const picked = await pickSystemGameplay('files');
      if (picked.length > 0) {
        setSelectedGameplayPaths((prev) => {
          const seen = new Set(prev);
          const merged = [...prev];
          for (const p of picked) {
            if (!seen.has(p)) {
              seen.add(p);
              merged.push(p);
            }
          }
          return merged;
        });
      }
    } catch (err: any) {
      setError(err.message || 'Failed to select gameplay video(s)');
    } finally {
      setBrowsingGameplay(false);
    }
  };

  const browseGameplayFolder = async () => {
    setError(null);
    setBrowsingGameplay(true);
    try {
      const picked = await pickSystemGameplay('folder');
      if (picked.length > 0) {
        setGameplayFolder(picked[0]);
      }
    } catch (err: any) {
      setError(err.message || 'Failed to select gameplay folder');
    } finally {
      setBrowsingGameplay(false);
    }
  };

  const removeSelectedGameplayPath = (targetPath: string) => {
    setSelectedGameplayPaths((prev) => prev.filter((p) => p !== targetPath));
  };

  const handleSubmit = useCallback(async () => {
    setError(null);
    setLoading(true);
    try {
      if (
        clipRangeStartSec !== null &&
        clipRangeEndSec !== null &&
        clipRangeEndSec <= clipRangeStartSec
      ) {
        throw new Error('Section End time must be greater than Start time.');
      }

      if (sourceType === 'local' && localVideos.length === 0) {
        throw new Error(
          'Please select at least 1 video file (up to 20) or enter a VOD URL',
        );
      }
      if (sourceType === 'url' && !url.trim()) {
        throw new Error('Please enter a VOD URL');
      }

      const isAttachGameplayOnly =
        activePreset === 'external' && attachGameplayOnly;
      const useCustomGp =
        activePreset === 'external' &&
        (selectedGameplayPaths.length > 0 ||
          gameplayPool.length > 0 ||
          Boolean(gameplayFolder.trim()));
      if (isAttachGameplayOnly && !useCustomGp) {
        throw new Error(
          'Select or upload at least 1 External Gameplay video or folder for Attach Gameplay Only mode.',
        );
      }

      const buildJobFormData = (
        localItems?: LocalVideoItem[],
        singleItem?: LocalVideoItem,
      ) => {
        const fd = new FormData();
        let isKickUrl = false;
        if (sourceType === 'local' && localItems && localItems.length > 1) {
          fd.append('source_type', 'local');
          const paths: string[] = [];
          for (const it of localItems) {
            if (it.path) {
              paths.push(it.path);
            } else if (it.file) {
              fd.append('files', it.file);
            }
          }
          if (paths.length > 0) {
            fd.append('file_paths_json', JSON.stringify(paths));
          }
        } else if (sourceType === 'local' && singleItem) {
          fd.append('source_type', 'local');
          if (singleItem.path) {
            fd.append('file_path', singleItem.path);
          } else if (singleItem.file) {
            fd.append('file', singleItem.file);
          }
        } else {
          const normalizedUrl = url.trim().toLowerCase();
          isKickUrl = normalizedUrl.includes('kick.com');
          const inferredType = isKickUrl
            ? 'kick'
            : normalizedUrl.includes('twitch.tv')
              ? 'twitch'
              : normalizedUrl.includes('youtube.com') ||
                  normalizedUrl.includes('youtu.be')
                ? 'youtube'
                : 'other';
          fd.append('source_type', inferredType);
          fd.append('url', url.trim());
        }

        if (clipRangeStartSec !== null) {
          fd.append('clip_range_start', String(clipRangeStartSec));
        }
        if (clipRangeEndSec !== null) {
          fd.append('clip_range_end', String(clipRangeEndSec));
        }

        fd.append('min_duration', String(minDuration));
        fd.append('max_duration', String(maxDuration));
        fd.append('target_count', String(targetCount));
        fd.append(
          'enable_captions',
          String(
            isAttachGameplayOnly ? false : enableHookBanner || enableSubtitles,
          ),
        );
        fd.append('enable_emojis', String(enableEmojis));
        fd.append(
          'enable_hook_banner',
          String(isAttachGameplayOnly ? false : enableHookBanner),
        );
        fd.append(
          'enable_facecam',
          String(isAttachGameplayOnly ? false : enableFacecam || useCustomGp),
        );
        fd.append('facecam_crop_x', '0');
        fd.append('facecam_crop_y', '0');
        fd.append('facecam_crop_w', '0');
        fd.append('facecam_crop_h', '0');
        fd.append(
          'layout_mode',
          isAttachGameplayOnly || enableFacecam || useCustomGp
            ? 'split_50'
            : 'background_fill',
        );
        fd.append('caption_vertical_position', String(hookVerticalPos));
        fd.append('caption_horizontal_position', String(hookHorizontalPos));
        fd.append('caption_width_percent', String(hookWidthPercent));
        fd.append('caption_font_size', String(hookFontSize));
        fd.append('caption_bg_opacity', String(hookBgOpacity));
        fd.append('caption_corner_radius', String(hookCornerRadius));
        fd.append('caption_duration', String(hookDuration));
        fd.append('hook_theme', hookTheme);
        fd.append(
          'enable_subtitles',
          String(isAttachGameplayOnly ? false : enableSubtitles),
        );
        fd.append('subtitle_font', subtitleFont);
        fd.append('subtitle_font_size', String(subtitleFontSize));
        fd.append('subtitle_vertical_position', String(subtitleVerticalPos));
        fd.append('subtitle_bg_opacity', String(subtitleBgOpacity));
        fd.append('subtitle_style', subtitleStyle);
        fd.append('subtitle_highlight_color', subtitleHighlightColor);
        fd.append('censor_profanity', String(censorProfanity));
        fd.append(
          'review_before_render',
          String(isAttachGameplayOnly ? false : reviewBeforeRender),
        );
        fd.append(
          'transcribe_only',
          String(
            isAttachGameplayOnly
              ? false
              : transcribeFirstMode &&
                  !(sourceType === 'local' && localVideos.length > 1),
          ),
        );
        fd.append('normalize_audio', String(normalizeAudio));
        fd.append('render_quality', renderQuality);
        fd.append('color_pop', String(colorPop));
        fd.append('ollama_model', ollamaModel);
        if (topicFocus.trim()) {
          fd.append('topic_focus', topicFocus.trim());
        }
        if (creatorHints.trim()) {
          fd.append('creator_hints', creatorHints.trim());
        }
        fd.append('enable_custom_gameplay', String(useCustomGp));
        fd.append('attach_gameplay_only', String(isAttachGameplayOnly));
        fd.append(
          'kick_full_frame_streamer',
          String(
            activePreset === 'external' &&
              (kickFullFrameStreamer || isAttachGameplayOnly),
          ),
        );
        const chosenKickLayer = isAttachGameplayOnly
          ? ''
          : sourceType === 'local'
            ? localKickLayerEnabled
              ? localKickLayerStreamer
              : ''
            : isKickUrl
              ? kickStreamerOverlay
              : '';
        if (chosenKickLayer) {
          fd.append('kick_streamer_overlay', chosenKickLayer);
        }
        if (useCustomGp) {
          if (gameplayFolder.trim()) {
            fd.append('gameplay_folder', gameplayFolder.trim());
          }
          const combinedGameplayPaths = Array.from(
            new Set([
              ...selectedGameplayPaths,
              ...gameplayPool.map((g) => g.path),
            ]),
          );
          if (combinedGameplayPaths.length > 0) {
            fd.append(
              'gameplay_paths_json',
              JSON.stringify(combinedGameplayPaths),
            );
          }
        }
        if (outputDir.trim()) {
          fd.append('output_dir', outputDir.trim());
        }
        return fd;
      };

      const formData =
        sourceType === 'local' && localVideos.length > 1
          ? buildJobFormData(localVideos, undefined)
          : buildJobFormData(
              undefined,
              sourceType === 'local' ? localVideos[0] : undefined,
            );

      const res = await fetch(`${API}/api/jobs`, {
        method: 'POST',
        body: formData,
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        if (res.status === 401 || res.status === 403) {
          void refreshAuthStatus();
        }
        throw new Error(body.detail || `Server error: ${res.status}`);
      }
      const createdJob: ClipJob = await res.json();
      recordEtaSample(
        createdJob.id,
        createdJob.progress ?? 0,
        createdJob.status,
        createdJob.created_at,
        createdJob.updated_at,
        true,
      );
      setJob(createdJob);
      setActiveTab('workspace');
      subscribeToProgress(createdJob.id);
      void refreshJobs();
    } catch (e: any) {
      setError(e.message || 'Failed to start clipping job');
      setLoading(false);
    }
  }, [
    sourceType,
    localVideos,
    url,
    clipRangeStartSec,
    clipRangeEndSec,
    minDuration,
    maxDuration,
    targetCount,
    enableEmojis,
    enableHookBanner,
    enableFacecam,
    hookVerticalPos,
    hookHorizontalPos,
    hookWidthPercent,
    hookFontSize,
    hookBgOpacity,
    hookCornerRadius,
    hookDuration,
    hookTheme,
    enableSubtitles,
    subtitleFont,
    subtitleFontSize,
    subtitleVerticalPos,
    subtitleBgOpacity,
    subtitleStyle,
    subtitleHighlightColor,
    censorProfanity,
    reviewBeforeRender,
    transcribeFirstMode,
    normalizeAudio,
    renderQuality,
    colorPop,
    ollamaModel,
    topicFocus,
    creatorHints,
    kickFullFrameStreamer,
    kickStreamerOverlay,
    localKickLayerEnabled,
    localKickLayerStreamer,
    activePreset,
    attachGameplayOnly,
    gameplayFolder,
    gameplayPool,
    selectedGameplayPaths,
    outputDir,
    subscribeToProgress,
    recordEtaSample,
    refreshJobs,
    refreshAuthStatus,
  ]);

  const cancelActiveJob = async (jobId: string) => {
    setError(null);
    setCancellingJob(true);
    try {
      const res = await fetch(`${API}/api/jobs/${jobId}/cancel`, {
        method: 'POST',
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `Cancel failed (${res.status})`);
      }
      eventSourceRef.current?.close();
      setLoading(false);
      const fresh = await fetch(`${API}/api/jobs/${jobId}`);
      if (fresh.ok) setJob(await fresh.json());
      void refreshJobs();
    } catch (e: any) {
      setError(e.message || 'Failed to cancel job');
    } finally {
      setCancellingJob(false);
    }
  };

  const togglePauseJob = async (activeJob: ClipJob) => {
    const isPaused = activeJob.status === 'paused';
    setError(null);
    setTogglingPause(true);
    try {
      const action = isPaused ? 'resume' : 'pause';
      const res = await fetch(`${API}/api/jobs/${activeJob.id}/${action}`, {
        method: 'POST',
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `Failed to ${action} job`);
      }
      const fresh = await fetch(`${API}/api/jobs/${activeJob.id}`);
      if (fresh.ok) setJob(await fresh.json());
      void refreshJobs();
    } catch (e: any) {
      setError(e.message || 'Failed to pause/resume job');
    } finally {
      setTogglingPause(false);
    }
  };

  const handleCopyTranscript = async () => {
    if (!transcriptText) return;
    const copied = await writeClipboardSafe(transcriptText);
    if (copied) {
      setTranscriptCopied(true);
      setAutoClipboardNotice(
        autoClipboardSync
          ? 'Transcript copied — paste in ChatGPT, copy the VIDEO 1 reply, and return here.'
          : 'Transcript copied to clipboard.',
      );
      window.setTimeout(() => setTranscriptCopied(false), 2000);
    } else {
      setError('Could not copy transcript to clipboard');
    }
  };

  const handleDownloadTranscriptTxt = () => {
    if (!job || !transcriptText) return;
    const blob = new Blob([transcriptText], {
      type: 'text/plain;charset=utf-8',
    });
    const dlUrl = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = dlUrl;
    a.download = `${job.id}_transcript.txt`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    URL.revokeObjectURL(dlUrl);
  };

  const handleParseTxtMoments = async (rawOverride?: string) => {
    if (!job) return;
    const raw = rawOverride !== undefined ? rawOverride : txtMomentsInput;
    if (!raw.trim()) {
      setTxtParseErrors([
        'Paste or upload a TXT file with VIDEO / Timestamp / Caption entries first.',
      ]);
      return;
    }
    setParsingTxt(true);
    setTxtParseErrors([]);
    setError(null);
    try {
      const res = await fetch(`${API}/api/jobs/${job.id}/parse-moments-txt`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ raw_text: raw }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) {
        throw new Error(data.detail || `Failed to parse TXT (${res.status})`);
      }
      const parsed: Moment[] = Array.isArray(data.moments) ? data.moments : [];
      const errs: string[] = Array.isArray(data.errors) ? data.errors : [];
      setTxtParseErrors(errs);
      setReviewMoments(parsed.map((m) => ({ ...m, selected: true })));
    } catch (e: any) {
      setTxtParseErrors([e.message || 'Failed to parse TXT moments']);
    } finally {
      setParsingTxt(false);
    }
  };

  const handleTxtFileUpload = async (file: File | null | undefined) => {
    if (!file) return;
    try {
      const content = await file.text();
      setTxtMomentsInput(content);
      await handleParseTxtMoments(content);
    } catch (e: any) {
      setTxtParseErrors([e?.message || 'Failed to read TXT file']);
    }
  };

  const renderApprovedAction = async () => {
    if (!job) return;
    const approved = reviewMoments
      .filter((m) => m.selected)
      .map(({ selected: _sel, ...rest }) => rest);
    if (approved.length === 0) {
      setError('Select at least 1 moment to render.');
      return;
    }
    setError(null);
    setRenderingApproved(true);
    setLoading(true);
    try {
      const res = await fetch(`${API}/api/jobs/${job.id}/render-approved`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ moments: approved }),
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(
          body.detail || `Failed to render clips (${res.status})`,
        );
      }
      recordEtaSample(
        job.id,
        0.75,
        'assembling_clips',
        undefined,
        undefined,
        true,
      );
      setJob((prev) =>
        prev
          ? {
              ...prev,
              status: 'assembling_clips',
              current_step: 'assembling',
              progress: 0.75,
              moments: approved,
            }
          : prev,
      );
      subscribeToProgress(job.id);
    } catch (e: any) {
      setError(e.message || 'Failed to render selected moments');
      setLoading(false);
      setRenderingApproved(false);
    }
  };

  const handleRestartEngine = async () => {
    setError(null);
    setRestartingEngine(true);
    try {
      if (window.velocityDesktop?.restartEngine) {
        const res = await window.velocityDesktop.restartEngine();
        setBackendOnline(res.alive);
      }
      await refreshJobs();
      await refreshGameplayPool();
      await refreshModels();
    } finally {
      setRestartingEngine(false);
    }
  };

  const openExportFolderAction = async (targetPath?: string) => {
    setError(null);
    const dir =
      targetPath ||
      (job ? getClipFolderLabel(job) : outputDir) ||
      'D:\\V AI\\backend\\output';
    if (window.velocityDesktop?.openExportFolder) {
      const res = await window.velocityDesktop.openExportFolder(dir);
      if (!res.ok && res.error) {
        setError(`Could not open folder: ${res.error}`);
      }
    }
  };

  const copyClipCaption = async (text: string, key: string) => {
    try {
      await navigator.clipboard.writeText(text);
      setCopiedClipKey(key);
      window.setTimeout(() => {
        setCopiedClipKey((prev) => (prev === key ? null : prev));
      }, 1800);
    } catch {
      setError('Clipboard unavailable');
    }
  };

  const loadJob = async (jobId: string) => {
    setError(null);
    setBatchSaveNotice(null);
    try {
      const res = await fetch(`${API}/api/jobs/${jobId}`);
      if (!res.ok) throw new Error(`Could not load job ${jobId}`);
      const loaded: ClipJob = await res.json();
      setJob(loaded);
      recordEtaSample(
        loaded.id,
        loaded.progress ?? 0,
        loaded.status,
        loaded.created_at,
        loaded.updated_at,
      );
      setActiveTab('workspace');
      if (!SSE_SETTLE_STATUSES.has(loaded.status)) {
        setLoading(true);
        subscribeToProgress(loaded.id);
      } else {
        setLoading(false);
      }
    } catch (e: any) {
      setError(e.message);
    }
  };

  const retryJob = async (jobId: string) => {
    setError(null);
    setLoading(true);
    try {
      const res = await fetch(`${API}/api/jobs/${jobId}/retry`, {
        method: 'POST',
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `Retry failed (${res.status})`);
      }
      const fresh = await fetch(`${API}/api/jobs/${jobId}`);
      if (fresh.ok) {
        const freshJob: ClipJob = await fresh.json();
        setJob(freshJob);
      }
      recordEtaSample(jobId, 0, 'pending', undefined, undefined, true);
      setActiveTab('workspace');
      subscribeToProgress(jobId);
    } catch (e: any) {
      setError(e.message);
      setLoading(false);
    }
  };

  const deleteJob = async (jobId: string) => {
    setError(null);
    try {
      const res = await fetch(`${API}/api/jobs/${jobId}`, {
        method: 'DELETE',
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `Delete failed (${res.status})`);
      }
      if (job?.id === jobId) setJob(null);
      await refreshJobs();
    } catch (e: any) {
      setError(e.message);
    }
  };

  const isStagedClipPath = (clipPath: string) =>
    /[\\/]temp[\\/]staged[\\/]/i.test(clipPath);

  const downloadClip = async (index: number) => {
    if (!job) return;
    setError(null);
    setBatchSaveNotice(null);
    setDownloadingClipIdx(index);
    try {
      const res = await fetch(`${API}/api/clips/${job.id}/${index}/download`, {
        method: 'POST',
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `Download failed (${res.status})`);
      }
      const data: {
        clips: string[];
        saved_dir: string;
        already_exported?: boolean;
      } = await res.json();
      setJob((prev) =>
        prev && prev.id === job.id ? { ...prev, clips: data.clips } : prev,
      );
      setBatchSaveNotice(
        data.already_exported
          ? `Clip #${index + 1} is already saved in ${data.saved_dir}`
          : `Downloaded Clip #${index + 1} to ${data.saved_dir}`,
      );
      void refreshJobs();
    } catch (err: any) {
      setError(err.message || `Failed to download Clip #${index + 1}`);
    } finally {
      setDownloadingClipIdx(null);
    }
  };

  const deleteSingleClip = async (index: number) => {
    if (!job) return;
    setError(null);
    setBatchSaveNotice(null);
    try {
      const res = await fetch(`${API}/api/clips/${job.id}/${index}`, {
        method: 'DELETE',
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `Delete failed (${res.status})`);
      }
      const data: { clips: string[]; moments: Moment[] } = await res.json();
      setJob((prev) =>
        prev && prev.id === job.id
          ? { ...prev, clips: data.clips, moments: data.moments }
          : prev,
      );
      void refreshJobs();
    } catch (err: any) {
      setError(err.message || `Failed to delete Clip #${index + 1}`);
    }
  };

  const discardUnsavedClips = async () => {
    if (!job) return;
    setError(null);
    setBatchSaveNotice(null);
    setDiscardingUnsaved(true);
    try {
      const res = await fetch(`${API}/api/clips/${job.id}/discard-unsaved`, {
        method: 'POST',
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `Discard failed (${res.status})`);
      }
      const data: {
        removed: number;
        clips: string[];
        moments: Moment[];
      } = await res.json();
      setJob((prev) =>
        prev && prev.id === job.id
          ? { ...prev, clips: data.clips, moments: data.moments }
          : prev,
      );
      setBatchSaveNotice(`Deleted ${data.removed} unsaved preview clip(s)`);
      void refreshJobs();
    } catch (err: any) {
      setError(err.message || 'Failed to delete unsaved clips');
    } finally {
      setDiscardingUnsaved(false);
    }
  };

  const downloadAllClips = async () => {
    if (!job) return;
    setError(null);
    setBatchSaveNotice(null);
    setSavingBatch(true);
    try {
      const res = await fetch(`${API}/api/clips/${job.id}/save-all`, {
        method: 'POST',
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(
          body.detail || `Failed to download clips (${res.status})`,
        );
      }
      const data: { saved_dir: string; count: number; clips: string[] } =
        await res.json();
      setJob((prev) =>
        prev && prev.id === job.id ? { ...prev, clips: data.clips } : prev,
      );
      setBatchSaveNotice(`Downloaded ${data.count} clips to ${data.saved_dir}`);
      void refreshJobs();
    } catch (err: any) {
      setError(err.message || 'Failed to download all clips');
    } finally {
      setSavingBatch(false);
    }
  };

  const browseOutputDir = async () => {
    setError(null);
    setBrowsingOutputDir(true);
    try {
      const picked = await pickSystemGameplay('folder');
      if (picked.length > 0) {
        setOutputDir(picked[0]);
      }
    } catch (err: any) {
      setError(err.message || 'Failed to choose export folder');
    } finally {
      setBrowsingOutputDir(false);
    }
  };

  const saveBatchToFolder = async () => {
    if (!job) return;
    setError(null);
    setBatchSaveNotice(null);
    setSavingBatch(true);
    try {
      const picked = await pickSystemGameplay('folder');
      if (picked.length === 0) return;
      const fd = new FormData();
      fd.append('target_dir', picked[0]);
      const res = await fetch(`${API}/api/clips/${job.id}/save-all`, {
        method: 'POST',
        body: fd,
      });
      if (!res.ok) {
        const body = await res.json().catch(() => ({}));
        throw new Error(body.detail || `Failed to save batch (${res.status})`);
      }
      const data: { saved_dir: string; count: number; clips: string[] } =
        await res.json();
      setJob((prev) =>
        prev && prev.id === job.id ? { ...prev, clips: data.clips } : prev,
      );
      setBatchSaveNotice(`Saved ${data.count} clips to ${data.saved_dir}`);
      void refreshJobs();
    } catch (err: any) {
      setError(err.message || 'Failed to save all clips');
    } finally {
      setSavingBatch(false);
    }
  };

  const getClipFolderLabel = (activeJob: ClipJob) => {
    const exportedClip = activeJob.clips?.find((c) => !isStagedClipPath(c));
    if (exportedClip) {
      const idx = Math.max(
        exportedClip.lastIndexOf('\\'),
        exportedClip.lastIndexOf('/'),
      );
      if (idx > 0) return exportedClip.slice(0, idx);
    }
    return outputDir.trim() || 'D:\\V AI\\backend\\output';
  };

  const formatTime = (seconds: number) => {
    const mins = Math.floor(seconds / 60);
    const secs = Math.floor(seconds % 60);
    return `${mins}:${secs.toString().padStart(2, '0')}`;
  };

  const formatBytes = (bytes: number) => {
    if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(2)} GB`;
    if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
    return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  };

  const formatJobSource = (item: ClipJob) => {
    const raw = item.source_video_path || '';
    if (!raw) return 'Stream VOD Job';
    const name = (raw.split(/[\\/]/).pop() || raw).replace(
      /^[0-9a-f]{8,32}_/i,
      '',
    );
    const extraCount = item.input?.extra_file_paths?.length || 0;
    return extraCount > 0 ? `${name} (+${extraCount} more)` : name;
  };

  const hasExternalGameplay =
    selectedGameplayPaths.length > 0 ||
    gameplayPool.length > 0 ||
    Boolean(gameplayFolder.trim());

  const updateRangeBound = (
    bound: 'start' | 'end',
    part: 'h' | 'm' | 's',
    rawVal: string,
  ) => {
    const setter =
      bound === 'start' ? setClipRangeStartSec : setClipRangeEndSec;
    if (rawVal === '') {
      setter(null);
      return;
    }
    const num = Math.max(0, Number(rawVal) || 0);
    const current = bound === 'start' ? clipRangeStartSec : clipRangeEndSec;
    const parts = splitHmsParts(current);
    const nh = part === 'h' ? num : (parts.h ?? 0);
    const nm = part === 'm' ? num : (parts.m ?? 0);
    const ns = part === 's' ? num : (parts.s ?? 0);
    const nextSec = nh * 3600 + nm * 60 + ns;
    setter(nextSec);
    if (
      bound === 'start' &&
      clipRangeEndSec !== null &&
      clipRangeEndSec <= nextSec
    ) {
      setClipRangeEndSec(nextSec + 1800);
    }
  };

  const applyEndSpanMinutes = (minutes: number) => {
    const base = clipRangeStartSec ?? 0;
    if (clipRangeStartSec === null) {
      setClipRangeStartSec(0);
    }
    setClipRangeEndSec(base + minutes * 60);
  };

  const applyPreset = (preset: 'gaming' | 'external') => {
    setActivePreset(preset);
    if (preset === 'gaming') {
      setMinDuration(15);
      setMaxDuration(45);
      setTargetCount(10);
      setEnableFacecam(true);
      setEnableHookBanner(true);
      setEnableEmojis(true);
      setEnableSubtitles(false);
    } else {
      setMinDuration(15);
      setMaxDuration(45);
      setTargetCount(10);
      setEnableFacecam(true);
      setEnableHookBanner(true);
      setEnableEmojis(true);
      setEnableSubtitles(true);
      setSubtitleStyle('word_pop');
    }
  };

  const detectUrlPlatform = (rawUrl: string) => {
    const lower = rawUrl.trim().toLowerCase();
    if (!lower) return null;
    if (lower.includes('youtube.com') || lower.includes('youtu.be')) {
      return 'YouTube';
    }
    if (lower.includes('twitch.tv')) return 'Twitch';
    if (lower.includes('kick.com')) return 'Kick';
    return 'VOD Link';
  };

  const filteredJobs = recentJobs.filter((item) => {
    const q = jobSearch.trim().toLowerCase();
    if (!q) return true;
    return (
      item.id.toLowerCase().includes(q) ||
      formatJobSource(item).toLowerCase().includes(q) ||
      item.status.toLowerCase().includes(q)
    );
  });

  const formatBytesCompact = (bytes?: number | null): string => {
    if (!bytes || bytes <= 0) return '0 MB';
    if (bytes >= 1024 * 1024 * 1024) {
      return `${(bytes / (1024 * 1024 * 1024)).toFixed(2)} GB`;
    }
    return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  };

  const getPipelineStages = (activeJob: ClipJob) => {
    const p = activeJob.progress || 0;
    const step = (activeJob.current_step || '').toLowerCase();
    const isDone = activeJob.status === 'completed';
    const isErr =
      activeJob.status === 'failed' || activeJob.status === 'interrupted';
    const labels = [
      'Media & Audio',
      'Whisper CUDA',
      activeJob.status === 'awaiting_transcript' || step === 'transcript_ready'
        ? 'TXT Moments'
        : 'AI Moments',
      step === 'fetching_sections' ? '1080p Clip Fetch' : 'NVENC 9:16 Render',
    ];
    const thresholds = [0.15, 0.45, 0.72, 0.99];
    return labels.map((label, idx) => {
      if (isDone) return { label, state: 'done' as const };
      if (
        idx === 3 &&
        (step === 'fetching_sections' || step === 'assembling')
      ) {
        return !isErr && p < 0.99
          ? { label, state: 'active' as const }
          : {
              label,
              state: p >= 0.99 ? ('done' as const) : ('pending' as const),
            };
      }
      const doneCut = thresholds[idx];
      const prevCut = idx === 0 ? 0 : thresholds[idx - 1];
      if (p >= doneCut) return { label, state: 'done' as const };
      if (!isErr && p >= prevCut) return { label, state: 'active' as const };
      return { label, state: 'pending' as const };
    });
  };

  const computeEtaSummary = (
    activeJob: ClipJob,
    sample: EtaSample | undefined,
    currentNowMs: number,
  ) => {
    if (activeJob.status === 'paused') {
      return {
        isActive: false,
        etaLabel: 'Paused',
        elapsedLabel: null,
        sidebarEta: 'Paused',
      };
    }
    if (SSE_SETTLE_STATUSES.has(activeJob.status)) {
      if (activeJob.status === 'awaiting_transcript') {
        return {
          isActive: false,
          etaLabel: 'Transcript ready · Import TXT',
          elapsedLabel: null,
          sidebarEta: 'Transcript',
        };
      }
      if (activeJob.status === 'awaiting_review') {
        return {
          isActive: false,
          etaLabel: 'Awaiting your review',
          elapsedLabel: null,
          sidebarEta: 'Review',
        };
      }
      if (
        activeJob.status === 'completed' ||
        activeJob.status === 'partially_completed'
      ) {
        if (sample?.finishedAtMs && sample.runStartMs) {
          const totalSec = Math.max(
            1,
            Math.round((sample.finishedAtMs - sample.runStartMs) / 1000),
          );
          return {
            isActive: false,
            etaLabel: `Exported in ${formatDurationCompact(totalSec)}`,
            elapsedLabel: null,
            sidebarEta: null,
          };
        }
        if (activeJob.created_at && activeJob.updated_at) {
          const cMs = Date.parse(activeJob.created_at);
          const uMs = Date.parse(activeJob.updated_at);
          const diffSec = Math.round((uMs - cMs) / 1000);
          if (diffSec >= 1 && diffSec < 6 * 3600) {
            return {
              isActive: false,
              etaLabel: `Exported in ${formatDurationCompact(diffSec)}`,
              elapsedLabel: null,
              sidebarEta: null,
            };
          }
        }
      }
      return {
        isActive: false,
        etaLabel: null,
        elapsedLabel: null,
        sidebarEta: null,
      };
    }

    const p = Math.max(0, Math.min(0.999, activeJob.progress || 0));
    const runStartMs = sample?.runStartMs ?? currentNowMs;
    const elapsedSec = Math.max(
      0,
      Math.round((currentNowMs - runStartMs) / 1000),
    );
    const elapsedLabel =
      elapsedSec > 0 ? `Elapsed ${formatDurationCompact(elapsedSec)}` : null;

    if (!sample || p < 0.06) {
      return {
        isActive: true,
        etaLabel: 'Est. time left: Estimating...',
        elapsedLabel,
        sidebarEta: null,
      };
    }

    if (p >= 0.95) {
      return {
        isActive: true,
        etaLabel: 'Finalizing export...',
        elapsedLabel,
        sidebarEta: 'Finalizing',
      };
    }

    const sinceUpdateSec = Math.max(
      0,
      (currentNowMs - sample.lastUpdateMs) / 1000,
    );
    let etaSec: number;

    if (
      sample.renderStartMs !== null &&
      sample.renderStartPct !== null &&
      p - sample.renderStartPct >= 0.015
    ) {
      const dpRender = p - sample.renderStartPct;
      const dtRenderAtTick = Math.max(
        1,
        (sample.lastUpdateMs - sample.renderStartMs) / 1000,
      );
      const renderRate = dpRender / dtRenderAtTick;
      const remAtTick = (1 - p) / Math.max(0.0001, renderRate);
      etaSec = Math.max(
        2,
        Math.min(4 * 3600, Math.round(remAtTick - sinceUpdateSec * 0.75)),
      );
    } else {
      const totalDtAtTick = Math.max(
        1.5,
        (sample.lastUpdateMs - sample.runStartMs) / 1000,
      );
      const globalRate = p / totalDtAtTick;
      const blendedRate = sample.smoothedRate
        ? globalRate * 0.65 + sample.smoothedRate * 0.35
        : globalRate;
      const remAtTick = (1 - p) / Math.max(0.0001, blendedRate);
      etaSec = Math.max(
        3,
        Math.min(4 * 3600, Math.round(remAtTick - sinceUpdateSec * 0.65)),
      );
    }

    const compact = formatDurationCompact(etaSec);
    return {
      isActive: true,
      etaLabel: `Est. time left: ~${compact}`,
      elapsedLabel,
      sidebarEta: `~${compact} left`,
    };
  };

  const activeJobEta = job
    ? computeEtaSummary(job, etaSamples[job.id], nowMs)
    : null;

  return (
    <div className="desktop-shell">
      {introStage !== 'done' && (
        <div
          className={`welcome-splash ${introStage}`}
          role="dialog"
          aria-label="Welcome to VELOCITY AI"
        >
          <div className="welcome-orb orb-a" aria-hidden="true" />
          <div className="welcome-orb orb-b" aria-hidden="true" />
          <div className="welcome-center">
            <div className="welcome-emblem">
              <span className="welcome-pulse-ring" aria-hidden="true" />
              <span className="welcome-logo-tile" aria-hidden="true">
                <svg
                  width="34"
                  height="34"
                  viewBox="0 0 24 24"
                  fill="currentColor"
                >
                  <path d="M13 2L4.5 13.5H11L10 22L19.5 10.5H13L13 2Z" />
                </svg>
              </span>
            </div>
            <span className="welcome-kicker">Welcome to</span>
            <h1 className="welcome-brand">VELOCITY AI</h1>
            <p className="welcome-sub">AI Stream Clipping Studio</p>
            <div className="welcome-loader-track" aria-hidden="true">
              <div className="welcome-loader-bar" />
            </div>
          </div>
        </div>
      )}
      {introStage === 'done' &&
        backendOnline === true &&
        authStatus.checked &&
        !authStatus.allowed && (
          <div
            className="auth-gate-backdrop"
            role="dialog"
            aria-label="Sign in to VELOCITY AI"
          >
            <div className="auth-card">
              <div className="auth-brand-row">
                <span className="titlebar-logo" aria-hidden="true">
                  <svg
                    width="14"
                    height="14"
                    viewBox="0 0 24 24"
                    fill="currentColor"
                  >
                    <path d="M13 2L4.5 13.5H11L10 22L19.5 10.5H13L13 2Z" />
                  </svg>
                </span>
                <div>
                  <h2>VELOCITY AI</h2>
                  <p>
                    {authMode === 'login'
                      ? 'Sign in once — stays logged in automatically'
                      : 'Request friend access (Admin approval required)'}
                  </p>
                </div>
              </div>

              <div className="auth-tabs">
                <button
                  type="button"
                  className={authMode === 'login' ? 'active' : ''}
                  onClick={() => {
                    setAuthMode('login');
                    setAuthError(null);
                  }}
                >
                  Sign In
                </button>
                <button
                  type="button"
                  className={authMode === 'signup' ? 'active' : ''}
                  onClick={() => {
                    setAuthMode('signup');
                    setAuthError(null);
                  }}
                >
                  Create Account
                </button>
              </div>

              <form
                className="auth-form"
                onSubmit={(e) => void submitAuthForm(e)}
              >
                <label className="field-label">
                  Email
                  <input
                    className="field-input"
                    type="email"
                    required
                    placeholder="you@gmail.com"
                    value={authEmail}
                    onChange={(e) => setAuthEmail(e.target.value)}
                  />
                </label>
                <label className="field-label">
                  Password
                  <input
                    className="field-input"
                    type="password"
                    required
                    placeholder="••••••••"
                    value={authPassword}
                    onChange={(e) => setAuthPassword(e.target.value)}
                  />
                </label>

                {authError && <div className="alert-error">{authError}</div>}
                {!authError && authStatus.error && (
                  <div className="alert-error">{authStatus.error}</div>
                )}
                {authNotice && (
                  <div className="notice-banner">{authNotice}</div>
                )}

                <button
                  type="submit"
                  className="btn-primary auth-submit-btn"
                  disabled={authBusy}
                >
                  {authBusy
                    ? 'Checking access...'
                    : authMode === 'login'
                      ? 'Sign In & Unlock Studio'
                      : 'Create Pending Account'}
                </button>
              </form>

              <div className="auth-footer-meta">
                <span>Device ID: {authStatus.device_id || 'detecting...'}</span>
                <div style={{ display: 'inline-flex', gap: 6 }}>
                  {window.velocityDesktop?.installUpdate && (
                    <button
                      type="button"
                      className="section-clear-btn"
                      disabled={authBusy || installingUpdate}
                      onClick={() => void handleInstallUpdate()}
                    >
                      {installingUpdate ? 'Updating...' : 'Install Update'}
                    </button>
                  )}
                  <button
                    type="button"
                    className="section-clear-btn"
                    disabled={authBusy}
                    onClick={() => void refreshAuthStatus()}
                  >
                    Recheck
                  </button>
                </div>
              </div>
            </div>
          </div>
        )}
      <header className="desktop-titlebar">
        <div className="titlebar-left">
          <span className="titlebar-logo" aria-hidden="true">
            <svg width="12" height="12" viewBox="0 0 24 24" fill="currentColor">
              <path d="M13 2L4.5 13.5H11L10 22L19.5 10.5H13L13 2Z" />
            </svg>
          </span>
          <span className="titlebar-appname">VELOCITY AI</span>
          <span className="titlebar-tag">Studio</span>
        </div>

        <div className="titlebar-right">
          <span className="engine-badge">1080×1920 NVENC</span>
          {backendOnline === false && window.velocityDesktop?.restartEngine && (
            <button
              type="button"
              className="titlebar-action-btn"
              disabled={restartingEngine}
              onClick={() => void handleRestartEngine()}
            >
              {restartingEngine ? 'Starting...' : 'Restart Engine'}
            </button>
          )}
          <span
            className={`engine-badge ${
              backendOnline === false ? 'offline' : 'online'
            }`}
          >
            <span className="pulse-dot" />
            {backendOnline === false
              ? 'Engine Offline'
              : backendOnline === true
                ? 'Engine Ready'
                : 'Connecting...'}
          </span>
        </div>
      </header>

      <div className="desktop-body">
        <aside className="studio-sidebar">
          <nav className="nav-stack" aria-label="Studio Navigation">
            <button
              type="button"
              className={`nav-item ${activeTab === 'create' ? 'active' : ''}`}
              onClick={() => setActiveTab('create')}
            >
              <span className="nav-item-left">
                <svg
                  width="16"
                  height="16"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2.2"
                >
                  <line x1="12" y1="5" x2="12" y2="19" />
                  <line x1="5" y1="12" x2="19" y2="12" />
                </svg>
                New Clipping Job
              </span>
            </button>

            <button
              type="button"
              className={`nav-item ${
                activeTab === 'workspace' ? 'active' : ''
              }`}
              onClick={() => setActiveTab('workspace')}
            >
              <span className="nav-item-left">
                <svg
                  width="16"
                  height="16"
                  viewBox="0 0 24 24"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="2"
                >
                  <polygon points="23 7 16 12 23 17 23 7" />
                  <rect x="1" y="5" width="15" height="14" rx="2" ry="2" />
                </svg>
                Clips &amp; Progress
              </span>
              {job && (
                <span className="nav-count">{job.clips?.length || 0}</span>
              )}
            </button>

            {authStatus.role === 'admin' && (
              <button
                type="button"
                className={`nav-item ${activeTab === 'admin' ? 'active' : ''}`}
                onClick={() => setActiveTab('admin')}
              >
                <span className="nav-item-left">
                  <svg
                    width="16"
                    height="16"
                    viewBox="0 0 24 24"
                    fill="none"
                    stroke="currentColor"
                    strokeWidth="2"
                  >
                    <path d="M17 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2" />
                    <circle cx="9" cy="7" r="4" />
                    <path d="M23 21v-2a4 4 0 0 0-3-3.87" />
                    <path d="M16 3.13a4 4 0 0 1 0 7.75" />
                  </svg>
                  Admin Access
                </span>
                <span className="nav-count">{adminUsers.length || ''}</span>
              </button>
            )}
          </nav>

          <div className="sidebar-divider" />

          <div className="sidebar-section-head">
            <span>Recent Jobs ({recentJobs.length})</span>
            <button
              type="button"
              className="icon-btn"
              title="Refresh jobs"
              onClick={() => void refreshJobs()}
            >
              <svg
                width="14"
                height="14"
                viewBox="0 0 24 24"
                fill="none"
                stroke="currentColor"
                strokeWidth="2"
              >
                <polyline points="23 4 23 10 17 10" />
                <polyline points="1 20 1 14 7 14" />
                <path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15" />
              </svg>
            </button>
          </div>

          <div className="sidebar-search">
            <svg
              width="13"
              height="13"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
            >
              <circle cx="11" cy="11" r="8" />
              <line x1="21" y1="21" x2="16.65" y2="16.65" />
            </svg>
            <input
              type="text"
              placeholder="Filter jobs..."
              value={jobSearch}
              onChange={(e) => setJobSearch(e.target.value)}
            />
          </div>

          <div className="sidebar-jobs">
            {filteredJobs.length === 0 ? (
              <div className="muted-note" style={{ padding: '8px 10px' }}>
                {recentJobs.length === 0 ? 'No jobs yet' : 'No matching jobs'}
              </div>
            ) : (
              filteredJobs.map((item) => {
                const liveItem = job?.id === item.id ? job : item;
                const itemEta = computeEtaSummary(
                  liveItem,
                  etaSamples[liveItem.id],
                  nowMs,
                );
                return (
                  <div
                    key={item.id}
                    className={`job-nav-item ${
                      job?.id === item.id && activeTab === 'workspace'
                        ? 'active'
                        : ''
                    }`}
                  >
                    <button
                      type="button"
                      className="job-nav-main"
                      onClick={() => void loadJob(item.id)}
                      title={item.source_video_path || item.id}
                    >
                      <span className="job-nav-title">
                        <span className={`status-dot ${liveItem.status}`} />
                        <span className="job-nav-source">
                          {formatJobSource(item)}
                        </span>
                      </span>
                      <span className="job-nav-sub">
                        <span>{item.id}</span>
                        <span>·</span>
                        <span>
                          {liveItem.status === 'awaiting_transcript'
                            ? 'Transcript · Import TXT'
                            : liveItem.status === 'awaiting_review'
                              ? `${liveItem.moments?.length || 0} moments · Review`
                              : liveItem.status === 'cancelled'
                                ? 'Cancelled'
                                : !TERMINAL_STATUSES.has(liveItem.status)
                                  ? `${Math.round((liveItem.progress || 0) * 100)}%${
                                      itemEta.sidebarEta
                                        ? ` · ${itemEta.sidebarEta}`
                                        : ''
                                    }`
                                  : `${item.clips?.length || 0} clips`}
                        </span>
                      </span>
                    </button>
                    {TERMINAL_STATUSES.has(liveItem.status) && (
                      <button
                        type="button"
                        className="icon-btn danger"
                        title="Delete job"
                        onClick={() => void deleteJob(item.id)}
                      >
                        <svg
                          width="13"
                          height="13"
                          viewBox="0 0 24 24"
                          fill="none"
                          stroke="currentColor"
                          strokeWidth="2"
                        >
                          <line x1="18" y1="6" x2="6" y2="18" />
                          <line x1="6" y1="6" x2="18" y2="18" />
                        </svg>
                      </button>
                    )}
                  </div>
                );
              })
            )}
          </div>

          <div className="sidebar-footer">
            {authStatus.allowed && (
              <div className="account-footer-row">
                <div className="account-chip">
                  <span className="badge">
                    {authStatus.role === 'admin' ? 'ADMIN' : 'MEMBER'}
                  </span>
                  <span
                    className="account-email"
                    title={authStatus.email || ''}
                  >
                    {authStatus.email || 'Signed in'}
                  </span>
                </div>
                <button
                  type="button"
                  className="section-clear-btn"
                  onClick={() => void handleLogout()}
                >
                  Sign Out
                </button>
              </div>
            )}
            <strong>Export Save Folder</strong>
            <span>{outputDir.trim() || 'Default output folder'}</span>
            {window.velocityDesktop?.installUpdate && (
              <button
                type="button"
                className="btn-outline"
                style={{
                  marginTop: 8,
                  width: '100%',
                  justifyContent: 'center',
                }}
                disabled={installingUpdate}
                onClick={() => void handleInstallUpdate()}
                title="Select a .exe setup or .zip update file from Admin"
              >
                {installingUpdate
                  ? 'Starting Update...'
                  : 'Install Update (.exe / .zip)'}
              </button>
            )}
          </div>
        </aside>

        <main className="studio-main">
          {activeTab === 'admin' && authStatus.role === 'admin' ? (
            <>
              <div className="view-header">
                <div>
                  <h1>Admin Friend Access</h1>
                  <p>
                    Create, pause, block, or reset PC locks for friends using
                    VELOCITY AI.
                  </p>
                </div>
                <button
                  type="button"
                  className="btn-outline"
                  disabled={adminBusy}
                  onClick={() => void refreshAdminUsers()}
                >
                  {adminBusy ? 'Refreshing...' : 'Refresh List'}
                </button>
              </div>

              {adminNotice && (
                <div className="notice-banner" style={{ marginBottom: 14 }}>
                  {adminNotice}
                </div>
              )}

              <div className="admin-grid">
                <section className="studio-card">
                  <div className="card-head">
                    <span className="step-pill">ADD FRIEND</span>
                    <div className="card-title">Grant New Friend Access</div>
                  </div>
                  <form
                    className="auth-form"
                    onSubmit={(e) => void handleAddFriend(e)}
                  >
                    <label className="field-label">
                      Friend Email
                      <input
                        className="field-input"
                        type="email"
                        required
                        placeholder="friend@gmail.com"
                        value={newFriendEmail}
                        onChange={(e) => setNewFriendEmail(e.target.value)}
                      />
                    </label>
                    <label className="field-label">
                      Temporary Password (min 6 chars)
                      <input
                        className="field-input"
                        type="text"
                        required
                        minLength={6}
                        placeholder="e.g. Velocity@2026"
                        value={newFriendPassword}
                        onChange={(e) => setNewFriendPassword(e.target.value)}
                      />
                    </label>
                    <label className="field-label">
                      Max Allowed PCs
                      <select
                        className="field-select"
                        value={String(newFriendMaxDevices)}
                        onChange={(e) =>
                          setNewFriendMaxDevices(Number(e.target.value))
                        }
                      >
                        <option value="1">1 PC (Strict Anti-Share)</option>
                        <option value="2">2 PCs</option>
                        <option value="3">3 PCs</option>
                      </select>
                    </label>
                    <button
                      type="submit"
                      className="btn-primary auth-submit-btn"
                      disabled={adminBusy}
                    >
                      {adminBusy ? 'Adding...' : 'Add & Activate Friend'}
                    </button>
                  </form>
                </section>

                <section className="studio-card">
                  <div className="card-head">
                    <span className="step-pill">
                      USERS ({adminUsers.length})
                    </span>
                    <div className="card-title">Manage Friend Access</div>
                  </div>
                  <div className="admin-users-list">
                    {adminUsers.length === 0 ? (
                      <div className="empty-state">
                        No users loaded yet. Click Refresh List.
                      </div>
                    ) : (
                      adminUsers.map((u) => {
                        const isSelf = u.id === authStatus.user_id;
                        const devCount = Array.isArray(u.device_ids)
                          ? u.device_ids.length
                          : 0;
                        return (
                          <div key={u.id} className="admin-user-row">
                            <div className="admin-user-info">
                              <div className="admin-user-top">
                                <strong>{u.email}</strong>
                                <span
                                  className={`status-pill ${
                                    u.is_active ? 'completed' : 'failed'
                                  }`}
                                >
                                  {u.is_active ? 'Active' : 'Blocked'}
                                </span>
                                <span className="badge">{u.role}</span>
                              </div>
                              <div className="muted-note">
                                Linked PCs: {devCount} / {u.max_devices} ·{' '}
                                {u.last_seen_at
                                  ? `Last active ${new Date(u.last_seen_at).toLocaleString()}`
                                  : 'Never logged in yet'}
                              </div>
                            </div>
                            {!isSelf && (
                              <div className="admin-user-actions">
                                <button
                                  type="button"
                                  className={`btn-outline ${
                                    u.is_active ? 'btn-danger-ghost' : ''
                                  }`}
                                  disabled={adminBusy}
                                  onClick={() =>
                                    void handleUpdateFriend(u.id, {
                                      is_active: !u.is_active,
                                    })
                                  }
                                >
                                  {u.is_active ? 'Block' : 'Allow'}
                                </button>
                                <button
                                  type="button"
                                  className="btn-outline"
                                  disabled={adminBusy || devCount === 0}
                                  title="Clear linked PC so friend can sign in on a new computer"
                                  onClick={() =>
                                    void handleUpdateFriend(u.id, {
                                      reset_devices: true,
                                    })
                                  }
                                >
                                  Reset PC
                                </button>
                                <button
                                  type="button"
                                  className="icon-btn danger"
                                  title="Remove friend"
                                  disabled={adminBusy}
                                  onClick={() =>
                                    void handleDeleteFriend(u.id, u.email)
                                  }
                                >
                                  ×
                                </button>
                              </div>
                            )}
                          </div>
                        );
                      })
                    )}
                  </div>
                </section>
              </div>
            </>
          ) : activeTab === 'create' ? (
            <>
              <div className="view-header">
                <div>
                  <h1>Create Stream Clips</h1>
                  <p>
                    Configure your stream source, AI workflow, vertical layout,
                    and real-time overlays.
                  </p>
                </div>
                <div className="studio-hero-chips">
                  <span
                    className={`hero-stat-pill ${
                      transcribeFirstMode ? 'emerald' : 'accent'
                    }`}
                  >
                    {transcribeFirstMode
                      ? 'Workflow · Transcript → TXT'
                      : 'Workflow · Full Auto AI'}
                  </span>
                  <span className="hero-stat-pill">
                    {activePreset === 'external' || enableFacecam
                      ? 'Layout · 50/50 Split'
                      : 'Layout · Center Fit'}
                  </span>
                  <span className="hero-stat-pill accent">1080×1920 9:16</span>
                </div>
              </div>

              <div className="preset-bar">
                <span className="preset-label">Quick Presets</span>
                <button
                  type="button"
                  className={`preset-pill ${
                    activePreset === 'gaming' ? 'active' : ''
                  }`}
                  onClick={() => applyPreset('gaming')}
                >
                  <span>Gaming 50/50 Split</span>
                  <span className="preset-pill-sub">Facecam + Stream</span>
                </button>
                <button
                  type="button"
                  className={`preset-pill ${
                    activePreset === 'external' ? 'active' : ''
                  }`}
                  onClick={() => applyPreset('external')}
                >
                  <span>External Gameplay + Word Pop</span>
                  <span className="preset-pill-sub">Corner Cam + Pool</span>
                </button>
              </div>

              <div className="create-workbench">
                <div className="panel-stack">
                  <section className="studio-card">
                    <div className="card-head">
                      <div className="card-title">
                        <svg
                          width="16"
                          height="16"
                          viewBox="0 0 24 24"
                          fill="none"
                          stroke="currentColor"
                          strokeWidth="2"
                        >
                          <path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z" />
                          <polyline points="14 2 14 8 20 8" />
                        </svg>
                        Source Video
                      </div>
                      <span className="engine-pill-mini">
                        CUDA · {ollamaModel}
                      </span>
                    </div>

                    <div className="segmented-tabs">
                      <button
                        type="button"
                        className={sourceType === 'local' ? 'active' : ''}
                        onClick={() => setSourceType('local')}
                      >
                        <svg
                          width="14"
                          height="14"
                          viewBox="0 0 24 24"
                          fill="none"
                          stroke="currentColor"
                          strokeWidth="2"
                        >
                          <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
                          <polyline points="17 8 12 3 7 8" />
                          <line x1="12" y1="3" x2="12" y2="15" />
                        </svg>
                        Local Video
                      </button>
                      <button
                        type="button"
                        className={sourceType === 'url' ? 'active' : ''}
                        onClick={() => setSourceType('url')}
                      >
                        <svg
                          width="14"
                          height="14"
                          viewBox="0 0 24 24"
                          fill="none"
                          stroke="currentColor"
                          strokeWidth="2"
                        >
                          <path d="M10 13a5 5 0 0 0 7.54.54l3-3a5 5 0 0 0-7.07-7.07l-1.72 1.71" />
                          <path d="M14 11a5 5 0 0 0-7.54-.54l-3 3a5 5 0 0 0 7.07 7.07l1.71-1.71" />
                        </svg>
                        VOD URL (1080p)
                      </button>
                    </div>

                    {sourceType === 'local' ? (
                      <div className="url-input-wrap">
                        {window.velocityDesktop?.pickSourceVideo ? (
                          <button
                            type="button"
                            className={`dropzone ${draggingFile ? 'dragging' : ''} ${
                              localVideos.length > 0 ? 'has-file' : ''
                            }`}
                            onClick={() => void browseSourceVideo()}
                            onDragOver={(e) => {
                              e.preventDefault();
                              setDraggingFile(true);
                            }}
                            onDragLeave={() => setDraggingFile(false)}
                            onDrop={handleFileDrop}
                          >
                            <div className="dropzone-icon" aria-hidden="true">
                              <svg
                                width="18"
                                height="18"
                                viewBox="0 0 24 24"
                                fill="none"
                                stroke="currentColor"
                                strokeWidth="2"
                              >
                                {localVideos.length > 0 ? (
                                  <polyline points="20 6 9 17 4 12" />
                                ) : (
                                  <>
                                    <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
                                    <polyline points="17 8 12 3 7 8" />
                                    <line x1="12" y1="3" x2="12" y2="15" />
                                  </>
                                )}
                              </svg>
                            </div>
                            <span className="dropzone-title">
                              {localVideos.length === 1
                                ? localVideos[0].name
                                : localVideos.length > 1
                                  ? `${localVideos.length} / ${MAX_LOCAL_VIDEOS} videos queued`
                                  : `Drop up to ${MAX_LOCAL_VIDEOS} videos here or click to browse`}
                            </span>
                            <span className="dropzone-sub">
                              {localVideos.length > 0
                                ? `Click or drop to add more (${localVideos.length}/${MAX_LOCAL_VIDEOS} max · 0-copy disk read)`
                                : `Supports MP4, MKV, MOV, WEBM (up to ${MAX_LOCAL_VIDEOS} videos at once)`}
                            </span>
                          </button>
                        ) : (
                          <label
                            className={`dropzone ${draggingFile ? 'dragging' : ''} ${
                              localVideos.length > 0 ? 'has-file' : ''
                            }`}
                            onDragOver={(e) => {
                              e.preventDefault();
                              setDraggingFile(true);
                            }}
                            onDragLeave={() => setDraggingFile(false)}
                            onDrop={handleFileDrop}
                          >
                            <input
                              className="hidden-file-input"
                              type="file"
                              multiple
                              accept=".mp4,.mkv,.mov,.webm"
                              onChange={handleFileChange}
                            />
                            <div className="dropzone-icon" aria-hidden="true">
                              <svg
                                width="18"
                                height="18"
                                viewBox="0 0 24 24"
                                fill="none"
                                stroke="currentColor"
                                strokeWidth="2"
                              >
                                {localVideos.length > 0 ? (
                                  <polyline points="20 6 9 17 4 12" />
                                ) : (
                                  <>
                                    <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
                                    <polyline points="17 8 12 3 7 8" />
                                    <line x1="12" y1="3" x2="12" y2="15" />
                                  </>
                                )}
                              </svg>
                            </div>
                            <span className="dropzone-title">
                              {localVideos.length === 1
                                ? localVideos[0].name
                                : localVideos.length > 1
                                  ? `${localVideos.length} / ${MAX_LOCAL_VIDEOS} videos queued`
                                  : `Drop up to ${MAX_LOCAL_VIDEOS} videos here or click to browse`}
                            </span>
                            <span className="dropzone-sub">
                              {localVideos.length > 0
                                ? `Click or drop to add more (${localVideos.length}/${MAX_LOCAL_VIDEOS} max)`
                                : `Supports MP4, MKV, MOV, WEBM (up to ${MAX_LOCAL_VIDEOS} videos at once)`}
                            </span>
                          </label>
                        )}
                        {localVideos.length > 0 && (
                          <div className="selected-videos-panel">
                            <div className="selected-videos-head">
                              <span>
                                Selected Videos ({localVideos.length}/
                                {MAX_LOCAL_VIDEOS})
                              </span>
                              <button
                                type="button"
                                className="section-clear-btn"
                                onClick={() => setLocalVideos([])}
                              >
                                Clear All
                              </button>
                            </div>
                            <div className="selected-videos-list">
                              {localVideos.map((vid, idx) => (
                                <div
                                  key={vid.id}
                                  className="selected-video-row"
                                >
                                  <span
                                    className="selected-video-name"
                                    title={vid.path || vid.name}
                                  >
                                    {idx + 1}. {vid.name}
                                  </span>
                                  <span className="selected-video-meta">
                                    {vid.path
                                      ? '0-copy'
                                      : vid.size
                                        ? formatBytes(vid.size)
                                        : ''}
                                    <button
                                      type="button"
                                      className="icon-btn danger"
                                      title="Remove video"
                                      onClick={() => removeLocalVideo(vid.id)}
                                    >
                                      ×
                                    </button>
                                  </span>
                                </div>
                              ))}
                            </div>
                          </div>
                        )}
                        <label
                          className={`switch-card ${
                            localKickLayerEnabled ? 'on' : ''
                          }`}
                        >
                          <span className="switch-text">
                            <span className="switch-title">
                              Kick Streamer Layer
                            </span>
                            <span className="switch-desc">
                              {localKickLayerEnabled
                                ? 'Show selected Kick streamer banner below caption'
                                : 'Off (turn on to select streamer banner below caption)'}
                            </span>
                          </span>
                          <span className="switch-control">
                            <input
                              type="checkbox"
                              checked={localKickLayerEnabled}
                              onChange={(e) =>
                                setLocalKickLayerEnabled(e.target.checked)
                              }
                            />
                            <span className="switch-slider" />
                          </span>
                        </label>
                        {localKickLayerEnabled && (
                          <label className="field-label kick-layer-field">
                            Kick Streamer Layer (Below Caption)
                            <select
                              className="field-select"
                              value={localKickLayerStreamer}
                              onChange={(e) =>
                                setLocalKickLayerStreamer(e.target.value)
                              }
                            >
                              {KICK_STREAMER_LAYERS.map((s) => (
                                <option key={s.value} value={s.value}>
                                  {s.label}
                                </option>
                              ))}
                            </select>
                          </label>
                        )}
                      </div>
                    ) : (
                      <div className="url-input-wrap">
                        <div className="url-box">
                          <svg
                            width="15"
                            height="15"
                            viewBox="0 0 24 24"
                            fill="none"
                            stroke="currentColor"
                            strokeWidth="2"
                          >
                            <circle cx="12" cy="12" r="10" />
                            <line x1="2" y1="12" x2="22" y2="12" />
                            <path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z" />
                          </svg>
                          <input
                            type="text"
                            placeholder="Paste YouTube, Twitch, or Kick VOD URL (1080p HD)..."
                            value={url}
                            onChange={(e) => {
                              const nextUrl = e.target.value;
                              setUrl(nextUrl);
                              if (!nextUrl.toLowerCase().includes('kick.com')) {
                                setKickStreamerOverlay('');
                              } else {
                                const detected =
                                  inferKickOverlayFromUrl(nextUrl);
                                if (detected) {
                                  setKickStreamerOverlay(detected);
                                }
                              }
                            }}
                          />
                          {detectUrlPlatform(url) && (
                            <span className="platform-chip">
                              {detectUrlPlatform(url)}
                            </span>
                          )}
                        </div>
                        {detectUrlPlatform(url) === 'Kick' && (
                          <label className="field-label kick-layer-field">
                            Kick Streamer Layer (Below Caption)
                            <select
                              className="field-select"
                              value={kickStreamerOverlay}
                              onChange={(e) =>
                                setKickStreamerOverlay(e.target.value)
                              }
                            >
                              <option value="">None (No Streamer Layer)</option>
                              {KICK_STREAMER_LAYERS.map((s) => (
                                <option key={s.value} value={s.value}>
                                  {s.label}
                                </option>
                              ))}
                            </select>
                          </label>
                        )}
                        <span className="muted-note">
                          Cached URLs automatically reuse prior downloads &amp;
                          transcripts.
                        </span>
                      </div>
                    )}

                    <div className="section-range-panel">
                      <div className="section-range-header">
                        <span className="section-range-title">
                          Section Timing (Optional)
                        </span>
                        <div className="section-range-meta">
                          <span className="value-badge">
                            {clipRangeStartSec === null &&
                            clipRangeEndSec === null
                              ? 'Full Stream'
                              : `${formatHmsClock(clipRangeStartSec ?? 0)} → ${
                                  clipRangeEndSec !== null
                                    ? formatHmsClock(clipRangeEndSec)
                                    : 'End'
                                }`}
                          </span>
                          {(clipRangeStartSec !== null ||
                            clipRangeEndSec !== null) && (
                            <button
                              type="button"
                              className="section-clear-btn"
                              onClick={() => {
                                setClipRangeStartSec(null);
                                setClipRangeEndSec(null);
                              }}
                            >
                              Reset
                            </button>
                          )}
                        </div>
                      </div>

                      <div className="section-presets-row">
                        <button
                          type="button"
                          className={`section-preset-chip ${
                            clipRangeStartSec === null &&
                            clipRangeEndSec === null
                              ? 'active'
                              : ''
                          }`}
                          onClick={() => {
                            setClipRangeStartSec(null);
                            setClipRangeEndSec(null);
                          }}
                        >
                          Full Stream
                        </button>
                        {SECTION_PRESETS.map((preset) => {
                          const isActive =
                            clipRangeStartSec === preset.start &&
                            clipRangeEndSec === preset.end;
                          return (
                            <button
                              key={preset.label}
                              type="button"
                              className={`section-preset-chip ${
                                isActive ? 'active' : ''
                              }`}
                              onClick={() => {
                                setClipRangeStartSec(preset.start);
                                setClipRangeEndSec(preset.end);
                              }}
                            >
                              {preset.label}
                            </button>
                          );
                        })}
                      </div>

                      <div className="section-range-row">
                        {(['start', 'end'] as const).map((bound) => {
                          const currentVal =
                            bound === 'start'
                              ? clipRangeStartSec
                              : clipRangeEndSec;
                          const { h, m, s } = splitHmsParts(currentVal);
                          return (
                            <div key={bound} className="section-picker-card">
                              <div className="section-picker-top">
                                <span className="section-picker-label">
                                  {bound === 'start'
                                    ? 'Start Time'
                                    : 'End Time'}
                                </span>
                                {bound === 'end' && (
                                  <div className="section-nudge-row">
                                    {[15, 30, 60].map((mins) => (
                                      <button
                                        key={mins}
                                        type="button"
                                        className="section-nudge-btn"
                                        onClick={() =>
                                          applyEndSpanMinutes(mins)
                                        }
                                        title={`Set End = Start + ${mins === 60 ? '1h' : `${mins}m`}`}
                                      >
                                        +{mins === 60 ? '1h' : `${mins}m`}
                                      </button>
                                    ))}
                                  </div>
                                )}
                              </div>
                              <div className="hms-select-row">
                                <select
                                  aria-label={`${bound} hours`}
                                  className="field-select hms-select"
                                  value={h === null ? '' : String(h)}
                                  onChange={(e) =>
                                    updateRangeBound(bound, 'h', e.target.value)
                                  }
                                >
                                  <option value="">--h</option>
                                  {HOURS_OPTIONS.map((val) => (
                                    <option key={val} value={String(val)}>
                                      {val}h
                                    </option>
                                  ))}
                                </select>
                                <span className="hms-sep">:</span>
                                <select
                                  aria-label={`${bound} minutes`}
                                  className="field-select hms-select"
                                  value={m === null ? '' : String(m)}
                                  onChange={(e) =>
                                    updateRangeBound(bound, 'm', e.target.value)
                                  }
                                >
                                  <option value="">--m</option>
                                  {MINUTE_SECOND_OPTIONS.map((val) => (
                                    <option key={val} value={String(val)}>
                                      {String(val).padStart(2, '0')}m
                                    </option>
                                  ))}
                                </select>
                                <span className="hms-sep">:</span>
                                <select
                                  aria-label={`${bound} seconds`}
                                  className="field-select hms-select"
                                  value={s === null ? '' : String(s)}
                                  onChange={(e) =>
                                    updateRangeBound(bound, 's', e.target.value)
                                  }
                                >
                                  <option value="">--s</option>
                                  {MINUTE_SECOND_OPTIONS.map((val) => (
                                    <option key={val} value={String(val)}>
                                      {String(val).padStart(2, '0')}s
                                    </option>
                                  ))}
                                </select>
                              </div>
                            </div>
                          );
                        })}
                      </div>
                    </div>

                    <div className="gameplay-source-row">
                      {activePreset === 'gaming' ? (
                        <label
                          className={`switch-card ${enableFacecam ? 'on' : ''}`}
                        >
                          <span className="switch-text">
                            <span className="switch-title">
                              50/50 Split Screen
                            </span>
                            <span className="switch-desc">
                              {enableFacecam
                                ? 'Facecam top 50% + gameplay bottom 50%'
                                : 'Centered streamer in middle (no bottom gameplay or top half)'}
                            </span>
                          </span>
                          <span className="switch-control">
                            <input
                              type="checkbox"
                              checked={enableFacecam}
                              onChange={(e) =>
                                setEnableFacecam(e.target.checked)
                              }
                            />
                            <span className="switch-slider" />
                          </span>
                        </label>
                      ) : (
                        <>
                          <label
                            className={`switch-card ${
                              kickFullFrameStreamer ? 'on' : ''
                            }`}
                          >
                            <span className="switch-text">
                              <span className="switch-title">
                                IRL Full-Frame Top
                              </span>
                              <span className="switch-desc">
                                Full streamer frame on top 50% (untick for
                                corner webcam)
                              </span>
                            </span>
                            <span className="switch-control">
                              <input
                                type="checkbox"
                                checked={kickFullFrameStreamer}
                                disabled={attachGameplayOnly}
                                onChange={(e) =>
                                  setKickFullFrameStreamer(e.target.checked)
                                }
                              />
                              <span className="switch-slider" />
                            </span>
                          </label>
                          <label
                            className={`switch-card ${
                              attachGameplayOnly ? 'on' : ''
                            }`}
                          >
                            <span className="switch-text">
                              <span className="switch-title">
                                Attach Gameplay Only (No Cut / No Edit)
                              </span>
                              <span className="switch-desc">
                                Keep uploaded video(s) uncut from start to end
                                on top 50%, add gameplay underneath, and remove
                                Kick logo if present
                              </span>
                            </span>
                            <span className="switch-control">
                              <input
                                type="checkbox"
                                checked={attachGameplayOnly}
                                onChange={(e) =>
                                  setAttachGameplayOnly(e.target.checked)
                                }
                              />
                              <span className="switch-slider" />
                            </span>
                          </label>
                        </>
                      )}
                    </div>

                    {activePreset === 'external' && (
                      <div className="gameplay-pool-panel">
                        <div className="clips-header">
                          <h3>
                            External Bottom Gameplay (
                            {hasExternalGameplay
                              ? `${
                                  selectedGameplayPaths.length +
                                    gameplayPool.length || 1
                                } active`
                              : 'Default: Streamer Gameplay'}
                            )
                          </h3>
                          {hasExternalGameplay && (
                            <button
                              type="button"
                              className="btn-outline btn-danger-ghost"
                              onClick={() => void clearGameplayPool()}
                            >
                              Clear All
                            </button>
                          )}
                        </div>
                        <p className="muted-note">
                          Optional: select or drop gameplay videos/folder to
                          replace the bottom 50% with random muted slices. Leave
                          empty to use the streamer&apos;s own gameplay.
                        </p>

                        <div className="gameplay-picker-row">
                          <button
                            type="button"
                            className="btn-outline primary-soft"
                            disabled={browsingGameplay}
                            onClick={() => void browseGameplayFiles()}
                          >
                            {browsingGameplay
                              ? 'Opening Explorer...'
                              : 'Select Video(s) from PC'}
                          </button>
                          <button
                            type="button"
                            className="btn-outline"
                            disabled={browsingGameplay}
                            onClick={() => void browseGameplayFolder()}
                          >
                            Select Folder from PC
                          </button>
                        </div>

                        <div className="gameplay-pool-inputs">
                          <div className="field-label">
                            <span>Upload Footage</span>
                            <label
                              className={`custom-file-btn ${
                                uploadingGameplay ? 'disabled' : ''
                              }`}
                            >
                              <input
                                className="hidden-file-input"
                                type="file"
                                multiple
                                accept=".mp4,.mkv,.mov,.webm"
                                disabled={uploadingGameplay}
                                onChange={(e) => void handleGameplayUpload(e)}
                              />
                              <span className="custom-file-left">
                                <svg
                                  width="14"
                                  height="14"
                                  viewBox="0 0 24 24"
                                  fill="none"
                                  stroke="currentColor"
                                  strokeWidth="2.2"
                                >
                                  <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4" />
                                  <polyline points="17 8 12 3 7 8" />
                                  <line x1="12" y1="3" x2="12" y2="15" />
                                </svg>
                                {uploadingGameplay
                                  ? 'Uploading...'
                                  : 'Choose Gameplay Files'}
                              </span>
                              {gameplayPool.length > 0 && (
                                <span className="custom-file-tag">
                                  {`${gameplayPool.length} uploaded`}
                                </span>
                              )}
                            </label>
                          </div>
                          <label className="field-label">
                            Or Local Path / Folder
                            <input
                              className="field-input"
                              type="text"
                              placeholder="e.g. D:\Gameplay\gta_30min.mp4"
                              value={gameplayFolder}
                              onChange={(e) =>
                                setGameplayFolder(e.target.value)
                              }
                            />
                          </label>
                        </div>

                        {uploadingGameplay && (
                          <p className="muted-note">
                            Uploading gameplay clips...
                          </p>
                        )}

                        {(selectedGameplayPaths.length > 0 ||
                          gameplayPool.length > 0) && (
                          <div className="gameplay-chip-list">
                            {selectedGameplayPaths.map((p) => {
                              const label = p.split(/[\\/]/).pop() || p;
                              return (
                                <span
                                  key={p}
                                  className="gameplay-chip"
                                  title={p}
                                >
                                  {label}
                                  <button
                                    type="button"
                                    onClick={() =>
                                      removeSelectedGameplayPath(p)
                                    }
                                    title="Remove"
                                  >
                                    ×
                                  </button>
                                </span>
                              );
                            })}
                            {gameplayPool.map((item) => (
                              <span
                                key={item.name}
                                className="gameplay-chip"
                                title={item.path}
                              >
                                {item.name}
                                <button
                                  type="button"
                                  onClick={() =>
                                    void deleteGameplayClip(item.name)
                                  }
                                  title="Remove"
                                >
                                  ×
                                </button>
                              </span>
                            ))}
                          </div>
                        )}
                      </div>
                    )}
                  </section>

                  <section className="studio-card">
                    <div className="card-head">
                      <div className="card-title">
                        <svg
                          width="16"
                          height="16"
                          viewBox="0 0 24 24"
                          fill="none"
                          stroke="currentColor"
                          strokeWidth="2"
                        >
                          <path d="M12 2a4 4 0 0 1 4 4v2h1a3 3 0 0 1 3 3v7a3 3 0 0 1-3 3H7a3 3 0 0 1-3-3v-7a3 3 0 0 1 3-3h1V6a4 4 0 0 1 4-4z" />
                          <circle cx="9.5" cy="14" r="1" />
                          <circle cx="14.5" cy="14" r="1" />
                        </svg>
                        AI Engine &amp; Export Folder
                      </div>
                    </div>

                    <div className="ai-options-grid" style={{ marginTop: 0 }}>
                      <label className="field-label">
                        Ollama AI Model
                        <select
                          className="field-select"
                          value={ollamaModel}
                          onChange={(e) => setOllamaModel(e.target.value)}
                        >
                          {Array.from(
                            new Set([ollamaModel, ...availableModels]),
                          ).map((m) => (
                            <option key={m} value={m}>
                              {m}
                            </option>
                          ))}
                        </select>
                      </label>
                      <label className="field-label">
                        Render Quality
                        <select
                          className="field-select"
                          value={renderQuality}
                          onChange={(e) =>
                            setRenderQuality(
                              e.target.value === 'high' ? 'high' : 'fast',
                            )
                          }
                        >
                          <option value="fast">Fast NVENC (CQ23 · 5M)</option>
                          <option value="high">High Bitrate (CQ19 · 8M)</option>
                        </select>
                      </label>
                      <label className="field-label full-span">
                        Topic / Keyword Focus (Optional)
                        <input
                          className="field-input"
                          type="text"
                          placeholder="e.g. clutch, rage, funny ban, headshot"
                          value={topicFocus}
                          onChange={(e) => setTopicFocus(e.target.value)}
                        />
                      </label>
                      <label className="field-label full-span">
                        Creator Name Hints (Optional)
                        <input
                          className="field-input"
                          type="text"
                          placeholder="e.g. N3on, Nevaeh, Adin Ross"
                          value={creatorHints}
                          onChange={(e) => setCreatorHints(e.target.value)}
                        />
                      </label>
                    </div>

                    <div className="gameplay-source-row">
                      <label className="field-label">
                        Save Downloaded Clips To
                        <div className="path-picker-row">
                          <input
                            className="field-input"
                            type="text"
                            placeholder="Default: D:\V AI\backend\output"
                            value={outputDir}
                            onChange={(e) => setOutputDir(e.target.value)}
                          />
                          <button
                            type="button"
                            className="btn-outline primary-soft"
                            disabled={browsingOutputDir}
                            onClick={() => void browseOutputDir()}
                          >
                            {browsingOutputDir ? 'Opening...' : 'Browse'}
                          </button>
                          {outputDir && (
                            <button
                              type="button"
                              className="btn-outline"
                              onClick={() => setOutputDir('')}
                            >
                              Reset
                            </button>
                          )}
                        </div>
                        <span className="muted-note">
                          Previews auto-delete on exit unless you click
                          Download.
                        </span>
                      </label>
                    </div>
                  </section>
                </div>

                <div className="panel-stack">
                  <section className="studio-card">
                    <div className="card-head">
                      <div className="card-title">
                        <svg
                          width="16"
                          height="16"
                          viewBox="0 0 24 24"
                          fill="none"
                          stroke="currentColor"
                          strokeWidth="2"
                        >
                          <line x1="4" y1="21" x2="4" y2="14" />
                          <line x1="4" y1="10" x2="4" y2="3" />
                          <line x1="12" y1="21" x2="12" y2="12" />
                          <line x1="12" y1="8" x2="12" y2="3" />
                          <line x1="20" y1="21" x2="20" y2="16" />
                          <line x1="20" y1="12" x2="20" y2="3" />
                        </svg>
                        Export &amp; Features
                      </div>
                    </div>

                    <div className="metrics-grid">
                      <label className="metric-box">
                        <span className="field-head">
                          <span className="field-label">Min Duration</span>
                          <span className="value-badge">{minDuration}s</span>
                        </span>
                        <input
                          className="studio-range"
                          type="range"
                          min={15}
                          max={60}
                          value={minDuration}
                          style={{
                            background: `linear-gradient(90deg, #22d3ee 0%, #6366f1 ${Math.round(((minDuration - 15) / 45) * 100)}%, #1e293b ${Math.round(((minDuration - 15) / 45) * 100)}%, #1e293b 100%)`,
                          }}
                          onChange={(e) => {
                            const val = Number(e.target.value);
                            setMinDuration(val);
                            if (val > maxDuration) setMaxDuration(val);
                          }}
                        />
                      </label>
                      <label className="metric-box">
                        <span className="field-head">
                          <span className="field-label">Max Duration</span>
                          <span className="value-badge">{maxDuration}s</span>
                        </span>
                        <input
                          className="studio-range"
                          type="range"
                          min={15}
                          max={60}
                          value={maxDuration}
                          style={{
                            background: `linear-gradient(90deg, #22d3ee 0%, #6366f1 ${Math.round(((maxDuration - 15) / 45) * 100)}%, #1e293b ${Math.round(((maxDuration - 15) / 45) * 100)}%, #1e293b 100%)`,
                          }}
                          onChange={(e) => {
                            const val = Number(e.target.value);
                            setMaxDuration(val);
                            if (val < minDuration) setMinDuration(val);
                          }}
                        />
                      </label>
                      <label className="metric-box">
                        <span className="field-head">
                          <span className="field-label">Target Clips</span>
                          <span className="value-badge">{targetCount}</span>
                        </span>
                        <input
                          className="studio-range"
                          type="range"
                          min={1}
                          max={30}
                          value={targetCount}
                          style={{
                            background: `linear-gradient(90deg, #22d3ee 0%, #6366f1 ${Math.round(((targetCount - 1) / 29) * 100)}%, #1e293b ${Math.round(((targetCount - 1) / 29) * 100)}%, #1e293b 100%)`,
                          }}
                          onChange={(e) =>
                            setTargetCount(Number(e.target.value))
                          }
                        />
                      </label>
                    </div>

                    <div className="switch-grid">
                      <label
                        className={`switch-card ${enableHookBanner ? 'on' : ''}`}
                      >
                        <span className="switch-text">
                          <span className="switch-title">AI Hook Caption</span>
                          <span className="switch-desc">
                            Clean headline banner
                          </span>
                        </span>
                        <span className="switch-control">
                          <input
                            type="checkbox"
                            checked={enableHookBanner}
                            onChange={(e) =>
                              setEnableHookBanner(e.target.checked)
                            }
                          />
                          <span className="switch-slider" />
                        </span>
                      </label>

                      <label
                        className={`switch-card ${enableEmojis ? 'on' : ''}`}
                      >
                        <span className="switch-text">
                          <span className="switch-title">
                            Hook Emojis (max 2)
                          </span>
                          <span className="switch-desc">
                            Expressive color emojis
                          </span>
                        </span>
                        <span className="switch-control">
                          <input
                            type="checkbox"
                            checked={enableEmojis}
                            onChange={(e) => setEnableEmojis(e.target.checked)}
                          />
                          <span className="switch-slider" />
                        </span>
                      </label>

                      <label
                        className={`switch-card ${enableSubtitles ? 'on' : ''}`}
                      >
                        <span className="switch-text">
                          <span className="switch-title">Speech Subtitles</span>
                          <span className="switch-desc">
                            Word Pop / styled captions
                          </span>
                        </span>
                        <span className="switch-control">
                          <input
                            type="checkbox"
                            checked={enableSubtitles}
                            onChange={(e) =>
                              setEnableSubtitles(e.target.checked)
                            }
                          />
                          <span className="switch-slider" />
                        </span>
                      </label>

                      <label
                        className={`switch-card ${censorProfanity ? 'on' : ''}`}
                      >
                        <span className="switch-text">
                          <span className="switch-title">Censor Subtitles</span>
                          <span className="switch-desc">
                            Mask speech profanity
                          </span>
                        </span>
                        <span className="switch-control">
                          <input
                            type="checkbox"
                            checked={censorProfanity}
                            onChange={(e) =>
                              setCensorProfanity(e.target.checked)
                            }
                          />
                          <span className="switch-slider" />
                        </span>
                      </label>

                      <label
                        className={`switch-card ${normalizeAudio ? 'on' : ''}`}
                      >
                        <span className="switch-text">
                          <span className="switch-title">
                            Audio Loudness Boost
                          </span>
                          <span className="switch-desc">
                            Balanced -14 LUFS mix
                          </span>
                        </span>
                        <span className="switch-control">
                          <input
                            type="checkbox"
                            checked={normalizeAudio}
                            onChange={(e) =>
                              setNormalizeAudio(e.target.checked)
                            }
                          />
                          <span className="switch-slider" />
                        </span>
                      </label>

                      <label className={`switch-card ${colorPop ? 'on' : ''}`}>
                        <span className="switch-text">
                          <span className="switch-title">Color Pop</span>
                          <span className="switch-desc">
                            Vibrant OLED boost
                          </span>
                        </span>
                        <span className="switch-control">
                          <input
                            type="checkbox"
                            checked={colorPop}
                            onChange={(e) => setColorPop(e.target.checked)}
                          />
                          <span className="switch-slider" />
                        </span>
                      </label>

                      <label
                        className={`switch-card full-span featured-mode ${
                          transcribeFirstMode ? 'on' : ''
                        }`}
                      >
                        <span className="switch-text">
                          <span className="switch-title">
                            Transcript → TXT Clips Mode (Default)
                            {transcribeFirstMode && (
                              <span className="mode-badge-mini">ACTIVE</span>
                            )}
                          </span>
                          <span className="switch-desc">
                            {transcribeFirstMode
                              ? 'Transcribe first, copy transcript & import VIDEO / Timestamp / Caption TXT'
                              : 'OFF — Full Automatic AI selects moments & writes hooks automatically'}
                          </span>
                        </span>
                        <span className="switch-control">
                          <input
                            type="checkbox"
                            checked={transcribeFirstMode}
                            onChange={(e) =>
                              setTranscribeFirstMode(e.target.checked)
                            }
                          />
                          <span className="switch-slider" />
                        </span>
                      </label>

                      <label
                        className={`switch-card full-span ${
                          reviewBeforeRender ? 'on' : ''
                        }`}
                      >
                        <span className="switch-text">
                          <span className="switch-title">
                            Review Moments Before Rendering
                          </span>
                          <span className="switch-desc">
                            Edit hooks, trim bounds (±3s) &amp; skip weak clips
                          </span>
                        </span>
                        <span className="switch-control">
                          <input
                            type="checkbox"
                            checked={reviewBeforeRender}
                            onChange={(e) =>
                              setReviewBeforeRender(e.target.checked)
                            }
                          />
                          <span className="switch-slider" />
                        </span>
                      </label>
                    </div>
                  </section>

                  {(enableHookBanner || enableSubtitles) && (
                    <details className="studio-accordion">
                      <summary>
                        <span className="accordion-left">
                          <svg
                            width="15"
                            height="15"
                            viewBox="0 0 24 24"
                            fill="none"
                            stroke="currentColor"
                            strokeWidth="2"
                          >
                            <path d="M12 20h9" />
                            <path d="M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z" />
                          </svg>
                          Fine-Tune Hook Banner &amp; Subtitles
                        </span>
                        <span className="accordion-meta">
                          {[
                            enableHookBanner ? `Hook ${hookFontSize}px` : null,
                            enableSubtitles
                              ? `${
                                  subtitleStyle === 'word_pop'
                                    ? 'Word Pop'
                                    : subtitleStyle
                                } · ${subtitleFontSize}px`
                              : null,
                          ]
                            .filter(Boolean)
                            .join(' · ')}
                        </span>
                      </summary>
                      <div className="accordion-body">
                        {enableHookBanner && (
                          <div>
                            <div className="sub-tuning-title">Hook Banner</div>
                            <div className="tuning-grid">
                              <label className="field-label">
                                Vertical Pos (0–1)
                                <input
                                  className="field-input"
                                  type="number"
                                  min={0}
                                  max={1}
                                  step={0.05}
                                  value={hookVerticalPos}
                                  onChange={(e) =>
                                    setHookVerticalPos(Number(e.target.value))
                                  }
                                />
                              </label>
                              <label className="field-label">
                                Horizontal Pos (0–1)
                                <input
                                  className="field-input"
                                  type="number"
                                  min={0}
                                  max={1}
                                  step={0.05}
                                  value={hookHorizontalPos}
                                  onChange={(e) =>
                                    setHookHorizontalPos(Number(e.target.value))
                                  }
                                />
                              </label>
                              <label className="field-label">
                                Width (%)
                                <input
                                  className="field-input"
                                  type="number"
                                  min={30}
                                  max={100}
                                  value={hookWidthPercent}
                                  onChange={(e) =>
                                    setHookWidthPercent(Number(e.target.value))
                                  }
                                />
                              </label>
                              <label className="field-label">
                                Font Size
                                <input
                                  className="field-input"
                                  type="number"
                                  min={12}
                                  max={96}
                                  value={hookFontSize}
                                  onChange={(e) =>
                                    setHookFontSize(Number(e.target.value))
                                  }
                                />
                              </label>
                              <label className="field-label">
                                BG Opacity (0–1)
                                <input
                                  className="field-input"
                                  type="number"
                                  min={0}
                                  max={1}
                                  step={0.1}
                                  value={hookBgOpacity}
                                  onChange={(e) =>
                                    setHookBgOpacity(Number(e.target.value))
                                  }
                                />
                              </label>
                              <label className="field-label">
                                Corner Radius
                                <input
                                  className="field-input"
                                  type="number"
                                  min={0}
                                  max={40}
                                  value={hookCornerRadius}
                                  onChange={(e) =>
                                    setHookCornerRadius(Number(e.target.value))
                                  }
                                />
                              </label>
                              <label className="field-label">
                                Duration (s, 0/60=full)
                                <input
                                  className="field-input"
                                  type="number"
                                  min={0}
                                  max={60}
                                  step={1}
                                  value={hookDuration}
                                  onChange={(e) =>
                                    setHookDuration(Number(e.target.value))
                                  }
                                />
                              </label>
                              <label className="field-label">
                                Banner Style
                                <select
                                  className="field-select"
                                  value={hookTheme}
                                  onChange={(e) =>
                                    setHookTheme(
                                      e.target.value === 'dark'
                                        ? 'dark'
                                        : 'light',
                                    )
                                  }
                                >
                                  <option value="light">
                                    Light Card (Classic)
                                  </option>
                                  <option value="dark">
                                    Dark Obsidian (OLED)
                                  </option>
                                </select>
                              </label>
                            </div>
                          </div>
                        )}

                        {enableSubtitles && (
                          <div>
                            <div className="sub-tuning-title">
                              Speech Subtitles
                            </div>
                            <div className="tuning-grid">
                              <label className="field-label">
                                Style
                                <select
                                  className="field-select"
                                  value={subtitleStyle}
                                  onChange={(e) =>
                                    setSubtitleStyle(e.target.value)
                                  }
                                >
                                  <option value="word_pop">
                                    Word Pop (2-3 Words)
                                  </option>
                                  <option value="box">Box</option>
                                  <option value="outline">Outline</option>
                                  <option value="none">None</option>
                                </select>
                              </label>
                              <label className="field-label">
                                Font
                                <select
                                  className="field-select"
                                  value={subtitleFont}
                                  onChange={(e) =>
                                    setSubtitleFont(e.target.value)
                                  }
                                >
                                  <option value="Arial">Arial</option>
                                  <option value="Calibri">Calibri</option>
                                  <option value="Consolas">Consolas</option>
                                </select>
                              </label>
                              <label className="field-label">
                                Font Size
                                <input
                                  className="field-input"
                                  type="number"
                                  min={12}
                                  max={80}
                                  value={subtitleFontSize}
                                  onChange={(e) =>
                                    setSubtitleFontSize(Number(e.target.value))
                                  }
                                />
                              </label>
                              <label className="field-label">
                                Vertical Pos (0–1)
                                <input
                                  className="field-input"
                                  type="number"
                                  min={0}
                                  max={1}
                                  step={0.05}
                                  value={subtitleVerticalPos}
                                  onChange={(e) =>
                                    setSubtitleVerticalPos(
                                      Number(e.target.value),
                                    )
                                  }
                                />
                              </label>
                              <label className="field-label">
                                BG Opacity (0–1)
                                <input
                                  className="field-input"
                                  type="number"
                                  min={0}
                                  max={1}
                                  step={0.1}
                                  value={subtitleBgOpacity}
                                  onChange={(e) =>
                                    setSubtitleBgOpacity(Number(e.target.value))
                                  }
                                />
                              </label>
                              <div className="field-label">
                                Active Word Glow
                                <div className="highlight-swatch-row">
                                  {SUBTITLE_GLOW_SWATCHES.map((swatch) => (
                                    <button
                                      key={swatch.hex}
                                      type="button"
                                      title={swatch.label}
                                      className={`highlight-swatch-btn ${
                                        subtitleHighlightColor.toUpperCase() ===
                                        swatch.hex
                                          ? 'active'
                                          : ''
                                      }`}
                                      style={{ backgroundColor: swatch.hex }}
                                      onClick={() =>
                                        setSubtitleHighlightColor(swatch.hex)
                                      }
                                    />
                                  ))}
                                </div>
                              </div>
                            </div>
                          </div>
                        )}
                      </div>
                    </details>
                  )}

                  <button
                    type="button"
                    className="start-btn"
                    onClick={handleSubmit}
                    disabled={loading}
                  >
                    {loading ? (
                      <>
                        <svg
                          className="spin"
                          width="17"
                          height="17"
                          viewBox="0 0 24 24"
                          fill="none"
                          stroke="currentColor"
                          strokeWidth="2.5"
                        >
                          <path d="M21 12a9 9 0 1 1-6.219-8.56" />
                        </svg>
                        {sourceType === 'local' && localVideos.length > 1
                          ? `Starting Batch (${localVideos.length} Videos)...`
                          : 'Processing Stream...'}
                      </>
                    ) : (
                      <>
                        <svg
                          width="17"
                          height="17"
                          viewBox="0 0 24 24"
                          fill="currentColor"
                        >
                          <path d="M13 2L4.5 13.5H11L10 22L19.5 10.5H13L13 2Z" />
                        </svg>
                        {sourceType === 'local' && localVideos.length > 1
                          ? `Process All ${localVideos.length} Videos (1 Batch)`
                          : "Let's Do Clipping"}
                      </>
                    )}
                  </button>

                  {error && <div className="error-banner">{error}</div>}
                </div>
              </div>
            </>
          ) : (
            <>
              <div className="view-header">
                <div>
                  <h1>
                    {job ? `Workspace · Job ${job.id}` : 'Clips & Progress'}
                  </h1>
                  <p>
                    {job
                      ? formatJobSource(job)
                      : 'Select any job from the left sidebar or start a new clipping job.'}
                  </p>
                </div>
                <div style={{ display: 'flex', gap: '8px' }}>
                  {job && !SSE_SETTLE_STATUSES.has(job.status) && (
                    <>
                      <button
                        type="button"
                        className={
                          job.status === 'paused'
                            ? 'btn-outline primary-soft'
                            : 'btn-outline'
                        }
                        disabled={togglingPause || cancellingJob}
                        onClick={() => void togglePauseJob(job)}
                      >
                        {togglingPause
                          ? job.status === 'paused'
                            ? 'Resuming...'
                            : 'Pausing...'
                          : job.status === 'paused'
                            ? 'Resume Export'
                            : 'Pause'}
                      </button>
                      <button
                        type="button"
                        className="btn-outline btn-danger-ghost"
                        disabled={cancellingJob}
                        onClick={() => void cancelActiveJob(job.id)}
                      >
                        {cancellingJob ? 'Cancelling...' : 'Cancel Job'}
                      </button>
                    </>
                  )}
                  {job && TERMINAL_STATUSES.has(job.status) && (
                    <button
                      type="button"
                      className="btn-outline"
                      onClick={() => void retryJob(job.id)}
                    >
                      Retry Job
                    </button>
                  )}
                  <button
                    type="button"
                    className="btn-outline primary-soft"
                    onClick={() => setActiveTab('create')}
                  >
                    + New Job
                  </button>
                </div>
              </div>

              {!job ? (
                <div className="empty-state">
                  No job selected yet. Pick a job from the sidebar or click
                  &ldquo;+ New Job&rdquo; to start.
                </div>
              ) : (
                <div className="panel-stack">
                  {(() => {
                    const t = job.telemetry || {};
                    const isSettled = SSE_SETTLE_STATUSES.has(job.status);
                    const speedBps = t.speed_bps ?? 0;
                    const dlBytes = t.downloaded_bytes ?? 0;
                    const totalBytes = t.total_bytes ?? 0;
                    const sectionsTotal = t.sections_total ?? 0;
                    const sectionsDone = t.sections_done ?? 0;
                    const clipsTotal = t.clips_total ?? 0;
                    const clipsDone = t.clips_done ?? 0;
                    const logs = Array.isArray(t.activity_log)
                      ? [...t.activity_log].reverse()
                      : [];
                    const mbps = (speedBps * 8) / 1_000_000;
                    const mbPerSec = speedBps / (1024 * 1024);

                    const netPrimary =
                      speedBps > 0
                        ? `${mbPerSec.toFixed(2)} MB/s`
                        : sectionsTotal > 0 && sectionsDone >= sectionsTotal
                          ? 'Transfer Complete'
                          : dlBytes > 0 && isSettled
                            ? 'Complete'
                            : !isSettled &&
                                (job.current_step === 'downloading' ||
                                  job.current_step === 'fetching_sections')
                              ? 'Connecting...'
                              : 'Standby';
                    const netSub =
                      speedBps > 0
                        ? `${mbps.toFixed(1)} Mbps${t.dl_eta_sec ? ` · ETA ${t.dl_eta_sec}s` : ''}`
                        : t.active_downloads
                          ? `${t.active_downloads} active stream${t.active_downloads > 1 ? 's' : ''}`
                          : dlBytes > 0
                            ? `${formatBytesCompact(dlBytes)} received`
                            : 'No active network stream';

                    const mediaPrimary =
                      sectionsTotal > 0
                        ? `${sectionsDone}/${sectionsTotal} Sections`
                        : dlBytes > 0
                          ? totalBytes > 0
                            ? `${formatBytesCompact(dlBytes)} / ${formatBytesCompact(totalBytes)}`
                            : formatBytesCompact(dlBytes)
                          : t.segments_found
                            ? `${t.segments_found} Segments`
                            : job.video_duration
                              ? formatDurationCompact(
                                  Math.round(job.video_duration),
                                )
                              : 'Initializing';
                    const mediaSub =
                      sectionsTotal > 0
                        ? `${formatBytesCompact(dlBytes)} fetched${t.active_downloads ? ` · ${t.active_downloads} parallel` : ''}`
                        : t.fragment_count
                          ? `Fragment ${t.fragment_index ?? 0}/${t.fragment_count}`
                          : job.video_duration
                            ? `VOD Length: ${formatDurationCompact(Math.round(job.video_duration))}`
                            : t.phase || 'Source media probe';

                    const enginePrimary =
                      clipsTotal > 0
                        ? `${clipsDone}/${clipsTotal} Rendered`
                        : job.moments.length > 0
                          ? `${job.moments.length} Moments`
                          : t.whisper_model
                            ? `Whisper ${t.whisper_model}`
                            : job.current_step || job.status;
                    const engineSub =
                      clipsTotal > 0
                        ? `${t.avg_clip_sec ? `~${t.avg_clip_sec.toFixed(1)}s avg/clip` : 'Encoding 9:16'}${t.failed_count ? ` · ${t.failed_count} failed` : ''}`
                        : t.segments_found
                          ? `${t.segments_found} dialogue lines indexed`
                          : t.whisper_model
                            ? `Model: ${t.whisper_model} CUDA`
                            : 'Pipeline engine status';

                    const profilePrimary = t.encoder
                      ? `${t.resolution || '1080×1920'} · ${t.encoder.toUpperCase()}`
                      : t.resolution || '1080×1920 · 9:16';
                    const profileSub = t.layout
                      ? `${t.layout} · ${t.quality || 'high'} quality`
                      : `Target: ${job.input?.clip_config?.target_count ?? 'Auto'} clips`;

                    return (
                      <section className="studio-card telemetry-deck">
                        <div className="telemetry-deck-header">
                          <span className="telemetry-deck-title">
                            <span>Live Export Telemetry</span>
                          </span>
                          <span
                            className={`live-beacon ${isSettled ? 'settled' : ''}`}
                          >
                            <span className="live-beacon-dot" />
                            {isSettled
                              ? job.status.replace(/_/g, ' ')
                              : job.status === 'paused'
                                ? 'Paused'
                                : 'Live Stream'}
                          </span>
                        </div>

                        <div className="pipeline-stepper">
                          {getPipelineStages(job).map((st, idx) => (
                            <div
                              key={st.label}
                              className={`step-node ${st.state}`}
                            >
                              <span className="step-bullet">
                                {st.state === 'done' ? '✓' : idx + 1}
                              </span>
                              <span>{st.label}</span>
                            </div>
                          ))}
                        </div>

                        <div className="progress-meta-row">
                          <span>
                            <span
                              className={`status-pill ${job.status}`}
                              style={{ marginRight: '10px' }}
                            >
                              {job.status}
                            </span>
                            {t.detail ||
                              job.message ||
                              job.current_step ||
                              job.status}
                          </span>
                          <span className="progress-meta-right">
                            {activeJobEta?.elapsedLabel && (
                              <span className="elapsed-note">
                                {activeJobEta.elapsedLabel}
                              </span>
                            )}
                            {activeJobEta?.etaLabel && (
                              <span
                                className={`eta-pill ${
                                  activeJobEta.isActive ? '' : 'done'
                                }`}
                              >
                                {activeJobEta.etaLabel}
                              </span>
                            )}
                            <span className="progress-pct">
                              {(job.progress * 100).toFixed(0)}%
                            </span>
                          </span>
                        </div>

                        <div className="progress-bar">
                          <div
                            className={`progress-fill ${!isSettled && job.status !== 'paused' ? 'active' : ''}`}
                            style={{
                              width: `${Math.round(job.progress * 100)}%`,
                            }}
                          />
                        </div>

                        <div className="telemetry-grid">
                          <div
                            className={`telemetry-tile ${speedBps > 0 ? 'highlight-cyan' : ''}`}
                          >
                            <div className="telemetry-label">
                              <span>Internet Speed</span>
                              {speedBps > 0 && <span>LIVE</span>}
                            </div>
                            <div className="telemetry-value">{netPrimary}</div>
                            <div className="telemetry-sub" title={netSub}>
                              {netSub}
                            </div>
                          </div>

                          <div
                            className={`telemetry-tile ${sectionsTotal > 0 || dlBytes > 0 ? 'highlight-indigo' : ''}`}
                          >
                            <div className="telemetry-label">
                              <span>Media &amp; Transfer</span>
                            </div>
                            <div className="telemetry-value">
                              {mediaPrimary}
                            </div>
                            <div className="telemetry-sub" title={mediaSub}>
                              {mediaSub}
                            </div>
                          </div>

                          <div
                            className={`telemetry-tile ${clipsTotal > 0 ? 'highlight-emerald' : ''}`}
                          >
                            <div className="telemetry-label">
                              <span>AI &amp; Render Engine</span>
                            </div>
                            <div className="telemetry-value">
                              {enginePrimary}
                            </div>
                            <div className="telemetry-sub" title={engineSub}>
                              {engineSub}
                            </div>
                          </div>

                          <div className="telemetry-tile">
                            <div className="telemetry-label">
                              <span>Output Profile</span>
                            </div>
                            <div className="telemetry-value">
                              {profilePrimary}
                            </div>
                            <div className="telemetry-sub" title={profileSub}>
                              {profileSub}
                            </div>
                          </div>
                        </div>

                        {(t.facecam_locked ||
                          t.whisper_model ||
                          t.encoder ||
                          t.layout ||
                          t.active_downloads) && (
                          <div className="telemetry-chip-row">
                            {t.facecam_locked && (
                              <span className="telemetry-chip locked">
                                Main Facecam Locked
                              </span>
                            )}
                            {t.encoder && (
                              <span className="telemetry-chip accent">
                                Encoder: {t.encoder.toUpperCase()}
                              </span>
                            )}
                            {t.layout && (
                              <span className="telemetry-chip">
                                Layout: {t.layout}
                              </span>
                            )}
                            {t.whisper_model && (
                              <span className="telemetry-chip">
                                Whisper: {t.whisper_model}
                              </span>
                            )}
                            {Boolean(t.active_downloads) && (
                              <span className="telemetry-chip accent">
                                {t.active_downloads} Active Downloads
                              </span>
                            )}
                          </div>
                        )}

                        {logs.length > 0 && (
                          <div className="telemetry-activity">
                            <div className="telemetry-activity-head">
                              <span>Recent Engine Activity</span>
                              <span>{logs.length} events</span>
                            </div>
                            <div className="telemetry-activity-list">
                              {logs.map((entry, idx) => (
                                <div
                                  key={`${entry.ts || idx}-${entry.message || idx}`}
                                  className={`telemetry-activity-item ${idx === 0 ? 'latest' : ''}`}
                                >
                                  <span className="telemetry-activity-ts">
                                    {entry.ts || '--:--:--'}
                                  </span>
                                  <span className="telemetry-activity-step">
                                    {(entry.step || 'step').replace(/_/g, ' ')}
                                  </span>
                                  <span>{entry.message}</span>
                                </div>
                              ))}
                            </div>
                          </div>
                        )}

                        {job.error && (
                          <div
                            className="error-banner"
                            style={{ marginTop: '12px' }}
                          >
                            {job.error}
                          </div>
                        )}
                      </section>
                    );
                  })()}

                  {job.status === 'awaiting_transcript' && (
                    <section className="studio-card">
                      <div className="clips-header">
                        <div>
                          <div className="card-title">
                            <span className="step-pill">STEP 01</span>
                            Transcript Ready ({transcriptCount} segments ·
                            Requested: {transcriptTargetCount} videos)
                          </div>
                          <span className="muted-note">
                            Includes requested clip count (
                            {transcriptTargetCount} videos) and format prompt
                            for ChatGPT. Copy or download, then paste/upload the
                            TXT below.
                          </span>
                        </div>
                        <div
                          style={{
                            display: 'flex',
                            gap: '8px',
                            flexWrap: 'wrap',
                            alignItems: 'center',
                          }}
                        >
                          <label
                            className={`telemetry-chip ${autoClipboardSync ? 'locked' : ''}`}
                            style={{ cursor: 'pointer', userSelect: 'none' }}
                            title="Automatically copy ready transcript and auto-import ChatGPT VIDEO 1 replies from your clipboard"
                          >
                            <input
                              type="checkbox"
                              checked={autoClipboardSync}
                              onChange={(e) =>
                                setAutoClipboardSync(e.target.checked)
                              }
                              style={{ marginRight: '5px' }}
                            />
                            Auto-Clipboard Sync{' '}
                            {autoClipboardSync ? 'ON' : 'OFF'}
                          </label>
                          <button
                            type="button"
                            className="btn-secondary"
                            onClick={() => void handleCopyTranscript()}
                            disabled={!transcriptText}
                          >
                            {transcriptCopied ? 'Copied!' : 'Copy Transcript'}
                          </button>
                          <button
                            type="button"
                            className="btn-secondary"
                            onClick={handleDownloadTranscriptTxt}
                            disabled={!transcriptText}
                          >
                            Download .txt
                          </button>
                        </div>
                      </div>

                      {autoClipboardNotice && (
                        <div
                          className="telemetry-chip accent"
                          style={{
                            marginTop: '10px',
                            display: 'inline-flex',
                            padding: '5px 12px',
                          }}
                        >
                          {autoClipboardNotice}
                        </div>
                      )}

                      <textarea
                        className="field-input"
                        readOnly
                        rows={8}
                        style={{
                          width: '100%',
                          fontFamily: 'monospace',
                          fontSize: '12px',
                          lineHeight: '1.45',
                          marginTop: '10px',
                          resize: 'vertical',
                        }}
                        value={
                          transcriptText || 'Loading formatted transcript...'
                        }
                      />

                      <div style={{ marginTop: '16px' }}>
                        <div className="clips-header">
                          <div>
                            <div className="card-title">
                              <span className="step-pill">STEP 02</span>
                              Import Clips TXT (VIDEO / Timestamp / Caption)
                            </div>
                            <span className="muted-note">
                              Exact caption wording and multi-person names from
                              Caption: are preserved untouched above Whisper
                              subtitles.
                            </span>
                          </div>
                          <div
                            style={{
                              display: 'flex',
                              gap: '8px',
                              flexWrap: 'wrap',
                            }}
                          >
                            <label
                              className="btn-secondary"
                              style={{
                                cursor: 'pointer',
                                display: 'inline-flex',
                                alignItems: 'center',
                              }}
                            >
                              Upload .txt File
                              <input
                                type="file"
                                accept=".txt,text/plain"
                                style={{ display: 'none' }}
                                onChange={(e) => {
                                  const f = e.target.files?.[0];
                                  void handleTxtFileUpload(f);
                                  e.target.value = '';
                                }}
                              />
                            </label>
                            <button
                              type="button"
                              className="btn-primary-gradient"
                              style={{ width: 'auto', padding: '8px 16px' }}
                              disabled={parsingTxt || !txtMomentsInput.trim()}
                              onClick={() => void handleParseTxtMoments()}
                            >
                              {parsingTxt ? 'Parsing...' : 'Preview Clips'}
                            </button>
                          </div>
                        </div>

                        <textarea
                          className="field-input"
                          rows={7}
                          style={{
                            width: '100%',
                            fontFamily: 'monospace',
                            fontSize: '12px',
                            lineHeight: '1.45',
                            marginTop: '10px',
                            resize: 'vertical',
                          }}
                          placeholder={`VIDEO 1\nTimestamp: 03:15 - 04:15\nCaption: N3ON tells Nevaeh something unexpected.\n\nVIDEO 2\nTimestamp: 12:36 - 13:30\nCaption: N3ON surprises Nevaeh with a special gift.`}
                          value={txtMomentsInput}
                          onChange={(e) => setTxtMomentsInput(e.target.value)}
                        />

                        {txtParseErrors.length > 0 && (
                          <div
                            className="error-banner"
                            style={{ marginTop: '10px' }}
                          >
                            {txtParseErrors.map((errMsg, errIdx) => (
                              <div key={errIdx}>{errMsg}</div>
                            ))}
                          </div>
                        )}
                      </div>
                    </section>
                  )}

                  {(job.status === 'awaiting_review' ||
                    (job.status === 'awaiting_transcript' &&
                      reviewMoments.length > 0)) && (
                    <section className="studio-card">
                      <div className="clips-header">
                        <div>
                          <div className="card-title">
                            {job.status === 'awaiting_transcript' ? (
                              <>
                                <span className="step-pill">STEP 03</span>
                                Preview &amp; Edit Imported Clips (
                                {reviewMoments.filter((m) => m.selected).length}
                                /{reviewMoments.length} selected)
                              </>
                            ) : (
                              `Review & Edit Detected Moments (${reviewMoments.filter((m) => m.selected).length}/${reviewMoments.length} selected)`
                            )}
                          </div>
                          <span className="muted-note">
                            Uncheck unwanted clips, tweak start/end bounds
                            (±3s), or edit captions before encoding 1080p clips.
                            {job.status === 'awaiting_transcript' &&
                            reviewMoments.length !== transcriptTargetCount
                              ? ` (Requested ${transcriptTargetCount} videos · Imported ${reviewMoments.length})`
                              : ''}
                          </span>
                        </div>
                        <button
                          type="button"
                          className="btn-primary-gradient"
                          style={{ width: 'auto', padding: '9px 18px' }}
                          disabled={
                            renderingApproved ||
                            reviewMoments.filter((m) => m.selected).length === 0
                          }
                          onClick={() => void renderApprovedAction()}
                        >
                          {renderingApproved
                            ? 'Starting Render...'
                            : job.status === 'awaiting_transcript'
                              ? `Render ${reviewMoments.filter((m) => m.selected).length} Clips (1080p)`
                              : `Render ${reviewMoments.filter((m) => m.selected).length} Approved Clips`}
                        </button>
                      </div>
                      <div className="review-moment-list">
                        {reviewMoments.map((m, idx) => (
                          <div
                            key={m.id || idx}
                            className={`review-moment-row ${
                              m.selected ? 'selected' : 'muted'
                            }`}
                          >
                            <div className="review-row-top">
                              <label className="review-check-label">
                                <input
                                  type="checkbox"
                                  checked={m.selected}
                                  onChange={(e) => {
                                    const checked = e.target.checked;
                                    setReviewMoments((prev) =>
                                      prev.map((item, j) =>
                                        j === idx
                                          ? { ...item, selected: checked }
                                          : item,
                                      ),
                                    );
                                  }}
                                />
                                <span>
                                  {job.status === 'awaiting_transcript'
                                    ? `VIDEO ${idx + 1}`
                                    : `Moment #${idx + 1}`}
                                </span>
                              </label>
                              <div className="review-row-badges">
                                <span className="score-badge">
                                  {(m.score * 10).toFixed(1)}/10
                                </span>
                                <span className="badge">{m.category}</span>
                                <div className="trim-nudge-group">
                                  <button
                                    type="button"
                                    className="nudge-btn"
                                    title="Start 3s earlier"
                                    onClick={() =>
                                      setReviewMoments((prev) =>
                                        prev.map((item, j) =>
                                          j === idx
                                            ? {
                                                ...item,
                                                start_time: Math.max(
                                                  0,
                                                  item.start_time - 3,
                                                ),
                                              }
                                            : item,
                                        ),
                                      )
                                    }
                                  >
                                    -3s
                                  </button>
                                  <span className="trim-window-label">
                                    {formatTime(m.start_time)} –{' '}
                                    {formatTime(m.end_time)} (
                                    {Math.max(
                                      1,
                                      Math.round(m.end_time - m.start_time),
                                    )}
                                    s)
                                  </span>
                                  <button
                                    type="button"
                                    className="nudge-btn"
                                    title="End 3s later"
                                    onClick={() =>
                                      setReviewMoments((prev) =>
                                        prev.map((item, j) =>
                                          j === idx
                                            ? {
                                                ...item,
                                                end_time: Math.min(
                                                  job.video_duration ||
                                                    item.end_time + 30,
                                                  item.end_time + 3,
                                                ),
                                              }
                                            : item,
                                        ),
                                      )
                                    }
                                  >
                                    +3s
                                  </button>
                                </div>
                              </div>
                            </div>
                            {m.transcript_segment && (
                              <p className="review-transcript">
                                &ldquo;{m.transcript_segment.slice(0, 180)}
                                &rdquo;
                              </p>
                            )}
                            {(job.status === 'awaiting_transcript' ||
                              job.input?.clip_config?.enable_hook_banner !==
                                false) && (
                              <input
                                className="field-input review-hook-input"
                                type="text"
                                placeholder="Hook headline text..."
                                value={m.hook_text || ''}
                                onChange={(e) => {
                                  const val = e.target.value;
                                  setReviewMoments((prev) =>
                                    prev.map((item, j) =>
                                      j === idx
                                        ? { ...item, hook_text: val }
                                        : item,
                                    ),
                                  );
                                }}
                              />
                            )}
                          </div>
                        ))}
                      </div>
                    </section>
                  )}

                  {job.clips?.length > 0 &&
                    (() => {
                      const stagedCount =
                        job.clips.filter(isStagedClipPath).length;
                      const downloadedCount = job.clips.length - stagedCount;
                      const statusLine =
                        stagedCount > 0 && downloadedCount === 0
                          ? 'Preview only — click Download on clips you want to keep (unsaved clips auto-delete on exit)'
                          : stagedCount > 0
                            ? `${downloadedCount} downloaded to ${getClipFolderLabel(job)} · ${stagedCount} preview unsaved`
                            : `Saved in ${getClipFolderLabel(job)}`;

                      const indexedClips = job.clips.map((clipPath, idx) => ({
                        clipPath,
                        idx,
                        moment: job.moments?.[idx],
                      }));
                      const sortedClips =
                        clipSort === 'score'
                          ? [...indexedClips].sort(
                              (a, b) =>
                                (b.moment?.score ?? 0) - (a.moment?.score ?? 0),
                            )
                          : indexedClips;

                      return (
                        <section className="studio-card">
                          <div className="clips-header">
                            <div>
                              <div className="card-title">
                                Generated Clips ({job.clips.length})
                              </div>
                              <span className="muted-note">{statusLine}</span>
                            </div>
                            <div className="batch-actions">
                              <div className="sort-pills">
                                <button
                                  type="button"
                                  className={`sort-pill ${
                                    clipSort === 'timeline' ? 'active' : ''
                                  }`}
                                  onClick={() => setClipSort('timeline')}
                                >
                                  Timeline
                                </button>
                                <button
                                  type="button"
                                  className={`sort-pill ${
                                    clipSort === 'score' ? 'active' : ''
                                  }`}
                                  onClick={() => setClipSort('score')}
                                >
                                  Top Score
                                </button>
                              </div>
                              {window.velocityDesktop?.openExportFolder && (
                                <button
                                  type="button"
                                  className="btn-outline"
                                  onClick={() =>
                                    void openExportFolderAction(
                                      getClipFolderLabel(job),
                                    )
                                  }
                                >
                                  Open Folder
                                </button>
                              )}
                              {stagedCount > 0 && (
                                <button
                                  type="button"
                                  className="btn-outline btn-danger-ghost"
                                  disabled={discardingUnsaved || savingBatch}
                                  onClick={() => void discardUnsavedClips()}
                                >
                                  {discardingUnsaved
                                    ? 'Deleting...'
                                    : `Delete Unsaved (${stagedCount})`}
                                </button>
                              )}
                              <button
                                type="button"
                                className="btn-outline"
                                disabled={savingBatch || discardingUnsaved}
                                onClick={() => void saveBatchToFolder()}
                              >
                                {savingBatch
                                  ? 'Saving...'
                                  : 'Save All to Folder...'}
                              </button>
                              {stagedCount > 0 && (
                                <button
                                  type="button"
                                  className="btn-outline primary-soft"
                                  disabled={savingBatch || discardingUnsaved}
                                  onClick={() => void downloadAllClips()}
                                >
                                  {savingBatch
                                    ? 'Downloading...'
                                    : `Download All (${stagedCount})`}
                                </button>
                              )}
                            </div>
                          </div>
                          {batchSaveNotice && (
                            <div
                              className="success-banner"
                              style={{ marginTop: '12px' }}
                            >
                              {batchSaveNotice}
                            </div>
                          )}
                          <div className="clip-grid">
                            {sortedClips.map(
                              ({ clipPath, idx: i, moment: linkedMoment }) => {
                                const isStaged = isStagedClipPath(clipPath);
                                const isDownloadingThis =
                                  downloadingClipIdx === i;
                                const captionText =
                                  linkedMoment?.hook_text ||
                                  linkedMoment?.description ||
                                  `Clip #${i + 1}`;
                                const copyKey = `${job.id}-${i}`;
                                return (
                                  <div
                                    key={`${clipPath}-${i}`}
                                    className="clip-card"
                                  >
                                    <div className="clip-card-head">
                                      <span>Clip #{i + 1}</span>
                                      <span className="clip-card-badges">
                                        <span
                                          className={`clip-state-badge ${
                                            isStaged ? 'preview' : 'saved'
                                          }`}
                                        >
                                          {isStaged
                                            ? 'Preview'
                                            : 'Downloaded ✓'}
                                        </span>
                                        {linkedMoment && (
                                          <span className="score-badge">
                                            {(linkedMoment.score * 10).toFixed(
                                              1,
                                            )}
                                            /10
                                          </span>
                                        )}
                                        <span className="badge">
                                          {linkedMoment
                                            ? `${linkedMoment.category} · ${(linkedMoment.end_time - linkedMoment.start_time).toFixed(0)}s`
                                            : '1080×1920'}
                                        </span>
                                      </span>
                                    </div>
                                    {linkedMoment && (
                                      <div className="clip-card-meta-line">
                                        <span>
                                          {formatTime(linkedMoment.start_time)}{' '}
                                          – {formatTime(linkedMoment.end_time)}
                                        </span>
                                        <button
                                          type="button"
                                          className="copy-mini-btn"
                                          title="Copy caption/hook text"
                                          onClick={() =>
                                            void copyClipCaption(
                                              captionText,
                                              copyKey,
                                            )
                                          }
                                        >
                                          {copiedClipKey === copyKey
                                            ? 'Copied ✓'
                                            : 'Copy Caption'}
                                        </button>
                                      </div>
                                    )}
                                    {linkedMoment && (
                                      <p
                                        className="clip-card-desc"
                                        title={captionText}
                                      >
                                        {captionText}
                                      </p>
                                    )}
                                    <div className="clip-video-shell">
                                      <video
                                        src={`${API}/api/clips/${job.id}/${i}`}
                                        preload="metadata"
                                        controls
                                      />
                                    </div>
                                    <div className="clip-card-actions">
                                      <button
                                        type="button"
                                        className={`clip-download-btn ${
                                          isStaged ? '' : 'saved'
                                        }`}
                                        disabled={
                                          !isStaged || isDownloadingThis
                                        }
                                        onClick={() => void downloadClip(i)}
                                      >
                                        {isDownloadingThis
                                          ? 'Downloading...'
                                          : isStaged
                                            ? `Download Clip ${i + 1}`
                                            : 'Downloaded ✓'}
                                      </button>
                                      <button
                                        type="button"
                                        className="icon-btn danger clip-delete-btn"
                                        title="Delete clip"
                                        onClick={() => void deleteSingleClip(i)}
                                      >
                                        <svg
                                          width="14"
                                          height="14"
                                          viewBox="0 0 24 24"
                                          fill="none"
                                          stroke="currentColor"
                                          strokeWidth="2"
                                        >
                                          <polyline points="3 6 5 6 21 6" />
                                          <path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6" />
                                          <path d="M10 11v6" />
                                          <path d="M14 11v6" />
                                        </svg>
                                      </button>
                                    </div>
                                  </div>
                                );
                              },
                            )}
                          </div>
                        </section>
                      );
                    })()}

                  {job.moments?.length > 0 && (
                    <section className="studio-card">
                      <div className="clips-header">
                        <div className="card-title">
                          Detected Moments ({job.moments.length})
                        </div>
                      </div>
                      <div className="moments-grid">
                        {job.moments.map((m, i) => (
                          <div key={m.id || i} className="moment-card">
                            <div className="moment-top">
                              <span className="badge">{m.category}</span>
                              <span className="score-tag">
                                Score {m.score.toFixed(2)}
                              </span>
                            </div>
                            <span className="moment-time">
                              {formatTime(m.start_time)} –{' '}
                              {formatTime(m.end_time)} (
                              {(m.end_time - m.start_time).toFixed(1)}s)
                            </span>
                            <p className="moment-desc">{m.description}</p>
                          </div>
                        ))}
                      </div>
                    </section>
                  )}
                </div>
              )}
            </>
          )}
        </main>
      </div>
    </div>
  );
}
