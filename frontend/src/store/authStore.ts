import { create } from 'zustand';
import { authApi } from '@/api/auth';
import { storage, TOKEN_KEY, REFRESH_TOKEN_KEY } from '@/utils/storage';
import type { User } from '@/types/user';

interface AuthState {
  user: User | null;
  accessToken: string | null;
  refreshToken: string | null;
  isAuthenticated: boolean;
  isLoading: boolean;
  error: string | null;

  login: (email: string, password: string) => Promise<void>;
  logout: () => Promise<void>;
  register: (email: string, username: string, password: string) => Promise<void>;
  loadUser: () => Promise<void>;
  setTokens: (access: string, refresh: string) => void;
  clearAuth: () => void;
}

export const useAuthStore = create<AuthState>((set, get) => ({
  user: null,
  accessToken: storage.get<string>(TOKEN_KEY),
  refreshToken: storage.get<string>(REFRESH_TOKEN_KEY),
  isAuthenticated: !!storage.get<string>(TOKEN_KEY),
  isLoading: false,
  error: null,

  login: async (email, password) => {
    set({ isLoading: true, error: null });
    try {
      const data = await authApi.login({ email, password });
      storage.set(TOKEN_KEY, data.access_token);
      storage.set(REFRESH_TOKEN_KEY, data.refresh_token);
      set({
        accessToken: data.access_token,
        refreshToken: data.refresh_token,
        isAuthenticated: true,
        isLoading: false,
      });
      // Fetch user profile after successful login
      await get().loadUser();
    } catch (err: unknown) {
      const message = err instanceof Error ? err.message : 'Login failed';
      set({ isLoading: false, error: message });
      throw err;
    }
  },

  logout: async () => {
    try {
      await authApi.logout();
    } catch {
      // Ignore logout errors — clear locally regardless
    } finally {
      get().clearAuth();
    }
  },

  register: async (email, username, password) => {
    set({ isLoading: true, error: null });
    try {
      await authApi.register({ email, username, password });
      set({ isLoading: false });
    } catch (err: unknown) {
      const message = err instanceof Error ? err.message : 'Registration failed';
      set({ isLoading: false, error: message });
      throw err;
    }
  },

  loadUser: async () => {
    const token = storage.get<string>(TOKEN_KEY);
    if (!token) {
      set({ isAuthenticated: false, isLoading: false });
      return;
    }
    set({ isLoading: true });
    try {
      const user = await authApi.me();
      set({ user, isAuthenticated: true, isLoading: false });
    } catch {
      get().clearAuth();
    }
  },

  setTokens: (access, refresh) => {
    storage.set(TOKEN_KEY, access);
    storage.set(REFRESH_TOKEN_KEY, refresh);
    set({ accessToken: access, refreshToken: refresh, isAuthenticated: true });
  },

  clearAuth: () => {
    storage.remove(TOKEN_KEY);
    storage.remove(REFRESH_TOKEN_KEY);
    set({
      user: null,
      accessToken: null,
      refreshToken: null,
      isAuthenticated: false,
      isLoading: false,
      error: null,
    });
  },
}));
