import { AxiosError, AxiosHeaders } from 'axios'
import { afterEach, describe, expect, it, vi } from 'vitest'

import {
  apiHttp,
  authApi,
  clearCsrfToken,
  getApiErrorCode,
  graphApi,
  reviewsApi,
  rulesApi,
  skillsApi,
  setCsrfToken,
} from './client'

const originalAdapter = apiHttp.defaults.adapter

afterEach(() => {
  apiHttp.defaults.adapter = originalAdapter
  clearCsrfToken()
  vi.restoreAllMocks()
})

describe('API authentication plumbing', () => {
  it('sends cookies and the in-memory CSRF token on unsafe requests', async () => {
    let capturedHeaders: AxiosHeaders | undefined
    apiHttp.defaults.adapter = async (config) => {
      capturedHeaders = AxiosHeaders.from(config.headers)
      return {
        data: {},
        status: 200,
        statusText: 'OK',
        headers: new AxiosHeaders(),
        config,
      }
    }
    setCsrfToken('csrf-test-token')

    await apiHttp.post('/settings', { items: [] })

    expect(apiHttp.defaults.withCredentials).toBe(true)
    expect(capturedHeaders?.get('X-CSRF-Token')).toBe('csrf-test-token')
  })

  it('emits session-expired only for an unauthorized response', async () => {
    const listener = vi.fn()
    window.addEventListener('docgraph:session-expired', listener)
    setCsrfToken('stale-token')
    apiHttp.defaults.adapter = async (config) => {
      const response = {
        data: { detail: 'expired' },
        status: 401,
        statusText: 'Unauthorized',
        headers: new AxiosHeaders(),
        config,
      }
      throw new AxiosError(
        'Unauthorized',
        'ERR_BAD_REQUEST',
        config,
        undefined,
        response,
      )
    }

    await expect(apiHttp.get('/protected')).rejects.toBeInstanceOf(AxiosError)
    expect(listener).toHaveBeenCalledTimes(1)

    let headersAfterExpiry: AxiosHeaders | undefined
    apiHttp.defaults.adapter = async (config) => {
      headersAfterExpiry = AxiosHeaders.from(config.headers)
      return {
        data: {},
        status: 200,
        statusText: 'OK',
        headers: new AxiosHeaders(),
        config,
      }
    }
    await apiHttp.post('/after-expiry', {})
    expect(headersAfterExpiry?.get('X-CSRF-Token')).toBeUndefined()
    window.removeEventListener('docgraph:session-expired', listener)
  })

  it('does not emit session-expired for a failed public login', async () => {
    const listener = vi.fn()
    window.addEventListener('docgraph:session-expired', listener)
    apiHttp.defaults.adapter = async (config) => {
      const response = {
        data: { detail: '邮箱或密码错误' },
        status: 401,
        statusText: 'Unauthorized',
        headers: new AxiosHeaders(),
        config,
      }
      throw new AxiosError(
        'Unauthorized',
        'ERR_BAD_REQUEST',
        config,
        undefined,
        response,
      )
    }

    await expect(authApi.login('user@example.com', 'WrongPassword1'))
      .rejects.toBeInstanceOf(AxiosError)
    expect(listener).not.toHaveBeenCalled()
    window.removeEventListener('docgraph:session-expired', listener)
  })

  it('preserves backend business error codes', () => {
    expect(getApiErrorCode({
      response: { data: { code: 'LAST_TENANT_ADMIN' } },
    })).toBe('LAST_TENANT_ADMIN')
    expect(getApiErrorCode({
      response: { data: { detail: { code: 'MEMBER_DISABLED' } } },
    })).toBe('MEMBER_DISABLED')
  })

  it.each(['put', 'patch', 'delete'] as const)(
    'injects CSRF on %s requests',
    async (method) => {
      let capturedHeaders: AxiosHeaders | undefined
      apiHttp.defaults.adapter = async (config) => {
        capturedHeaders = AxiosHeaders.from(config.headers)
        return {
          data: {},
          status: 200,
          statusText: 'OK',
          headers: new AxiosHeaders(),
          config,
        }
      }
      setCsrfToken('csrf-method-token')

      await apiHttp.request({ method, url: '/protected', data: {} })

      expect(capturedHeaders?.get('X-CSRF-Token')).toBe('csrf-method-token')
    },
  )

  it('does not send a client-controlled graph operator', async () => {
    let capturedParams: Record<string, unknown> | undefined
    apiHttp.defaults.adapter = async (config) => {
      capturedParams = config.params as Record<string, unknown>
      return {
        data: { task_id: 'task-1', message: 'started' },
        status: 200,
        statusText: 'OK',
        headers: new AxiosHeaders(),
        config,
      }
    }

    await graphApi.buildAsync('ruleset-1', true)

    expect(capturedParams).toEqual({
      auto_confirm_all: true,
      rule_set_id: 'ruleset-1',
    })
  })

  it('PATCHes a human verdict correction to the result status endpoint', async () => {
    let captured: { url?: string; method?: string; body?: unknown } = {}
    apiHttp.defaults.adapter = async (config) => {
      const raw = config.data
      captured = {
        url: config.url,
        method: config.method,
        body: typeof raw === 'string' ? JSON.parse(raw) : raw,
      }
      return {
        data: { id: 'result-1', result: 'pass' },
        status: 200,
        statusText: 'OK',
        headers: new AxiosHeaders(),
        config,
      }
    }

    await reviewsApi.updateResultStatus('result-1', { result: 'pass', note: '两值在容差内' })

    expect(captured.method).toBe('patch')
    expect(captured.url).toBe('/reviews/results/result-1/status')
    expect(captured.body).toEqual({ result: 'pass', note: '两值在容差内' })
  })

  it('POSTs an experience consolidation request for the rule set', async () => {
    let captured: { url?: string; method?: string; body?: unknown } = {}
    apiHttp.defaults.adapter = async (config) => {
      const raw = config.data
      captured = {
        url: config.url,
        method: config.method,
        body: typeof raw === 'string' ? JSON.parse(raw) : raw,
      }
      return {
        data: { success: true, skill: { id: 's1' }, summary: { before: 5, after: 2 } },
        status: 200,
        statusText: 'OK',
        headers: new AxiosHeaders(),
        config,
      }
    }

    await skillsApi.consolidate('ruleset-1', { max_instructions: 10 })

    expect(captured.method).toBe('post')
    expect(captured.url).toBe('/rule-sets/ruleset-1/skills/consolidate')
    expect(captured.body).toEqual({ max_instructions: 10 })
  })

  it('GETs the durable import-run records for a rule set', async () => {
    let captured: { url?: string; params?: unknown } = {}
    apiHttp.defaults.adapter = async (config) => {
      captured = { url: config.url, params: config.params }
      return {
        data: [{ id: 'run-1', status: 'done', import_errors: 2 }],
        status: 200,
        statusText: 'OK',
        headers: new AxiosHeaders(),
        config,
      }
    }

    const runs = await rulesApi.importRuns('ruleset-1', 5)

    expect(captured.url).toBe('/rules/import-runs')
    expect(captured.params).toEqual({ rule_set_id: 'ruleset-1', limit: 5 })
    expect(runs[0].import_errors).toBe(2)
  })
})

