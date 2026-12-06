import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, expect, it, vi } from 'vitest';
import { Workbench } from '../src/app/Workbench';
import { navigation } from '../src/app/navigation';
import { readAuthToken, writeAuthToken } from '../src/lib/api';
import { disposeResources } from '../src/lib/resources';

afterEach(() => {
  disposeResources();
  writeAuthToken('');
  delete document.body.dataset.tenantRole;
  act(() => navigation.set('chat'));
  vi.unstubAllGlobals();
});

it('attaches Bearer token after tenant sign-in and sets non-admin role on document body', async () => {
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    const auth = new Headers(init?.headers).get('Authorization');
    if (url.includes('/auth/me')) {
      if (auth === 'Bearer cgt_alpha_secret') {
        return new Response(JSON.stringify({
          tenant_id: 'alpha',
          actor_user_id: 'tenant:alpha',
          display_name: 'Alpha Team',
          is_admin: false,
          auth_mode: 'tenant_token',
          status: 'active',
          models: ['qwen-coder'],
          workspaces: [{ workspace_id: 'ws-alpha', role: 'editor' }],
          limits: { rpm_limit: 30, tpm_limit: 20000, concurrency_limit: 2 },
          maas_enabled: true,
        }));
      }
      return new Response(JSON.stringify({ detail: 'Bearer required' }), { status: 401 });
    }
    if (url.includes('/tenants/me/usage')) {
      return new Response(JSON.stringify({
        summary: {
          total_requests: 4,
          completed_requests: 3,
          rejected_requests: 1,
          failed_requests: 0,
          total_tokens: 512,
          unknown_usage_requests: 0,
        },
      }));
    }
    return new Response(JSON.stringify({ connections: [], models: [], workspaces: [], sessions: [] }));
  });
  vi.stubGlobal('fetch', fetchMock);

  render(<Workbench />);
  // 401 on /auth/me triggers cogent:auth-required and opens the credential dialog.
  const input = await screen.findByLabelText('访问凭证（Bearer Token）');
  fireEvent.change(input, { target: { value: 'cgt_alpha_secret' } });
  fireEvent.click(screen.getByRole('button', { name: '验证并切换身份' }));

  await waitFor(() => expect(document.getElementById('topbar-tenant-label')?.textContent).toBe('Alpha Team'));
  expect(readAuthToken()).toBe('cgt_alpha_secret');
  expect(document.body.dataset.tenantRole).toBe('tenant');
});

it('renders Tenants & MaaS management tabs, issues a tenant token once, and shows gateway health', async () => {
  writeAuthToken('admin-secret-token-2026');
  const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
    if (url.includes('/auth/me')) {
      return new Response(JSON.stringify({
        tenant_id: 'owner',
        actor_user_id: 'owner',
        display_name: 'Platform Admin',
        is_admin: true,
        auth_mode: 'tenant_token',
        status: 'active',
        models: [],
        workspaces: [],
        limits: { rpm_limit: null, tpm_limit: null, concurrency_limit: null },
        maas_enabled: true,
      }));
    }
    if (url.endsWith('/api/v1/tenants')) {
      return new Response(JSON.stringify({
        tenants: [{
          tenant_id: 'team-alpha',
          display_name: 'Alpha Org',
          status: 'active',
          is_admin: false,
          models: ['coder-v1'],
          workspaces: [{ workspace_id: 'ws-main', role: 'editor' }],
          rpm_limit: 20,
          tpm_limit: 50000,
          concurrency_limit: 4,
          active_token_count: 1,
        }],
      }));
    }
    if (url.includes('/tenants/team-alpha/tokens') && init?.method === 'POST') {
      return new Response(JSON.stringify({
        id: 'tok-1',
        tenant_id: 'team-alpha',
        name: 'cli',
        token_prefix: 'cgt_abcd1234',
        api_key: 'cgt_abcd1234_full_secret_once',
      }), { status: 201 });
    }
    if (url.includes('/tenants/team-alpha/tokens')) {
      return new Response(JSON.stringify({
        tokens: [{
          id: 'tok-1',
          tenant_id: 'team-alpha',
          name: 'cli',
          token_prefix: 'cgt_abcd1234',
          created_at: '2026-12-05T00:00:00Z',
          last_used_at: null,
          revoked_at: null,
        }],
      }));
    }
    if (url.includes('/maas/models')) {
      return new Response(JSON.stringify({
        publications: [{
          alias: 'coder-v1',
          model_id: 'm1',
          provider: 'openai',
          model: 'gpt-coder',
          display_name: 'GPT Coder',
          enabled: true,
          revision: 3,
          instances: [{ base_url: 'http://maas-fixture:8081/v1' }],
        }],
      }));
    }
    if (url.includes('/maas/gateways')) {
      return new Response(JSON.stringify({
        configured: true,
        gateways: [{
          url: 'http://maas-gateway:8080',
          gateway_id: 'maas-gateway-1',
          lb_policy: 'p2c',
          healthy: true,
          error: null,
          admission: { allowed: 12, rejected: 2, error: 0 },
          instances: [{
            alias: 'coder-v1',
            instance_id: 'inst00112233',
            upstream_host: 'maas-fixture:8081',
            state: 'healthy',
            in_flight: 0,
            peak_in_flight: 3,
            ejections: 0,
            probes: 0,
            recoveries: 0,
          }],
        }],
      }));
    }
    if (url.includes('/maas/usage')) {
      return new Response(JSON.stringify({
        summary: {
          total_requests: 14,
          admitted_requests: 12,
          completed_requests: 11,
          failed_requests: 1,
          cancelled_requests: 0,
          rejected_requests: 2,
          in_flight_requests: 0,
          known_usage_requests: 11,
          unknown_usage_requests: 1,
          prompt_tokens: 1000,
          completion_tokens: 400,
          total_tokens: 1400,
          unknown_reserved_tokens: 256,
        },
        tenants: [],
        unknown_usage_requests: [],
      }));
    }
    return new Response(JSON.stringify({ connections: [], models: [], workspaces: [] }));
  });
  vi.stubGlobal('fetch', fetchMock);

  render(<Workbench />);
  act(() => {
    navigation.set('maas');
    window.dispatchEvent(new CustomEvent('cogent:maas-activated'));
  });

  await screen.findByText('Alpha Org');
  fireEvent.click(screen.getByRole('button', { name: '凭证 (1)' }));
  await screen.findByText('cgt_abcd1234…');
  fireEvent.click(screen.getByRole('button', { name: '签发新凭证' }));
  await waitFor(() =>
    expect(document.getElementById('fresh-tenant-token-value')?.textContent).toBe('cgt_abcd1234_full_secret_once'),
  );

  fireEvent.click(screen.getByRole('tab', { name: '实例池与网关' }));
  await screen.findByText('maas-gateway-1');
  expect(screen.getByText('maas-fixture:8081')).toBeTruthy();
});
