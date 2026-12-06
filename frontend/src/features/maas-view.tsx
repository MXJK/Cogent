import { memo, useCallback, useEffect, useState } from 'react';
import { SectionTabs } from '../components/SectionTabs';
import { ViewPanel } from '../components/ViewPanel';
import { t } from '../lib/locale';
import { humanizeError, showToast } from '../runtime/feedback.js';
import { fetchJson } from '../runtime/http.js';

type WorkspaceGrant = { workspace_id: string; role: 'viewer' | 'editor' | 'admin' };

type TenantItem = {
  tenant_id: string;
  display_name: string;
  status: 'active' | 'disabled';
  is_admin: boolean;
  models: string[];
  workspaces: WorkspaceGrant[];
  rpm_limit: number | null;
  tpm_limit: number | null;
  concurrency_limit: number | null;
  active_token_count: number;
  usage_summary?: {
    total_requests: number;
    completed_requests: number;
    rejected_requests: number;
    total_tokens: number;
    unknown_usage_requests: number;
  };
};

type TokenItem = {
  id: string;
  tenant_id: string;
  name: string;
  token_prefix: string;
  created_at: string;
  last_used_at: string | null;
  revoked_at: string | null;
};

type PublicationItem = {
  alias: string;
  model_id: string;
  provider: string | null;
  model: string | null;
  display_name: string | null;
  enabled: boolean | null;
  revision: number;
  instances: Array<{ base_url: string; credential_file?: string | null }>;
};

type GatewayInstanceMetric = {
  alias: string;
  instance_id: string;
  upstream_host: string;
  state: string;
  in_flight: number;
  peak_in_flight: number;
  ejections: number;
  probes: number;
  recoveries: number;
};

type GatewayReplica = {
  url: string;
  gateway_id: string | null;
  lb_policy: string | null;
  healthy: boolean;
  error: string | null;
  admission: { allowed: number; rejected: number; error: number };
  instances: GatewayInstanceMetric[];
};

type UsageSummary = {
  total_requests: number;
  admitted_requests: number;
  completed_requests: number;
  failed_requests: number;
  cancelled_requests: number;
  rejected_requests: number;
  in_flight_requests: number;
  known_usage_requests: number;
  unknown_usage_requests: number;
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
  unknown_reserved_tokens: number;
};

type MaasAttempt = {
  attempt: number;
  instance_index: number;
  instance_id: string;
  upstream_host: string;
  status: string;
  http_status: number | null;
  error_code: string | null;
};

type MaasRequestRow = {
  request_id: string;
  tenant_id: string;
  alias: string;
  revision: number;
  gateway_id: string;
  run_id: string | null;
  session_id: string | null;
  status: string;
  http_status: number | null;
  error_code: string | null;
  usage_status: string;
  reserved_tokens: number;
  prompt_tokens: number | null;
  completion_tokens: number | null;
  total_tokens: number | null;
  created_at: string | null;
  attempts: MaasAttempt[];
};

type RegisteredModelOption = {
  id: string;
  provider: string;
  model: string;
  display_name: string;
  enabled: boolean;
};

type WorkspaceOption = {
  id: string;
  root_path: string;
};

const EMPTY_SUMMARY: UsageSummary = {
  total_requests: 0,
  admitted_requests: 0,
  completed_requests: 0,
  failed_requests: 0,
  cancelled_requests: 0,
  rejected_requests: 0,
  in_flight_requests: 0,
  known_usage_requests: 0,
  unknown_usage_requests: 0,
  prompt_tokens: 0,
  completion_tokens: 0,
  total_tokens: 0,
  unknown_reserved_tokens: 0,
};

function optionalPositiveInt(raw: string): number | null {
  const trimmed = raw.trim();
  if (!trimmed) return null;
  const parsed = Number.parseInt(trimmed, 10);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
}

