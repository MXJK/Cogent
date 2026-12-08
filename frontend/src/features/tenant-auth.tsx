import { memo, useCallback, useEffect, useState } from 'react';
import { readAuthToken, writeAuthToken } from '../lib/api';
import { t } from '../lib/locale';
import { fetchJson } from '../runtime/http.js';
import { loadModelRegistry } from '../runtime/model-actions.js';
import { switchView } from '../runtime/navigation.js';
import { listSessions, loadPreferences } from '../runtime/sessions.js';
import { state } from '../runtime/state.js';
import { listWorkspaces } from '../runtime/workspaces.js';

export type AuthProfile = {
  tenant_id: string;
  actor_user_id: string;
  display_name: string;
  is_admin: boolean;
  auth_mode: string;
  status: string;
  models: string[];
  workspaces: Array<{ workspace_id: string; role: string }>;
  limits: {
    rpm_limit: number | null;
    tpm_limit: number | null;
    concurrency_limit: number | null;
  };
  maas_enabled: boolean;
};

type TenantSelfUsage = {
  summary: {
    total_requests: number;
    completed_requests: number;
    rejected_requests: number;
    failed_requests: number;
    total_tokens: number;
    unknown_usage_requests: number;
  };
};

export const TenantAuthControl = memo(function TenantAuthControl() {
  const [profile, setProfile] = useState<AuthProfile | null>(null);
  const [usage, setUsage] = useState<TenantSelfUsage | null>(null);
  const [open, setOpen] = useState(false);
  const [tokenDraft, setTokenDraft] = useState(() => readAuthToken());
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  const applyProfile = useCallback((next: AuthProfile) => {
    setProfile(next);
    document.body.dataset.tenantRole = next.is_admin ? 'admin' : 'tenant';
    const userIdInput = document.getElementById('user-id-input') as HTMLInputElement | null;
    if (userIdInput && next.actor_user_id) {
      userIdInput.value = next.actor_user_id;
    }
    if (!next.is_admin && ['models', 'maas', 'tools'].includes(state.currentView)) {
      switchView('chat');
    }
    if (typeof window !== 'undefined' && typeof CustomEvent !== 'undefined') {
      window.dispatchEvent(new CustomEvent('cogent:auth-changed', { detail: next }));
    }
  }, []);

  const refreshProfile = useCallback(async (showModalOn401 = false) => {
    try {
      const me = await fetchJson('/auth/me') as Partial<AuthProfile>;
      if (me && typeof me.tenant_id === 'string' && me.tenant_id) {
        applyProfile(me as AuthProfile);
        setError('');
      }
    } catch (err: unknown) {
      const status = (err as { status?: number })?.status;
      if (status === 401 && showModalOn401) {
        setOpen(true);
      }
    }
  }, [applyProfile]);

  const loadSelfUsage = useCallback(async () => {
    try {
      const data = await fetchJson('/tenants/me/usage?limit=5') as Partial<TenantSelfUsage>;
      if (data && data.summary) {
        setUsage(data as TenantSelfUsage);
      }
    } catch {
      // Usage summary is best-effort inside the identity dialog.
    }
  }, []);

  useEffect(() => {
    void refreshProfile(false);
    const onAuthRequired = () => {
      setTokenDraft(readAuthToken());
      setOpen(true);
    };
    window.addEventListener('cogent:auth-required', onAuthRequired);
    return () => window.removeEventListener('cogent:auth-required', onAuthRequired);
  }, [refreshProfile]);

  useEffect(() => {
    if (open && profile?.tenant_id) {
      void loadSelfUsage();
    }
  }, [open, profile?.tenant_id, loadSelfUsage]);

  const handleSaveToken = async (event: React.FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError('');
    const previous = readAuthToken();
    writeAuthToken(tokenDraft);
    try {
      const me = await fetchJson('/auth/me') as Partial<AuthProfile>;
      if (!me || typeof me.tenant_id !== 'string') {
        throw new Error(t('身份校验返回格式无效'));
      }
      applyProfile(me as AuthProfile);
      await Promise.allSettled([
        loadModelRegistry(),
        listWorkspaces(),
        listSessions(false),
        loadPreferences(),
        loadSelfUsage(),
      ]);
      setOpen(false);
    } catch (err: unknown) {
      writeAuthToken(previous);
      setError((err as Error)?.message || t('凭证无效或已被吊销'));
    } finally {
      setBusy(false);
    }
  };

  const handleClearToken = async () => {
    writeAuthToken('');
    setTokenDraft('');
    setProfile(null);
    setUsage(null);
    delete document.body.dataset.tenantRole;
    await refreshProfile(true);
  };

  const roleLabel = profile
    ? (profile.is_admin ? t('管理员') : t('租户'))
    : t('身份');
  const displayLabel = profile
    ? (profile.display_name || profile.tenant_id)
    : (readAuthToken() ? t('已配置凭证') : t('本地默认'));

  return (
    <>
      <button
        id="topbar-tenant-btn"
        className="scope-chip tenant-scope"
        type="button"
        onClick={() => {
          setTokenDraft(readAuthToken());
          setError('');
          setOpen(true);
        }}
        title={t('查看当前租户配额或切换访问凭证')}
      >
        <svg className="app-icon" aria-hidden="true"><use href="#icon-shield"></use></svg>
        <span className="scope-chip-copy">
          <small>{roleLabel}</small>
          <strong id="topbar-tenant-label">{displayLabel}</strong>
        </span>
      </button>

      {open && (
        <div className="tenant-modal-backdrop" role="presentation" onClick={() => setOpen(false)}>
          <div
            id="tenant-auth-dialog"
            className="settings-shell tenant-auth-shell"
            role="dialog"
            aria-modal="true"
            aria-labelledby="tenant-auth-title"
            onClick={e => e.stopPropagation()}
          >
            <header className="dialog-header">
              <div>
                <h2 id="tenant-auth-title">{t('租户身份与访问凭证')}</h2>
                <p>{t('输入平台管理员密钥或已签发的 cgt_ 租户凭证以隔离模型、会话与配额。')}</p>
              </div>
              <button
                className="icon-button"
                type="button"
                aria-label={t('关闭身份窗口')}
                onClick={() => setOpen(false)}
              >
                <svg className="app-icon" aria-hidden="true"><use href="#icon-close"></use></svg>
              </button>
            </header>

            <div className="settings-body tenant-auth-body">
              {profile && (
                <section className="surface tenant-profile-card">
                  <div className="tenant-profile-header">
                    <div>
                      <strong>{profile.display_name || profile.tenant_id}</strong>
                      <code className="tenant-code-pill">{profile.tenant_id}</code>
                    </div>
                    <span className={`meta-badge ${profile.is_admin ? 'ok' : ''}`}>
                      {profile.is_admin ? t('平台管理员') : t('普通租户')}
                    </span>
                  </div>
                  <dl className="maas-stat-strip">
                    <div>
                      <dt>{t('RPM 上限')}</dt>
                      <dd>{profile.limits.rpm_limit ?? t('不限')}</dd>
                    </div>
                    <div>
                      <dt>{t('TPM 上限')}</dt>
                      <dd>{profile.limits.tpm_limit ?? t('不限')}</dd>
                    </div>
                    <div>
                      <dt>{t('并发上限')}</dt>
                      <dd>{profile.limits.concurrency_limit ?? t('不限')}</dd>
                    </div>
                    <div>
                      <dt>{t('已用 Token')}</dt>
                      <dd>{usage ? usage.summary.total_tokens.toLocaleString() : '0'}</dd>
                    </div>
                  </dl>
                  {usage && (
                    <p className="tenant-usage-note">
                      {t(
                        '累计请求 {0} 次（完成 {1} · 429 限流 {2} · 未知用量 {3}）',
                        String(usage.summary.total_requests),
                        String(usage.summary.completed_requests),
                        String(usage.summary.rejected_requests),
                        String(usage.summary.unknown_usage_requests),
                      )}
                    </p>
                  )}
                </section>
              )}

              <form className="tenant-token-form" onSubmit={handleSaveToken}>
                <label htmlFor="tenant-bearer-input">
                  <span>{t('访问凭证（Bearer Token）')}</span>
                  <input
                    id="tenant-bearer-input"
                    type="password"
                    autoComplete="off"
                    value={tokenDraft}
                    onChange={e => setTokenDraft(e.target.value)}
                    placeholder={t('粘贴 cgt_... 租户凭证或管理员密钥')}
                  />
                </label>
                {error && (
                  <p className="inline-checkpoint-error" role="alert">{error}</p>
                )}
                <div className="button-row tenant-auth-actions">
                  <button
                    className="button ghost"
                    type="button"
                    disabled={busy}
                    onClick={handleClearToken}
                  >
                    {t('清除本地凭证')}
                  </button>
                  <button
                    id="save-tenant-token-btn"
                    className="button primary"
                    type="submit"
                    disabled={busy}
                  >
                    {busy ? t('校验中…') : t('验证并切换身份')}
                  </button>
                </div>
              </form>
            </div>
          </div>
        </div>
      )}
    </>
  );
});