// ============================================================================
// Task E6.2 C1：例外收件箱客户端 + 契约（手工镜像）守卫
// ============================================================================

import {
  EXCEPTION_AUDIT_EVENT_KEYS,
  EXCEPTION_AUDIT_HISTORY_KEYS,
  EXCEPTION_CLUSTER_KEYS,
  EXCEPTION_INBOX_DETAIL_KEYS,
  EXCEPTION_INBOX_LIST_KEYS,
  EXCEPTION_RESOLVE_RESPONSE_KEYS,
  EXCEPTION_SOURCE_REPORT_KEYS,
  EXCEPTION_WORK_ITEM_KEYS,
} from '../types'
import type {
  ExceptionAuditEvent,
  ExceptionAuditHistoryResponse,
  ExceptionCluster,
  ExceptionInboxDetailResponse,
  ExceptionInboxListResponse,
  ExceptionResolveResponse,
  ExceptionSourceReport,
  ExceptionWorkItem,
} from '../types'
import { exceptionsApi, ontologyCandidatesApi } from './client'

const WORK_ITEM_ID = 'wi1:rule_finding:00000000-0000-0000-0000-000000000001'

/** 完整 fixture：类型强制字段齐全，运行时键集合再与镜像键集比对（双向守卫）。 */
const workItemFixture: ExceptionWorkItem = {
  work_item_id: WORK_ITEM_ID,
  schema_version: 'e61.v1',
  source: 'rule_finding',
  subject_token: '00000000-0000-0000-0000-000000000001',
  reason_code: 'compile_failed',
  attempt_count: null,
  source_ref: { finding_id: '00000000-0000-0000-0000-000000000001' },
  candidates: [],
  confidence_gap: null,
  impact_summary: null,
  recommended_action: 'ast_patch',
  bulkable: null,
  risk_level: 'high',
  provenance: { attempt_count: 'unavailable:no_writer' },
  allowed_actions: ['accept_auto_fix', 'manual_ast_patch', 'edit_source', 'provide_term', 'waive', 'reject'],
  cluster_key: 'abc',
  cluster_origin: 'derived:source_family_code',
  blocking: true,
  bulk_ready: false,
  bulk_blockers: ['recommended_action_not_allowed'],
  related_work_item_ids: [],
  sort_at: '2026-11-23T00:00:00',
}

