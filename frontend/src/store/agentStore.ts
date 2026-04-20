import { create } from 'zustand';
import { agentsApi } from '@/api/agents';
import { storage, TOKEN_KEY } from '@/utils/storage';
import type { AgentStatus, ScoutStatus } from '@/types/agent';
import type { Application } from '@/types/application';

const SSE_BASE = import.meta.env.VITE_API_URL ?? '/api/v1';

interface AgentState {
  scoutStatus: ScoutStatus;
  isStarting: boolean;
  isCancelling: boolean;
  error: string | null;
  liveJobs: Application[];
  isStreaming: boolean;

  startScout: () => Promise<void>;
  cancelScout: () => Promise<void>;
  pollStatus: () => Promise<void>;
  resetError: () => void;
  clearLiveJobs: () => void;
}

const defaultStatus: ScoutStatus = {
  status: 'idle',
  task_id: null,
  jobs_found: 0,
  started_at: null,
  completed_at: null,
  error: null,
};

let _eventSource: EventSource | null = null;

function closeStream() {
  if (_eventSource) {
    _eventSource.close();
    _eventSource = null;
  }
}

export const useAgentStore = create<AgentState>((set, get) => ({
  scoutStatus: defaultStatus,
  isStarting: false,
  isCancelling: false,
  error: null,
  liveJobs: [],
  isStreaming: false,

  startScout: async () => {
    set({ isStarting: true, error: null, liveJobs: [] });
    try {
      const result = await agentsApi.startScout();
      const startedAt = new Date().toISOString();
      set({
        isStarting: false,
        scoutStatus: {
          ...defaultStatus,
          status: 'running',
          task_id: result.task_id,
          started_at: startedAt,
        },
      });

      // Open SSE stream
      const token = storage.get<string>(TOKEN_KEY) ?? '';
      const since = encodeURIComponent(startedAt);
      const url = `${SSE_BASE}/agents/scout/stream?token=${token}&since=${since}`;

      closeStream();
      _eventSource = new EventSource(url);
      set({ isStreaming: true });

      _eventSource.onmessage = (e) => {
        try {
          const job: Application = JSON.parse(e.data);
          set((state) => ({
            liveJobs: [job, ...state.liveJobs],
            scoutStatus: {
              ...state.scoutStatus,
              jobs_found: state.liveJobs.length + 1,
            },
          }));
        } catch {
          // ignore parse errors
        }
      };

      _eventSource.addEventListener('done', (e) => {
        try {
          const payload = JSON.parse((e as MessageEvent).data);
          set((state) => ({
            isStreaming: false,
            scoutStatus: {
              ...state.scoutStatus,
              status: 'completed',
              jobs_found: payload.jobs_found ?? state.liveJobs.length,
              completed_at: new Date().toISOString(),
            },
          }));
        } catch {
          set({ isStreaming: false });
        }
        closeStream();
      });

      _eventSource.addEventListener('heartbeat', () => {
        // keep-alive, no action needed
      });

      _eventSource.onerror = () => {
        closeStream();
        set((state) => ({
          isStreaming: false,
          scoutStatus:
            state.scoutStatus.status === 'running'
              ? { ...state.scoutStatus, status: 'completed' }
              : state.scoutStatus,
        }));
      };
    } catch (err: unknown) {
      set({
        isStarting: false,
        error: err instanceof Error ? err.message : 'Failed to start scout',
      });
      throw err;
    }
  },

  cancelScout: async () => {
    set({ isCancelling: true, error: null });
    closeStream();
    try {
      await agentsApi.cancelScout();
      set({
        isCancelling: false,
        isStreaming: false,
        scoutStatus: { ...get().scoutStatus, status: 'idle' },
      });
    } catch (err: unknown) {
      set({
        isCancelling: false,
        error: err instanceof Error ? err.message : 'Failed to cancel scout',
      });
    }
  },

  pollStatus: async () => {
    try {
      const raw = await agentsApi.getScoutStatus();
      // Normalize status from backend (may be uppercase) to frontend vocabulary
      const statusMap: Record<string, AgentStatus> = {
        idle: 'idle',
        running: 'running',
        completed: 'completed',
        failed: 'failed',
        // Legacy uppercase values from backend
        IDLE: 'idle',
        RUNNING: 'running',
        SUCCESS: 'completed',
        FAILURE: 'failed',
        CANCELLED: 'idle',
        UNKNOWN: 'idle',
      };
      const normalized: ScoutStatus = {
        ...raw,
        status: statusMap[raw.status] ?? 'idle',
      };
      set({ scoutStatus: normalized });
    } catch {
      // Polling failures are silent
    }
  },

  resetError: () => set({ error: null }),
  clearLiveJobs: () => set({ liveJobs: [] }),
}));