export const MaasView = memo(function MaasView() {
  const [tenants, setTenants] = useState<TenantItem[]>([]);
  const [publications, setPublications] = useState<PublicationItem[]>([]);
  const [gateways, setGateways] = useState<GatewayReplica[]>([]);
  const [gatewaysConfigured, setGatewaysConfigured] = useState(false);
  const [registeredModels, setRegisteredModels] = useState<RegisteredModelOption[]>([]);
  const [workspaces, setWorkspaces] = useState<WorkspaceOption[]>([]);

  // Tenant editor state
  const [tenantId, setTenantId] = useState('');
  const [displayName, setDisplayName] = useState('');
  const [tenantStatus, setTenantStatus] = useState<'active' | 'disabled'>('active');
  const [rpmLimit, setRpmLimit] = useState('');
  const [tpmLimit, setTpmLimit] = useState('');
  const [concurrencyLimit, setConcurrencyLimit] = useState('');
  const [selectedAliases, setSelectedAliases] = useState<string[]>([]);
  const [selectedWorkspaces, setSelectedWorkspaces] = useState<Record<string, 'viewer' | 'editor' | 'admin'>>({});

  // Token drawer state
  const [activeTokenTenant, setActiveTokenTenant] = useState('');
  const [tenantTokens, setTenantTokens] = useState<TokenItem[]>([]);
  const [newTokenName, setNewTokenName] = useState('default');
  const [freshIssuedKey, setFreshIssuedKey] = useState<{ tenantId: string; key: string; name: string } | null>(null);

  // Publication editor state
  const [pubAlias, setPubAlias] = useState('');
  const [pubModelId, setPubModelId] = useState('');
  const [pubInstances, setPubInstances] = useState<Array<{ base_url: string; credential_file: string }>>([
    { base_url: 'http://maas-fixture:8081/v1', credential_file: '' },
  ]);

  // Metering filter & state
  const [usageTenantFilter, setUsageTenantFilter] = useState('');
  const [usageStatusFilter, setUsageStatusFilter] = useState('');
  const [usageSummary, setUsageSummary] = useState<UsageSummary>(EMPTY_SUMMARY);
  const [perTenantSummaries, setPerTenantSummaries] = useState<Array<{ tenant_id: string } & UsageSummary>>([]);
  const [requestRows, setRequestRows] = useState<MaasRequestRow[]>([]);

  const loadUsage = useCallback(async (tenantFilter: string, statusFilter: string) => {
    if (tenantFilter) {
      const qs = new URLSearchParams({ limit: '100' });
      if (statusFilter) qs.set('usage_status', statusFilter);
      const report = await fetchJson(`/maas/tenants/${encodeURIComponent(tenantFilter)}/usage?${qs.toString()}`) as {
        summary?: UsageSummary;
        requests?: MaasRequestRow[];
      };
      setUsageSummary(report.summary || EMPTY_SUMMARY);
      setPerTenantSummaries([]);
      setRequestRows(report.requests || []);
    } else {
      const report = await fetchJson('/maas/usage?limit=100') as {
        summary?: UsageSummary;
        tenants?: Array<{ tenant_id: string } & UsageSummary>;
        unknown_usage_requests?: MaasRequestRow[];
      };
      setUsageSummary(report.summary || EMPTY_SUMMARY);
      setPerTenantSummaries(report.tenants || []);
      setRequestRows(report.unknown_usage_requests || []);
    }
  }, []);

  const refreshAll = useCallback(async () => {
    const [tenantsRes, pubsRes, gwRes, modelsRes, wsRes] = await Promise.allSettled([
      fetchJson('/tenants'),
      fetchJson('/maas/models'),
      fetchJson('/maas/gateways'),
      fetchJson('/model-registry'),
      fetchJson('/workspaces'),
    ]);
    if (tenantsRes.status === 'fulfilled') {
      const list = ((tenantsRes.value as { tenants?: TenantItem[] })?.tenants) || [];
      setTenants(list);
    }
    if (pubsRes.status === 'fulfilled') {
      const list = ((pubsRes.value as { publications?: PublicationItem[] })?.publications) || [];
      setPublications(list);
    }
    if (gwRes.status === 'fulfilled') {
      const gw = gwRes.value as { configured?: boolean; gateways?: GatewayReplica[] };
      setGatewaysConfigured(Boolean(gw?.configured));
      setGateways(gw?.gateways || []);
    }
    if (modelsRes.status === 'fulfilled') {
      const models = ((modelsRes.value as { models?: RegisteredModelOption[] })?.models) || [];
      setRegisteredModels(models);
      setPubModelId(current => current || models[0]?.id || '');
    }
    if (wsRes.status === 'fulfilled') {
      const wsList = ((wsRes.value as { workspaces?: WorkspaceOption[] })?.workspaces) || [];
      setWorkspaces(wsList);
    }
    try {
      await loadUsage(usageTenantFilter, usageStatusFilter);
    } catch {
      // Ignore usage load failures during unauthenticated render.
    }
  }, [loadUsage, usageTenantFilter, usageStatusFilter]);

  useEffect(() => {
    const onActivate = () => { void refreshAll(); };
    window.addEventListener('cogent:maas-activated', onActivate);
    window.addEventListener('cogent:auth-changed', onActivate);
    return () => {
      window.removeEventListener('cogent:maas-activated', onActivate);
      window.removeEventListener('cogent:auth-changed', onActivate);
    };
  }, [refreshAll]);

  const resetTenantForm = () => {
    setTenantId('');
    setDisplayName('');
    setTenantStatus('active');
    setRpmLimit('');
    setTpmLimit('');
    setConcurrencyLimit('');
    setSelectedAliases([]);
    setSelectedWorkspaces({});
  };

  const editTenant = (item: TenantItem) => {
    setTenantId(item.tenant_id);
    setDisplayName(item.display_name);
    setTenantStatus(item.status);
    setRpmLimit(item.rpm_limit != null ? String(item.rpm_limit) : '');
    setTpmLimit(item.tpm_limit != null ? String(item.tpm_limit) : '');
    setConcurrencyLimit(item.concurrency_limit != null ? String(item.concurrency_limit) : '');
    setSelectedAliases([...item.models]);
    const wsMap: Record<string, 'viewer' | 'editor' | 'admin'> = {};
    for (const grant of item.workspaces || []) {
      wsMap[grant.workspace_id] = grant.role;
    }
    setSelectedWorkspaces(wsMap);
  };

  const handleSaveTenant = async (event: React.FormEvent) => {
    event.preventDefault();
    const id = tenantId.trim();
    if (!id) {
      showToast(t('请填写租户 ID'), 'warning');
      return;
    }
    try {
      const workspacePayload: WorkspaceGrant[] = Object.entries(selectedWorkspaces).map(
        ([workspace_id, role]) => ({ workspace_id, role }),
      );
      await fetchJson(`/tenants/${encodeURIComponent(id)}`, {
        method: 'PUT',
        body: JSON.stringify({
          display_name: displayName.trim() || id,
          status: tenantStatus,
          models: selectedAliases,
          workspaces: workspacePayload,
          rpm_limit: optionalPositiveInt(rpmLimit),
          tpm_limit: optionalPositiveInt(tpmLimit),
          concurrency_limit: optionalPositiveInt(concurrencyLimit),
        }),
      });
      showToast(t('租户配置已保存'), 'ok');
      await refreshAll();
    } catch (err) {
      showToast(humanizeError(err), 'error');
    }
  };

  const handleDeleteTenant = async (id: string) => {
    try {
      await fetchJson(`/tenants/${encodeURIComponent(id)}`, { method: 'DELETE' });
      if (activeTokenTenant === id) {
        setActiveTokenTenant('');
        setTenantTokens([]);
      }
      showToast(t('租户已删除'), 'ok');
      await refreshAll();
    } catch (err) {
      showToast(humanizeError(err), 'error');
    }
  };

  const openTokensForTenant = async (id: string) => {
    setActiveTokenTenant(id);
    try {
      const res = await fetchJson(`/tenants/${encodeURIComponent(id)}/tokens`) as { tokens?: TokenItem[] };
      setTenantTokens(res.tokens || []);
    } catch (err) {
      showToast(humanizeError(err), 'error');
    }
  };

  const handleIssueToken = async (event: React.FormEvent) => {
    event.preventDefault();
    if (!activeTokenTenant) return;
    try {
      const issued = await fetchJson(`/tenants/${encodeURIComponent(activeTokenTenant)}/tokens`, {
        method: 'POST',
        body: JSON.stringify({ name: newTokenName.trim() || 'default' }),
      }) as { api_key: string; name: string };
      setFreshIssuedKey({
        tenantId: activeTokenTenant,
        key: issued.api_key,
        name: issued.name,
      });
      await openTokensForTenant(activeTokenTenant);
      await refreshAll();
      showToast(t('租户凭证已签发，请立即复制保存'), 'ok');
    } catch (err) {
      showToast(humanizeError(err), 'error');
    }
  };

  const handleRevokeToken = async (tokenId: string) => {
    if (!activeTokenTenant) return;
    try {
      await fetchJson(
        `/tenants/${encodeURIComponent(activeTokenTenant)}/tokens/${encodeURIComponent(tokenId)}`,
        { method: 'DELETE' },
      );
      await openTokensForTenant(activeTokenTenant);
      await refreshAll();
      showToast(t('凭证已吊销'), 'ok');
    } catch (err) {
      showToast(humanizeError(err), 'error');
    }
  };

  const handleSavePublication = async (event: React.FormEvent) => {
    event.preventDefault();
    const alias = pubAlias.trim();
    if (!alias || !pubModelId) {
      showToast(t('请填写发布别名并选择已注册模型'), 'warning');
      return;
    }
    const instances = pubInstances
      .map(inst => ({
        base_url: inst.base_url.trim(),
        ...(inst.credential_file.trim() ? { credential_file: inst.credential_file.trim() } : {}),
      }))
      .filter(inst => inst.base_url);
    if (!instances.length) {
      showToast(t('请至少配置一个上游推理实例地址'), 'warning');
      return;
    }
    try {
      await fetchJson(`/maas/models/${encodeURIComponent(alias)}`, {
        method: 'PUT',
        body: JSON.stringify({ model_id: pubModelId, instances }),
      });
      showToast(t('模型实例池已发布'), 'ok');
      await refreshAll();
    } catch (err) {
      showToast(humanizeError(err), 'error');
    }
  };

  const handleUnpublish = async (alias: string) => {
    try {
      await fetchJson(`/maas/models/${encodeURIComponent(alias)}`, { method: 'DELETE' });
      showToast(t('已取消发布模型别名'), 'ok');
      await refreshAll();
    } catch (err) {
      showToast(humanizeError(err), 'error');
    }
  };

  const toggleAlias = (alias: string) => {
    setSelectedAliases(prev =>
      prev.includes(alias) ? prev.filter(item => item !== alias) : [...prev, alias],
    );
  };

  const toggleWorkspace = (workspaceId: string) => {
    setSelectedWorkspaces(prev => {
      const next = { ...prev };
      if (workspaceId in next) delete next[workspaceId];
      else next[workspaceId] = 'editor';
      return next;
    });
  };

  return (
    <ViewPanel id="maas-view" aria-labelledby="maas-title" view="maas" className="view-panel">
      <header className="view-header compact">
        <div>
          <h1 id="maas-title">{t('租户与 MaaS')}</h1>
          <p>{t('管理 Cogent 租户身份、模型与工作区授权、跨副本准入限额及内部 Go 推理网关实例池。')}</p>
        </div>
        <button
          id="refresh-maas-btn"
          className="button secondary"
          type="button"
          onClick={() => { void refreshAll(); }}
        >
          {t('刷新状态')}
        </button>
      </header>

      <SectionTabs
        id="maas"
        tabs={[
          {
            label: t('租户与配额'),
            content: (
              <div className="maas-layout-grid">
                <article className="surface">
                  <div className="surface-heading">
                    <div>
                      <h2>{t('配置租户')}</h2>
                      <p>{t('原子更新租户可用模型别名、工作区角色及滚动窗口 RPM / TPM / 并发上限。')}</p>
                    </div>
                    <button className="text-button" type="button" onClick={resetTenantForm}>
                      {t('新建空白')}
                    </button>
                  </div>
                  <form className="maas-form" onSubmit={handleSaveTenant}>
                    <div className="maas-form-row">
                      <label htmlFor="maas-tenant-id-input">
                        {t('租户 ID')}
                        <input
                          id="maas-tenant-id-input"
                          value={tenantId}
                          onChange={e => setTenantId(e.target.value)}
                          placeholder="team-alpha"
                          maxLength={96}
                        />
                      </label>
                      <label htmlFor="maas-tenant-name-input">
                        {t('显示名称')}
                        <input
                          id="maas-tenant-name-input"
                          value={displayName}
                          onChange={e => setDisplayName(e.target.value)}
                          placeholder={t('例如：核心研发组')}
                          maxLength={120}
                        />
                      </label>
                      <label htmlFor="maas-tenant-status-select">
                        {t('状态')}
                        <select
                          id="maas-tenant-status-select"
                          value={tenantStatus}
                          onChange={e => setTenantStatus(e.target.value as 'active' | 'disabled')}
                        >
                          <option value="active">{t('启用')}</option>
                          <option value="disabled">{t('禁用')}</option>
                        </select>
                      </label>
                    </div>

                    <div className="maas-form-row">
                      <label htmlFor="maas-rpm-input">
                        {t('RPM 上限（每分钟请求）')}
                        <input
                          id="maas-rpm-input"
                          type="number"
                          min={1}
                          value={rpmLimit}
                          onChange={e => setRpmLimit(e.target.value)}
                          placeholder={t('留空为不限')}
                        />
                      </label>
                      <label htmlFor="maas-tpm-input">
                        {t('TPM 上限（每分钟 Token）')}
                        <input
                          id="maas-tpm-input"
                          type="number"
                          min={1}
                          value={tpmLimit}
                          onChange={e => setTpmLimit(e.target.value)}
                          placeholder={t('留空为不限')}
                        />
                      </label>
                      <label htmlFor="maas-conc-input">
                        {t('并发租约上限')}
                        <input
                          id="maas-conc-input"
                          type="number"
                          min={1}
                          value={concurrencyLimit}
                          onChange={e => setConcurrencyLimit(e.target.value)}
                          placeholder={t('留空为不限')}
                        />
                      </label>
                    </div>

                    <fieldset className="maas-grant-box">
                      <legend>{t('授权已发布 MaaS 模型别名')}</legend>
                      {publications.length === 0 ? (
                        <p className="maas-muted">{t('尚未发布任何 MaaS 模型别名，请先前往“实例池与网关”发布。')}</p>
                      ) : (
                        <div className="maas-check-grid">
                          {publications.map(pub => (
                            <label key={pub.alias} className="check-field">
                              <input
                                type="checkbox"
                                checked={selectedAliases.includes(pub.alias)}
                                onChange={() => toggleAlias(pub.alias)}
                              />
                              <span>
                                <strong>{pub.alias}</strong>
                                {pub.provider && pub.model ? ` (${pub.provider}/${pub.model})` : ''}
                              </span>
                            </label>
                          ))}
                        </div>
                      )}
                    </fieldset>

                    <fieldset className="maas-grant-box">
                      <legend>{t('授权工作区访问')}</legend>
                      {workspaces.length === 0 ? (
                        <p className="maas-muted">{t('暂无已登记工作区。')}</p>
                      ) : (
                        <div className="maas-workspace-grants">
                          {workspaces.map(ws => {
                            const checked = ws.id in selectedWorkspaces;
                            return (
                              <div key={ws.id} className="maas-ws-grant-row">
                                <label className="check-field">
                                  <input
                                    type="checkbox"
                                    checked={checked}
                                    onChange={() => toggleWorkspace(ws.id)}
                                  />
                                  <span><strong>{ws.id}</strong> <code>{ws.root_path}</code></span>
                                </label>
                                {checked && (
                                  <select
                                    aria-label={t('工作区角色')}
                                    value={selectedWorkspaces[ws.id]}
                                    onChange={e =>
                                      setSelectedWorkspaces(prev => ({
                                        ...prev,
                                        [ws.id]: e.target.value as 'viewer' | 'editor' | 'admin',
                                      }))
                                    }
                                  >
                                    <option value="viewer">{t('只读 (viewer)')}</option>
                                    <option value="editor">{t('读写 (editor)')}</option>
                                    <option value="admin">{t('管理 (admin)')}</option>
                                  </select>
                                )}
                              </div>
                            );
                          })}
                        </div>
                      )}
                    </fieldset>

                    <div className="surface-actions">
                      <span className="maas-muted">{t('保存后对新请求与网关准入立即生效。')}</span>
                      <button id="save-maas-tenant-btn" className="button primary" type="submit">
                        {t('保存租户配置')}
                      </button>
                    </div>
                  </form>
                </article>

                <article className="surface">
                  <div className="surface-heading">
                    <div>
                      <h2>{t('已登记租户')}</h2>
                      <p>{t('为租户签发或吊销 cgt_ 访问凭证。明文凭证仅在签发当次展示一次。')}</p>
                    </div>
                    <span className="meta-badge">{String(tenants.length)}</span>
                  </div>

                  {freshIssuedKey && (
                    <div className="maas-secret-banner" role="status">
                      <div>
                        <strong>{t('新签发凭证（仅显示一次）：{0}', freshIssuedKey.tenantId)}</strong>
                        <code id="fresh-tenant-token-value">{freshIssuedKey.key}</code>
                      </div>
                      <button
                        className="button ghost"
                        type="button"
                        onClick={() => setFreshIssuedKey(null)}
                      >
                        {t('已保存，关闭')}
                      </button>
                    </div>
                  )}

                  {tenants.length === 0 ? (
                    <div className="empty-state">{t('点击右上角“刷新状态”加载租户列表。')}</div>
                  ) : (
                    <div className="maas-card-list">
                      {tenants.map(item => (
                        <div key={item.tenant_id} className="maas-item-card">
                          <div className="maas-item-header">
                            <div>
                              <strong>{item.display_name}</strong>
                              <code className="tenant-code-pill">{item.tenant_id}</code>
                              {item.is_admin && <span className="meta-badge ok">{t('平台管理员')}</span>}
                              {item.status !== 'active' && <span className="meta-badge error">{t('已禁用')}</span>}
                            </div>
                            <div className="button-row">
                              <button className="button ghost" type="button" onClick={() => editTenant(item)}>
                                {t('编辑')}
                              </button>
                              <button
                                className="button secondary"
                                type="button"
                                onClick={() => { void openTokensForTenant(item.tenant_id); }}
                              >
                                {t('凭证 ({0})', String(item.active_token_count))}
                              </button>
                              {!item.is_admin && (
                                <button
                                  className="button ghost"
                                  type="button"
                                  onClick={() => { void handleDeleteTenant(item.tenant_id); }}
                                >
                                  {t('删除')}
                                </button>
                              )}
                            </div>
                          </div>

                          <div className="maas-meta-pills">
                            <span>{t('RPM：{0}', item.rpm_limit != null ? String(item.rpm_limit) : t('不限'))}</span>
                            <span>{t('TPM：{0}', item.tpm_limit != null ? String(item.tpm_limit) : t('不限'))}</span>
                            <span>{t('并发：{0}', item.concurrency_limit != null ? String(item.concurrency_limit) : t('不限'))}</span>
                            <span>
                              {t(
                                '模型：{0}',
                                item.is_admin
                                  ? t('全部已发布模型')
                                  : (item.models.length ? item.models.join(', ') : t('无授权')),
                              )}
                            </span>
                            {!item.is_admin && (
                              <span>
                                {t(
                                  '工作区：{0}',
                                  item.workspaces.length
                                    ? item.workspaces.map(w => `${w.workspace_id}:${w.role}`).join(', ')
                                    : t('无授权'),
                                )}
                              </span>
                            )}
                          </div>

                          {activeTokenTenant === item.tenant_id && (
                            <div className="maas-token-panel">
                              <form className="maas-inline-form" onSubmit={handleIssueToken}>
                                <input
                                  aria-label={t('凭证备注名称')}
                                  value={newTokenName}
                                  onChange={e => setNewTokenName(e.target.value)}
                                  placeholder={t('凭证用途备注（如 web / cli）')}
                                  maxLength={80}
                                />
                                <button className="button primary" type="submit">
                                  {t('签发新凭证')}
                                </button>
                              </form>
                              <ul className="maas-token-list">
                                {tenantTokens.length === 0 ? (
                                  <li className="maas-muted">{t('该租户尚未签发凭证。')}</li>
                                ) : (
                                  tenantTokens.map(tok => (
                                    <li key={tok.id}>
                                      <div>
                                        <code>{tok.token_prefix}…</code>
                                        <strong>{tok.name}</strong>
                                        {tok.revoked_at ? (
                                          <span className="meta-badge error">{t('已吊销')}</span>
                                        ) : (
                                          <span className="meta-badge ok">{t('有效')}</span>
                                        )}
                                      </div>
                                      {!tok.revoked_at && (
                                        <button
                                          className="text-button"
                                          type="button"
                                          onClick={() => { void handleRevokeToken(tok.id); }}
                                        >
                                          {t('吊销')}
                                        </button>
                                      )}
                                    </li>
                                  ))
                                )}
                              </ul>
                            </div>
                          )}
                        </div>
                      ))}
                    </div>
                  )}
                </article>
              </div>
            ),
          },
          {
            label: t('实例池与网关'),
            content: (
              <div className="maas-layout-grid">
                <article className="surface">
                  <div className="surface-heading">
                    <div>
                      <h2>{t('内部 Go 推理网关副本')}</h2>
                      <p>{t('仅对 Cogent 后端开放内部协议，执行跨副本 Redis 准入、P2C/轮询选路与连续失败熔断摘除。')}</p>
                    </div>
                  </div>
                  {!gatewaysConfigured ? (
                    <div className="empty-state">{t('当前环境未配置 MAAS_GATEWAY_URL（使用本地直连 Provider 模式）。')}</div>
                  ) : (
                    <div className="maas-card-list">
                      {gateways.map(gw => (
                        <div key={gw.url} className="maas-item-card">
                          <div className="maas-item-header">
                            <div>
                              <strong>{gw.gateway_id || gw.url}</strong>
                              <code className="tenant-code-pill">{gw.lb_policy || '—'}</code>
                            </div>
                            <span className={`meta-badge ${gw.healthy ? 'ok' : 'error'}`}>
                              {gw.healthy ? t('在线') : t('离线')}
                            </span>
                          </div>
                          <div className="maas-meta-pills">
                            <span>{t('准入放行：{0}', String(gw.admission.allowed))}</span>
                            <span>{t('429 拦截：{0}', String(gw.admission.rejected))}</span>
                            {gw.error && <span>{gw.error}</span>}
                          </div>
                          {gw.instances.length > 0 && (
                            <table className="maas-mini-table">
                              <thead>
                                <tr>
                                  <th>{t('别名')}</th>
                                  <th>{t('实例')}</th>
                                  <th>{t('状态')}</th>
                                  <th>{t('在途 / 峰值')}</th>
                                  <th>{t('摘除 / 恢复')}</th>
                                </tr>
                              </thead>
                              <tbody>
                                {gw.instances.map(inst => (
                                  <tr key={`${inst.alias}-${inst.instance_id}`}>
                                    <td><code>{inst.alias}</code></td>
                                    <td>{inst.upstream_host || inst.instance_id.slice(0, 8)}</td>
                                    <td>{inst.state}</td>
                                    <td>{`${inst.in_flight} / ${inst.peak_in_flight}`}</td>
                                    <td>{`${inst.ejections} / ${inst.recoveries}`}</td>
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                          )}
                        </div>
                      ))}
                    </div>
                  )}
                </article>

                <article className="surface">
                  <div className="surface-heading">
                    <div>
                      <h2>{t('发布模型实例池')}</h2>
                      <p>{t('将模型管理中已注册的逻辑模型绑定到内部推理实例池，生成带版本号的路由别名。')}</p>
                    </div>
                  </div>
                  <form className="maas-form" onSubmit={handleSavePublication}>
                    <div className="maas-form-row">
                      <label htmlFor="maas-pub-alias-input">
                        {t('公开模型别名')}
                        <input
                          id="maas-pub-alias-input"
                          value={pubAlias}
                          onChange={e => setPubAlias(e.target.value)}
                          placeholder="qwen-coder"
                          maxLength={96}
                        />
                      </label>
                      <label htmlFor="maas-pub-model-select">
                        {t('关联注册模型')}
                        <select
                          id="maas-pub-model-select"
                          value={pubModelId}
                          onChange={e => setPubModelId(e.target.value)}
                        >
                          <option value="">{t('请选择注册模型')}</option>
                          {registeredModels.map(m => (
                            <option key={m.id} value={m.id}>
                              {`${m.display_name} (${m.provider}/${m.model})`}
                            </option>
                          ))}
                        </select>
                      </label>
                    </div>

                    <div className="maas-instances-editor">
                      {pubInstances.map((inst, index) => (
                        <div key={index} className="maas-form-row">
                          <label>
                            {t('实例 Base URL #{0}', String(index + 1))}
                            <input
                              value={inst.base_url}
                              onChange={e =>
                                setPubInstances(prev =>
                                  prev.map((row, idx) =>
                                    idx === index ? { ...row, base_url: e.target.value } : row,
                                  ),
                                )
                              }
                              placeholder="http://maas-fixture:8081/v1"
                            />
                          </label>
                          <label>
                            {t('凭证文件名（可选）')}
                            <input
                              value={inst.credential_file}
                              onChange={e =>
                                setPubInstances(prev =>
                                  prev.map((row, idx) =>
                                    idx === index ? { ...row, credential_file: e.target.value } : row,
                                  ),
                                )
                              }
                              placeholder="backend-a"
                            />
                          </label>
                          {pubInstances.length > 1 && (
                            <button
                              className="button ghost"
                              type="button"
                              onClick={() =>
                                setPubInstances(prev => prev.filter((_, idx) => idx !== index))
                              }
                            >
                              {t('移除实例')}
                            </button>
                          )}
                        </div>
                      ))}
                      <button
                        className="text-button"
                        type="button"
                        onClick={() =>
                          setPubInstances(prev => [...prev, { base_url: '', credential_file: '' }])
                        }
                      >
                        {t('+ 添加负载均衡实例')}
                      </button>
                    </div>

                    <div className="surface-actions">
                      <span className="maas-muted">{t('更新实例池会自动递增版本号，网关即时感知。')}</span>
                      <button id="save-maas-publication-btn" className="button primary" type="submit">
                        {t('发布模型别名')}
                      </button>
                    </div>
                  </form>

                  <div className="maas-card-list">
                    {publications.map(pub => (
                      <div key={pub.alias} className="maas-item-card">
                        <div className="maas-item-header">
                          <div>
                            <strong>{pub.alias}</strong>
                            <code className="tenant-code-pill">{`v${pub.revision}`}</code>
                            <span className="maas-muted">
                              {pub.provider && pub.model ? `${pub.provider}/${pub.model}` : pub.model_id}
                            </span>
                          </div>
                          <div className="button-row">
                            <button
                              className="button ghost"
                              type="button"
                              onClick={() => {
                                setPubAlias(pub.alias);
                                setPubModelId(pub.model_id);
                                setPubInstances(
                                  pub.instances.map(i => ({
                                    base_url: i.base_url,
                                    credential_file: i.credential_file || '',
                                  })),
                                );
                              }}
                            >
                              {t('载入编辑')}
                            </button>
                            <button
                              className="button ghost"
                              type="button"
                              onClick={() => { void handleUnpublish(pub.alias); }}
                            >
                              {t('取消发布')}
                            </button>
                          </div>
                        </div>
                        <div className="maas-meta-pills">
                          {pub.instances.map((inst, idx) => (
                            <code key={idx}>{inst.base_url}</code>
                          ))}
                        </div>
                      </div>
                    ))}
                  </div>
                </article>
              </div>
            ),
          },
          {
            label: t('计量与限流审计'),
            content: (
              <div className="maas-metering-stack">
                <article className="surface">
                  <div className="surface-heading">
                    <div>
                      <h2>{t('MaaS 请求与 Token 账本')}</h2>
                      <p>{t('从网关请求表幂等单次聚合；流中断缺失上游 usage 的请求单列标记为 unknown 并保留预留额度。')}</p>
                    </div>
                    <div className="maas-filter-bar">
                      <select
                        aria-label={t('按租户筛选')}
                        value={usageTenantFilter}
                        onChange={e => {
                          const next = e.target.value;
                          setUsageTenantFilter(next);
                          void loadUsage(next, usageStatusFilter);
                        }}
                      >
                        <option value="">{t('全部租户汇总')}</option>
                        {tenants.map(item => (
                          <option key={item.tenant_id} value={item.tenant_id}>
                            {`${item.display_name} (${item.tenant_id})`}
                          </option>
                        ))}
                      </select>
                      {usageTenantFilter && (
                        <select
                          aria-label={t('按用量状态筛选')}
                          value={usageStatusFilter}
                          onChange={e => {
                            const next = e.target.value;
                            setUsageStatusFilter(next);
                            void loadUsage(usageTenantFilter, next);
                          }}
                        >
                          <option value="">{t('全部用量状态')}</option>
                          <option value="known">known</option>
                          <option value="unknown">unknown</option>
                          <option value="not_applicable">not_applicable</option>
                        </select>
                      )}
                    </div>
                  </div>

                  <dl className="maas-stat-strip">
                    <div><dt>{t('总请求')}</dt><dd>{usageSummary.total_requests}</dd></div>
                    <div><dt>{t('已完成')}</dt><dd>{usageSummary.completed_requests}</dd></div>
                    <div><dt>{t('429 限流拒绝')}</dt><dd>{usageSummary.rejected_requests}</dd></div>
                    <div><dt>{t('失败 / 取消')}</dt><dd>{usageSummary.failed_requests + usageSummary.cancelled_requests}</dd></div>
                    <div><dt>{t('已知总 Token')}</dt><dd>{usageSummary.total_tokens.toLocaleString()}</dd></div>
                    <div><dt>{t('未知用量预留')}</dt><dd>{`${usageSummary.unknown_usage_requests} (${usageSummary.unknown_reserved_tokens})`}</dd></div>
                  </dl>

                  {perTenantSummaries.length > 0 && (
                    <table className="maas-mini-table">
                      <thead>
                        <tr>
                          <th>{t('租户')}</th>
                          <th>{t('总请求')}</th>
                          <th>{t('已完成')}</th>
                          <th>{t('429 拒绝')}</th>
                          <th>{t('已知 Token')}</th>
                          <th>{t('未知用量笔数')}</th>
                        </tr>
                      </thead>
                      <tbody>
                        {perTenantSummaries.map(row => (
                          <tr key={row.tenant_id}>
                            <td>
                              <button
                                className="text-button"
                                type="button"
                                onClick={() => {
                                  setUsageTenantFilter(row.tenant_id);
                                  void loadUsage(row.tenant_id, usageStatusFilter);
                                }}
                              >
                                {row.tenant_id}
                              </button>
                            </td>
                            <td>{row.total_requests}</td>
                            <td>{row.completed_requests}</td>
                            <td>{row.rejected_requests}</td>
                            <td>{row.total_tokens.toLocaleString()}</td>
                            <td>{row.unknown_usage_requests}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  )}

                  {requestRows.length > 0 && (
                    <div className="maas-request-list">
                      {requestRows.map(req => (
                        <div key={req.request_id} className="maas-item-card">
                          <div className="maas-item-header">
                            <div>
                              <code>{req.request_id.slice(0, 16)}</code>
                              <strong>{`${req.tenant_id} → ${req.alias} (v${req.revision})`}</strong>
                              <span className="meta-badge">{req.status}</span>
                              <span className="meta-badge">{`usage:${req.usage_status}`}</span>
                            </div>
                            <span className="maas-muted">{req.gateway_id}</span>
                          </div>
                          <div className="maas-meta-pills">
                            {req.total_tokens != null ? (
                              <span>{`Tokens: ${req.prompt_tokens ?? 0} + ${req.completion_tokens ?? 0} = ${req.total_tokens}`}</span>
                            ) : (
                              <span>{t('预留 Token：{0}', String(req.reserved_tokens))}</span>
                            )}
                            {req.error_code && <span>{`error: ${req.error_code}`}</span>}
                            {req.run_id && <span>{`Run: ${req.run_id}`}</span>}
                            {req.attempts.map(att => (
                              <code key={att.attempt}>
                                {`#${att.attempt} ${att.upstream_host || att.instance_id.slice(0, 8)} (${att.http_status ?? att.status})`}
                              </code>
                            ))}
                          </div>
                        </div>
                      ))}
                    </div>
                  )}
                </article>
              </div>
            ),
          },
        ]}
      />
    </ViewPanel>
  );
});