const sourceReportFixture: ExceptionSourceReport = {
  source: 'knowledge_promotion_failure',
  status: 'no_producer',
  items: 0,
  scanned: 0,
  truncated: false,
  read_error: null,
  reason_code: 'no_producer',
  detail: { missing_producer: 'knowledge_promotion_v2:E7.2/E7.3_not_implemented' },
}

const clusterFixture: ExceptionCluster = {
  cluster_key: 'abc',
  sources: ['rule_finding'],
  reason_codes: ['compile_failed'],
  doc_types: [],
  size: 37,
  blocking_count: 37,
  recommended_action: 'ast_patch',
  risk_level: 'high',
  minority_work_item_ids: [],
  bulk_ready: false,
  bulk_blockers: ['recommended_action_not_allowed'],
  common_actions: ['reject'],
  work_item_ids: [WORK_ITEM_ID],
  source_owned: false,
}

const listFixture: ExceptionInboxListResponse = {
  items: [workItemFixture],
  clusters: [clusterFixture],
  sources: [sourceReportFixture],
  counts_exact: false,
  truncated_sources: ['rule_finding'],
  total_projected: 1,
  next_cursor: null,
  snapshot_at: '2026-11-23T00:00:00',
  generated_at: '2026-11-23T00:00:00',
  mode: 'shadow',
  shadow: true,
  notes: ['counts_exact=false：纯投影无法跨源精确计数/分页（每源 top-K=200）'],
}

const detailFixture: ExceptionInboxDetailResponse = {
  item: workItemFixture,
  cluster: clusterFixture,
  cluster_size: 37,
  counts_exact: false,
  mode: 'on',
  shadow: false,
}

const resolveFixture: ExceptionResolveResponse = {
  work_item_id: WORK_ITEM_ID,
  source: 'rule_finding',
  action: 'reject',
  status: 'rejected',
  reason_code: null,
  resolution_id: '00000000-0000-0000-0000-0000000000ff',
  dispatched: [{ channel: 'rule_lifecycle_service.resolve_finding' }],
  detail: {},
  failed: [],
  retryable: false,
  shadow: false,
}

const auditEventFixture: ExceptionAuditEvent = {
  at: '2026-11-23T00:00:00',
  channel: 'audit_logs',
  action: 'exceptions.work_item.resolved',
  actor_user_id: '00000000-0000-0000-0000-0000000000aa',
  target_type: 'exception_work_item',
  target_id: '00000000-0000-0000-0000-0000000000bb',
  result: 'success',
  detail: { action: 'reject' },
}

