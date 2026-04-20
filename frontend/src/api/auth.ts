import { apiPost, apiGet } from './client';
import { API_ENDPOINTS } from './endpoints';
import type { User } from '@/types/user';

export interface LoginPayload {
  email: string;
  password: string;
}

export interface LoginResponse {
  access_token: string;
  refresh_token: string;
}

export interface RegisterPayload {
  email: string;
  username: string;
  password: string;
}

export interface RegisterResponse {
  user: User;
  message: string;
}

export interface RefreshResponse {
  access_token: string;
}

export const authApi = {
  login: (payload: LoginPayload) =>
    apiPost<LoginResponse>(API_ENDPOINTS.auth.login, payload),

  register: (payload: RegisterPayload) =>
    apiPost<RegisterResponse>(API_ENDPOINTS.auth.register, payload),

  verifyEmail: (token: string) =>
    apiPost<{ message: string }>(API_ENDPOINTS.auth.verifyEmail, { token }),

  refresh: (refresh_token: string) =>
    apiPost<RefreshResponse>(API_ENDPOINTS.auth.refresh, { refresh_token }),

  logout: () =>
    apiPost<{ message: string }>(API_ENDPOINTS.auth.logout),

  forgotPassword: (email: string) =>
    apiPost<{ message: string }>(API_ENDPOINTS.auth.forgotPassword, { email }),

  resetPassword: (token: string, new_password: string) =>
    apiPost<{ message: string }>(API_ENDPOINTS.auth.resetPassword, { token, new_password }),

  me: () =>
    apiGet<User>(API_ENDPOINTS.auth.me),
};