const auditHistoryFixture: ExceptionAuditHistoryResponse = {
  work_item_id: WORK_ITEM_ID,
  source: 'rule_finding',
  counts_exact: false,
  unified_action_prefix: 'exceptions.work_item.',
  events: [auditEventFixture],
  channels: { finding_resolutions: null },
}

const sorted = (values: readonly string[]) => [...values].sort()

describe('E6.2 契约守卫：手工镜像的键集合与 fixture 双向对齐', () => {
  it('八类结构的运行时键集合与 fixture 完全一致', () => {
    expect(sorted(Object.keys(workItemFixture))).toEqual(sorted(EXCEPTION_WORK_ITEM_KEYS))
    expect(sorted(Object.keys(clusterFixture))).toEqual(sorted(EXCEPTION_CLUSTER_KEYS))
    expect(sorted(Object.keys(sourceReportFixture))).toEqual(sorted(EXCEPTION_SOURCE_REPORT_KEYS))
    expect(sorted(Object.keys(listFixture))).toEqual(sorted(EXCEPTION_INBOX_LIST_KEYS))
    expect(sorted(Object.keys(detailFixture))).toEqual(sorted(EXCEPTION_INBOX_DETAIL_KEYS))
    expect(sorted(Object.keys(resolveFixture))).toEqual(sorted(EXCEPTION_RESOLVE_RESPONSE_KEYS))
    expect(sorted(Object.keys(auditEventFixture))).toEqual(sorted(EXCEPTION_AUDIT_EVENT_KEYS))
    expect(sorted(Object.keys(auditHistoryFixture))).toEqual(sorted(EXCEPTION_AUDIT_HISTORY_KEYS))
  })

  it('动作词表与后端 FINDING_ACTIONS 逐字一致（前端不得发明动作）', () => {
    expect(workItemFixture.allowed_actions).toEqual([
      'accept_auto_fix',
      'manual_ast_patch',
      'edit_source',
      'provide_term',
      'waive',
      'reject',
    ])
    // 需求 ④ 的"退回重编译"在后端**没有**对应动作 ⇒ 镜像里不得出现 recompile
    expect(workItemFixture.allowed_actions).not.toContain('recompile')
    expect(workItemFixture.allowed_actions).not.toContain('undo')
  })
})

describe('E6.2 收件箱客户端', () => {
  it('列表把 limit/cursor/source 原样透传（游标只走请求参数）', async () => {
    let captured: { url?: string; method?: string; params?: unknown } = {}
    apiHttp.defaults.adapter = async (config) => {
      captured = { url: config.url, method: config.method, params: config.params }
      return {
        data: listFixture,
        status: 200,
        statusText: 'OK',
        headers: new AxiosHeaders(),
        config,
      }
    }

    const data = await exceptionsApi.listInbox({ limit: 50, cursor: 'CUR', source: 'rule_finding' })

    expect(captured.url).toBe('/exceptions/inbox')
    expect(captured.method).toBe('get')
    expect(captured.params).toEqual({ limit: 50, cursor: 'CUR', source: 'rule_finding' })
    expect(data.mode).toBe('shadow')
    expect(data.counts_exact).toBe(false)
  })

  it('条目 id 含冒号时路径段编码，且处置体只带动作与理由', async () => {
    let captured: { url?: string; method?: string; body?: unknown } = {}
    apiHttp.defaults.adapter = async (config) => {
      const raw = config.data
      captured = {
        url: config.url,
        method: config.method,
        body: typeof raw === 'string' ? JSON.parse(raw) : raw,
      }
      return {
        data: resolveFixture,
        status: 200,
        statusText: 'OK',
        headers: new AxiosHeaders(),
        config,
      }
    }

    await exceptionsApi.resolve(WORK_ITEM_ID, {
      action: 'reject',
      rationale: { summary: '与既有规则重复' },
    })

    expect(captured.method).toBe('post')
    expect(captured.url).toBe(
      '/exceptions/inbox/wi1%3Arule_finding%3A00000000-0000-0000-0000-000000000001/resolve',
    )
    expect(captured.body).toEqual({ action: 'reject', rationale: { summary: '与既有规则重复' } })
  })

  it('bulk 处置默认 all_or_nothing 并由后端裁决（请求体不含 bulk_ready 之类自算字段）', async () => {
    let captured: { url?: string; body?: unknown } = {}
    apiHttp.defaults.adapter = async (config) => {
      const raw = config.data
      captured = { url: config.url, body: typeof raw === 'string' ? JSON.parse(raw) : raw }
      return {
        data: resolveFixture,
        status: 200,
        statusText: 'OK',
        headers: new AxiosHeaders(),
        config,
      }
    }

    await exceptionsApi.bulkResolve({
      work_item_ids: [WORK_ITEM_ID],
      action: 'reject',
      rationale: { summary: '整簇一次决策' },
      bulk_mode: 'all_or_nothing',
    })

    expect(captured.url).toBe('/exceptions/inbox/bulk-resolve')
    expect(captured.body).toEqual({
      work_item_ids: [WORK_ITEM_ID],
      action: 'reject',
      rationale: { summary: '整簇一次决策' },
      bulk_mode: 'all_or_nothing',
    })
    expect(Object.keys(captured.body as Record<string, unknown>)).not.toContain('bulk_ready')
  })

  it('rerun 的 202 必须带出 httpStatus（"已受理" ≠ "已完成"）', async () => {
    apiHttp.defaults.adapter = async (config) => ({
      data: {
        work_item_id: WORK_ITEM_ID,
        source: 'review_judge_challenged',
        mode: 'rerun',
        status: 'accepted',
        review_task_id: '00000000-0000-0000-0000-0000000000cc',
        note: 'replay_review_accepted_async',
      },
      status: 202,
      statusText: 'Accepted',
      headers: new AxiosHeaders(),
      config,
    })

    const result = await exceptionsApi.revalidate(WORK_ITEM_ID, { mode: 'rerun' })

    expect(result.httpStatus).toBe(202)
    expect(result.data.status).toBe('accepted')
    // 后端无 response_model ⇒ 除已给字段外一律可能缺失，读取处必须存在性判断
    expect(result.data.passed).toBeUndefined()
  })

  it('审计历史带 limit 参数', async () => {
    let captured: { url?: string; params?: unknown } = {}
    apiHttp.defaults.adapter = async (config) => {
      captured = { url: config.url, params: config.params }
      return {
        data: auditHistoryFixture,
        status: 200,
        statusText: 'OK',
        headers: new AxiosHeaders(),
        config,
      }
    }

    const history = await exceptionsApi.auditHistory(WORK_ITEM_ID, 20)

    expect(captured.url).toBe(
      '/exceptions/inbox/wi1%3Arule_finding%3A00000000-0000-0000-0000-000000000001/audit-history',
    )
    expect(captured.params).toEqual({ limit: 20 })
    expect(history.counts_exact).toBe(false)
    expect(history.channels.finding_resolutions).toBeNull()
  })

  it('② 的撤销走既有本体裁决端点（收件箱 allowed_actions 不含 undo）', async () => {
    let captured: { url?: string; method?: string; body?: unknown } = {}
    apiHttp.defaults.adapter = async (config) => {
      const raw = config.data
      captured = {
        url: config.url,
        method: config.method,
        body: typeof raw === 'string' ? JSON.parse(raw) : raw,
      }
      return {
        data: {
          candidate: { id: 'cand-1' },
          action: 'undo',
          status: 'pending_review',
          canonical: null,
          removed: [],
          resolution_id: null,
        },
        status: 200,
        statusText: 'OK',
        headers: new AxiosHeaders(),
        config,
      }
    }

    const result = await ontologyCandidatesApi.resolve('cand-1', {
      action: 'undo',
      reason: '误判，撤销刚下的处置',
    })

    expect(captured.method).toBe('post')
    expect(captured.url).toBe('/ontology-candidates/cand-1/resolution')
    expect(captured.body).toEqual({ action: 'undo', reason: '误判，撤销刚下的处置' })
    expect(result.action).toBe('undo')
  })
})
