import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { listSelectOptions, pickSelectOption } from '../test/antdSelect'
import ExceptionInboxPage, {
  describeValidationFailure,
  KNOWLEDGE_PROMOTION_SEMANTIC_STRETCH,
  WAIVE_EXPIRY_PAST_REASON,
  WAIVE_EXPIRY_REQUIRED_REASON,
  WAIVE_EXPIRY_RULE_SET_REASON,
  WAIVE_EXPIRY_UNKNOWN_MODE_REASON,
} from './ExceptionInboxPage'
import type {
  ExceptionCluster,
  ExceptionInboxListResponse,
  ExceptionResolveResponse,
  ExceptionSourceReport,
  ExceptionWorkItem,
} from '../types'

/**
 * Task E6.2 C3：例外收件箱页（T1–T17）。
 *
 * 契约铁律（后端 `backend/app/schemas/exception_inbox.py` 逐字）：
 * - 按钮集合 = `allowed_actions`；`bulk_ready` / 簇文案一律取后端值，前端不自算；
 * - `counts_exact` 常驻、`sources[].items` 不得求和当总数；
 * - `shadow` ⇒ 写操作全禁但列表照常；`off` ⇒ 整页"未启用"且不渲染筛选器/表格。
 */

const RULE_ITEM_ID = 'wi1:rule_finding:f-1'
const RULE_2_ID = 'wi1:rule_finding:f-2'
const EVIDENCE_ITEM_ID = 'wi1:evidence_conflict:candidate|fc-1'
const ONTOLOGY_ITEM_ID = 'wi1:ontology_collision:cand-1'
const REVIEW_ITEM_ID = 'wi1:review_judge_challenged:rr-1'

const mocks = vi.hoisted(() => ({
  listInbox: vi.fn(),
  get: vi.fn(),
  resolve: vi.fn(),
  bulkResolve: vi.fn(),
  revalidate: vi.fn(),
  auditHistory: vi.fn(),
  ontologyResolve: vi.fn(),
  /** E6.4：`waive` 的档位取自 `GET /api/rules/defect-summary`（不是收件箱自己的 mode）。 */
  rulesDefectSummary: vi.fn(),
}))

vi.mock('../api/client', async () => {
  const actual = await vi.importActual<typeof import('../api/client')>('../api/client')
  return {
    ...actual,
    exceptionsApi: {
      ...actual.exceptionsApi,
      listInbox: mocks.listInbox,
      get: mocks.get,
      resolve: mocks.resolve,
      bulkResolve: mocks.bulkResolve,
      revalidate: mocks.revalidate,
      auditHistory: mocks.auditHistory,
    },
    rulesApi: {
      ...actual.rulesApi,
      getDefectSummary: mocks.rulesDefectSummary,
    },
    ontologyCandidatesApi: {
      ...actual.ontologyCandidatesApi,
      resolve: mocks.ontologyResolve,
    },
  }
})

vi.mock('../auth/AuthContext', () => ({
  useAuth: () => ({ hasPermission: () => true, user: null }),
}))

function makeItem(overrides: Partial<ExceptionWorkItem> = {}): ExceptionWorkItem {
  return {
    work_item_id: RULE_ITEM_ID,
    schema_version: 'e61.v1',
    source: 'rule_finding',
    subject_token: 'f-1',
    reason_code: 'compile_failed',
    attempt_count: null,
    source_ref: {
      finding_id: 'f-1',
      finding_type: 'validation_failed',
      severity: 'error',
      status: 'open',
      reopen_count: 0,
      fingerprint: 'fp-1',
      evidence: [{ kind: 'validator_rule', ref: { check_id: 'amount_eq' } }],
    },
    candidates: [],
    confidence_gap: null,
    impact_summary: null,
    recommended_action: 'reject',
    bulkable: null,
    risk_level: 'high',
    provenance: {
      reason_code: 'row',
      attempt_count: 'unavailable:no_writer',
      source_ref: 'row',
      candidates: 'unavailable:no_source',
      confidence_gap: 'unavailable:no_source',
      impact_summary: 'unavailable:no_source',
      recommended_action: 'row',
      bulkable: 'unavailable:no_source',
      risk_level: 'row',
    },
    allowed_actions: ['accept_auto_fix', 'manual_ast_patch', 'edit_source', 'provide_term', 'waive', 'reject'],
    cluster_key: 'cluster-a',
    cluster_origin: 'derived:source_family_code',
    blocking: true,
    bulk_ready: false,
    bulk_blockers: ['recommended_action_not_allowed'],
    related_work_item_ids: [],
    sort_at: '2026-11-23T00:00:00',
    ...overrides,
  }
}

function makeCluster(overrides: Partial<ExceptionCluster> = {}): ExceptionCluster {
  return {
    cluster_key: 'cluster-a',
    sources: ['rule_finding'],
    reason_codes: ['compile_failed'],
    doc_types: [],
    size: 1,
    blocking_count: 1,
    recommended_action: 'reject',
    risk_level: 'high',
    minority_work_item_ids: [],
    bulk_ready: false,
    bulk_blockers: ['recommended_action_not_allowed'],
    common_actions: ['reject'],
    work_item_ids: [RULE_ITEM_ID],
    source_owned: false,
    ...overrides,
  }
}

const ruleSourceReport: ExceptionSourceReport = {
  source: 'rule_finding',
  status: 'ok',
  items: 1,
  scanned: 3,
  truncated: false,
  read_error: null,
  reason_code: null,
  detail: { consumed_by_ontology: 2 },
}

const knowledgeNoProducerReport: ExceptionSourceReport = {
  source: 'knowledge_promotion_failure',
  status: 'no_producer',
  items: 0,
  scanned: 0,
  truncated: false,
  read_error: null,
  reason_code: 'no_producer',
  detail: {
    // E7.4：⑧ 的真生产者（后端逐字）；`missing_producer` 不再是"未实现"而是一个显式 None
    producers: [
      'correction_knowledge.status=ineffective',
      'refactor_metric_events.event_type=knowledge_promotion_failure',
    ],
    missing_producer: null,
    observed_via: [],
  },
}

/** E7.4：⑧ **真生产者**产出的条目（身份 `knowledge|<id>`）。 */
const knowledgeRealItem: ExceptionWorkItem = {
  ...makeItem(),
  work_item_id: 'wi1:knowledge_promotion_failure:knowledge|k-1',
  source: 'knowledge_promotion_failure',
  subject_token: 'knowledge|k-1',
  reason_code: 'knowledge_promotion_failure',
  recommended_action: 'retire',
  risk_level: 'medium',
  allowed_actions: ['retire'],
  source_ref: {
    knowledge_id: 'k-1',
    knowledge_status: 'ineffective',
    observed_via: ['correction_knowledge.status'],
  },
  // 与默认簇同键 ⇒ 条目会渲染在同一个簇卡片里（T20b 只需证明条目与注记的反向关系）
  cluster_key: 'cluster-a',
}

const knowledgeRealReport: ExceptionSourceReport = {
  source: 'knowledge_promotion_failure',
  status: 'ok',
  items: 1,
  scanned: 1,
  truncated: false,
  read_error: null,
  reason_code: null,
  detail: {
    producers: [
      'correction_knowledge.status=ineffective',
      'refactor_metric_events.event_type=knowledge_promotion_failure',
    ],
    missing_producer: null,
    observed_via: ['correction_knowledge.status'],
  },
}

function makePayload(overrides: Partial<ExceptionInboxListResponse> = {}): ExceptionInboxListResponse {
  return {
    items: [makeItem()],
    clusters: [makeCluster()],
    sources: [ruleSourceReport],
    counts_exact: false,
    truncated_sources: [],
    total_projected: 1,
    next_cursor: null,
    snapshot_at: '2026-11-23T00:00:00',
    generated_at: '2026-11-23T00:00:00',
    mode: 'on',
    shadow: false,
    notes: ['counts_exact=false：纯投影无法跨源精确计数/分页（每源 top-K=200）'],
    ...overrides,
  }
}

function resolveOk(item: ExceptionWorkItem, action = 'reject'): ExceptionResolveResponse {
  return {
    work_item_id: item.work_item_id,
    source: String(item.source),
    action,
    status: 'rejected',
    reason_code: null,
    resolution_id: 'res-1',
    dispatched: [{ channel: 'rule_lifecycle_service.resolve_finding', finding_id: 'f-1' }],
    detail: {},
    failed: [],
    retryable: false,
    shadow: false,
  }
}

const renderPage = () => render(<ExceptionInboxPage />)

/** 409 错误 Alert 的容器：断言必须限定在这个 Alert 内（弹窗选项文案另有"不可回滚"字样）。 */
const bulkErrorAlert = () =>
  screen.getByText('整簇处置被拒（后端 409，未发生新的写入）').closest('.ant-alert') as HTMLElement

/** antd Button 会在两个中文字之间插入空格 ⇒ 可读名是「处 置」。 */
const ROW_RESOLVE_BUTTON = /^处\s*置$/

/**
 * 处置弹窗里的**提交拦截理由**（error 态 Alert）。
 *
 * 必须这样取：同一条口径文案会同时出现在顶部 hint Alert（description）与提交后的 error Alert
 * 里 ⇒ `findByText` 会命中多个元素，断言要限定在 error 态那一个上。
 */
const submitBlockedReason = (dialog: HTMLElement): string =>
  dialog.querySelector('.ant-alert-error')?.textContent ?? ''

/** 打开某条目的处置弹窗并（在给定动作已预选时）直接提交。 */
async function submitResolveFor(
  buttonName: RegExp | string = ROW_RESOLVE_BUTTON,
  rationale = '同类问题一次决策',
) {
  await userEvent.click(await screen.findByRole('button', { name: buttonName }))
  const dialog = await screen.findByRole('dialog')
  await userEvent.type(within(dialog).getByLabelText('处置理由'), rationale)
  await userEvent.click(within(dialog).getByRole('button', { name: /提交处置/ }))
  return dialog
}

beforeEach(() => {
  vi.clearAllMocks()
  mocks.listInbox.mockResolvedValue(makePayload())
  // E6.4：默认按 live 档（waive 必填 expires_at）；off/shadow 与取档失败各有专门用例
  mocks.rulesDefectSummary.mockResolvedValue({
    total_rules: 1,
    healthy: 0,
    conflict: 1,
    error: 0,
    warning: 0,
    info: 0,
    mode: 'live',
    shadow: false,
    published_version_id: 'version-1',
    published_version_no: 2,
  })
  mocks.get.mockResolvedValue({
    item: makeItem(),
    cluster: makeCluster(),
    cluster_size: 1,
    counts_exact: false,
    mode: 'on',
    shadow: false,
  })
  mocks.resolve.mockImplementation(async (id: string, payload: { action: string }) =>
    resolveOk(makeItem({ work_item_id: id }), payload.action),
  )
  mocks.revalidate.mockResolvedValue({
    httpStatus: 200,
    data: { mode: 'deterministic', status: 'validated', passed: true, validation_status: 'passed' },
  })
  mocks.auditHistory.mockResolvedValue({
    work_item_id: RULE_ITEM_ID,
    source: 'rule_finding',
    counts_exact: false,
    unified_action_prefix: 'exceptions.work_item.',
    events: [],
    channels: {},
  })
})

describe('T1/T2 置顶完整性横幅（先于任何条目表）', () => {
  it('T1 no_producer 置顶可见，且 DOM 位置在条目表之前', async () => {
    mocks.listInbox.mockResolvedValue(
      makePayload({ sources: [ruleSourceReport, knowledgeNoProducerReport], truncated_sources: ['rule_finding'] }),
    )
    renderPage()

    expect(
      await screen.findByText(/knowledge_promotion_failure：no_producer/),
    ).toBeInTheDocument()
    const banner = screen.getByTestId('inbox-completeness-banner')
    expect(within(banner).getAllByText(/0 不代表没问题/).length).toBeGreaterThan(0)

    const itemTable = screen.getByTestId('inbox-item-table')
    expect(banner.compareDocumentPosition(itemTable) & Node.DOCUMENT_POSITION_FOLLOWING).toBe(
      Node.DOCUMENT_POSITION_FOLLOWING,
    )
    // 横幅不是条目表的祖先（否则 compareDocumentPosition 会含 CONTAINED_BY）
    expect(banner.contains(itemTable)).toBe(false)
  })

  it('T2 unavailable / truncated / counts_exact / notes 全部可见', async () => {
    const unavailable: ExceptionSourceReport = {
      ...ruleSourceReport,
      source: 'field_binding_conflict',
      status: 'unavailable',
      items: 0,
      scanned: 0,
      read_error: 'OperationalError: connection reset',
      detail: { write_channel: 'pending:E6.3' },
    }
    mocks.listInbox.mockResolvedValue(
      makePayload({
        sources: [ruleSourceReport, unavailable],
        truncated_sources: ['rule_finding'],
        notes: ['未投影：plan.stats.planner.findings.skipped（legacy_v0 无编译 run，无行身份 ⇒ 不伪造条目）'],
      }),
    )
    renderPage()

    expect(await screen.findByText(/field_binding_conflict：unavailable/)).toBeInTheDocument()
    expect(screen.getAllByText(/OperationalError: connection reset/).length).toBeGreaterThan(0)
    expect(screen.getByText(/被截断的来源：rule_finding/)).toBeInTheDocument()
    expect(screen.getAllByText(/counts_exact=false/).length).toBeGreaterThan(0)
    expect(screen.getByText(/未投影：plan\.stats\.planner\.findings\.skipped/)).toBeInTheDocument()
  })
})

describe('T3/T4 模式闸门', () => {
  it('T3 shadow 只读：横幅 + 按钮禁用 + 点击不触发 + 列表仍渲染', async () => {
    mocks.listInbox.mockResolvedValue(makePayload({ mode: 'shadow', shadow: true }))
    renderPage()

    expect(await screen.findByText(/影子档（shadow）：只读/)).toBeInTheDocument()
    expect(screen.getByTestId('inbox-item-table')).toBeInTheDocument()

    const resolveButton = screen.getAllByRole('button', { name: ROW_RESOLVE_BUTTON })[0]
    expect(resolveButton).toBeDisabled()
    fireEvent.click(resolveButton)
    expect(mocks.resolve).not.toHaveBeenCalled()
  })

  it('T4 off（503 + reason=MODE_OFF）整页未启用态：原样展示 reason + 指向开关位置', async () => {
    mocks.listInbox.mockRejectedValue({
      response: {
        status: 503,
        data: {
          detail: {
            error: 'inbox_disabled',
            reason: 'MODE_OFF',
            message: '收件箱开关为 off（exceptions.inbox_v2_mode）：不读任何来源',
          },
        },
      },
    })
    renderPage()

    expect(await screen.findByText(/收件箱未启用（后端 503）/)).toBeInTheDocument()
    expect(screen.getByText(/收件箱开关为 off/)).toBeInTheDocument()
    // E6.3 C3 的 `reason`：**逐字**展示，不再让用户猜"两种可能原因"
    expect(screen.getByText('MODE_OFF')).toBeInTheDocument()
    expect(screen.getByText(/该开关声明的值就是 off/)).toBeInTheDocument()
    expect(screen.getByText(/系统设置 → 运行设置 → 实验开关/)).toBeInTheDocument()
    expect(screen.queryByText(/两种可能原因/)).not.toBeInTheDocument()
    expect(screen.queryByText(/不透出 `?reason`?（已登记）/)).not.toBeInTheDocument()
    expect(screen.queryByLabelText('按来源筛选')).not.toBeInTheDocument()
    expect(screen.queryByText('完整性横幅（未入箱 ≠ 没问题）')).not.toBeInTheDocument()
    expect(screen.queryByText(/需人决策（后端投影总数 total_projected）/)).not.toBeInTheDocument()
  })

  it('T4b off 但原因不同 ⇒ 处置不同（白名单把它挡在门外，不是没开）', async () => {
    mocks.listInbox.mockRejectedValue({
      response: {
        status: 503,
        data: {
          detail: {
            error: 'inbox_disabled',
            reason: 'SCOPE_MISS_RULE_SET_NULL',
            message: '收件箱开关为 off（exceptions.inbox_v2_mode）：不读任何来源',
          },
        },
      },
    })
    renderPage()

    expect(await screen.findByText('SCOPE_MISS_RULE_SET_NULL')).toBeInTheDocument()
    expect(screen.getByText(/非空规则集白名单/)).toBeInTheDocument()
    expect(screen.getByText(/这是配置把它挡在门外，不是开关没开/)).toBeInTheDocument()
    // 与 MODE_OFF 档的处置**不同**：不再提示"去改开关档位"
    expect(screen.queryByText(/把「统一例外收件箱」改成 shadow/)).not.toBeInTheDocument()
  })

  it('T4c off 但后端未返回 reason ⇒ 如实说"未返回"，不编造档位', async () => {
    mocks.listInbox.mockRejectedValue({
      response: {
        status: 503,
        data: {
          detail: {
            error: 'inbox_disabled',
            message: '收件箱开关为 off（exceptions.inbox_v2_mode）：不读任何来源',
          },
        },
      },
    })
    renderPage()

    expect(await screen.findByText(/—（后端未返回 reason）/)).toBeInTheDocument()
    expect(screen.getByText(/没带机读原因/)).toBeInTheDocument()
  })

  it('T4d 未知 reason 码 ⇒ 原样展示 + 明说未识别（不猜测、不回退成"没开"）', async () => {
    mocks.listInbox.mockRejectedValue({
      response: {
        status: 503,
        data: {
          detail: {
            error: 'inbox_disabled',
            reason: 'FUTURE_REASON_FROM_BACKEND',
            message: '收件箱开关为 off（exceptions.inbox_v2_mode）：不读任何来源',
          },
        },
      },
    })
    renderPage()

    expect(await screen.findByText('FUTURE_REASON_FROM_BACKEND')).toBeInTheDocument()
    expect(screen.getByText(/未识别的 reason 码/)).toBeInTheDocument()
    expect(screen.queryByText(/该开关声明的值就是 off/)).not.toBeInTheDocument()
  })
})

describe('T5/T6 计数口径与簇文案（一律取后端值）', () => {
  it('T5 顶部只显示需人决策数，且不存在"自动处理 N 条"', async () => {
    mocks.listInbox.mockResolvedValue(makePayload({ total_projected: 128 }))
    renderPage()

    expect(await screen.findByTestId('inbox-decision-total')).toHaveTextContent('128 条')
    expect(screen.getByText(/本页显示/)).toBeInTheDocument()
    expect(screen.getByText(/未入箱 ≠ 自动处理/)).toBeInTheDocument()
    expect(screen.queryByText(/自动处理\s*\d+\s*条/)).not.toBeInTheDocument()
    // 来源表原样呈现 scanned/items 差额（consumed_by_ontology），不做"自动处理"推断
    expect(screen.getAllByText(/consumed_by_ontology/).length).toBeGreaterThan(0)
  })

  it('T6 簇文案取后端 size（本页只有 1 条也显示 37），并渲染 bulk_blockers 中文解释', async () => {
    mocks.listInbox.mockResolvedValue(
      makePayload({
        clusters: [
          makeCluster({ size: 37, recommended_action: 'ast_patch', common_actions: ['reject'] }),
        ],
      }),
    )
    renderPage()

    expect(await screen.findByText('37 条同类，只需决策一次')).toBeInTheDocument()
    expect(screen.queryByText('1 条同类，只需决策一次')).not.toBeInTheDocument()
    expect(screen.getAllByText(/recommended_action_not_allowed/).length).toBeGreaterThan(0)
    expect(screen.getByText(/推荐动作 ast_patch 不在允许集合内，请手动选择/)).toBeInTheDocument()
    // bulk_ready=false ⇒ 不渲染整簇按钮（前端绝不自算）
    expect(screen.queryByRole('button', { name: /整簇处置/ })).not.toBeInTheDocument()
  })

  it('T6b 簇级 bulk_ready=true 但 item 级 false：按钮在、item 级阻塞在提交前可见（后端值）', async () => {
    const item = makeItem({
      recommended_action: 'recompile',
      allowed_actions: ['accept_auto_fix', 'manual_ast_patch', 'edit_source', 'provide_term', 'waive', 'reject'],
      bulk_ready: false,
      bulk_blockers: ['recommended_action_not_allowed'],
    })
    mocks.listInbox.mockResolvedValue(
      makePayload({
        items: [item],
        clusters: [
          makeCluster({
            size: 37,
            recommended_action: 'recompile',
            common_actions: ['accept_auto_fix', 'manual_ast_patch', 'edit_source', 'provide_term', 'waive', 'reject'],
            // 后端簇级判据不含 recommended_action_not_allowed ⇒ 簇级仍为 true
            bulk_ready: true,
            bulk_blockers: [],
          }),
        ],
      }),
    )
    renderPage()

    // 簇级按钮出现（用后端值，不自算）
    expect(await screen.findByRole('button', { name: /整簇处置（1 条）/ })).toBeInTheDocument()
    // item 级判据在提交前可见
    expect(
      screen.getByText(/簇级 bulk_ready=true，但本页 1 条的 \*\*item 级\*\* bulk_ready=false/),
    ).toBeInTheDocument()
    expect(screen.getByText('bulk_ready=false')).toBeInTheDocument()
    expect(
      screen.getAllByText(/recommended_action_not_allowed/).length,
    ).toBeGreaterThan(0)
    expect(screen.getAllByText(/提交会在后端/).length).toBeGreaterThan(0)
  })
})

describe('T7/T8 动作集合 = allowed_actions（逐字，绝不映射）', () => {
  it('T7 只提供 allowed_actions 里的动作，推荐动作不在集合时提示且无预选', async () => {
    const item = makeItem({ allowed_actions: ['reject'], recommended_action: 'ast_patch' })
    mocks.listInbox.mockResolvedValue(
      makePayload({
        items: [item],
        clusters: [makeCluster({ recommended_action: 'ast_patch', common_actions: ['reject'] })],
      }),
    )
    renderPage()

    await userEvent.click(await screen.findByRole('button', { name: ROW_RESOLVE_BUTTON }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText(/后端允许：reject/)).toBeInTheDocument()
    expect(
      within(dialog).getByText(/推荐动作 ast_patch 不在允许集合内，请手动选择/),
    ).toBeInTheDocument()
    // 无预选动作：placeholder 仍在
    expect(within(dialog).getByText('请手动选择动作')).toBeInTheDocument()

    await userEvent.click(within(dialog).getByRole('combobox'))
    expect(await screen.findByText('拒绝（reject）')).toBeInTheDocument()
    expect(screen.queryByText(/风险豁免（waive）/)).not.toBeInTheDocument()
    expect(screen.queryByText(/采纳自动修复/)).not.toBeInTheDocument()
  })

  it('T8 未选动作就提交 ⇒ 明确报错且不发请求', async () => {
    const item = makeItem({ allowed_actions: ['reject'], recommended_action: 'ast_patch' })
    mocks.listInbox.mockResolvedValue(makePayload({ items: [item] }))
    renderPage()

    const dialog = await submitResolveFor()
    expect(within(dialog).getAllByText(/请手动选择动作/).length).toBeGreaterThan(0)
    expect(mocks.resolve).not.toHaveBeenCalled()
  })
})

describe('T9/T10 bulk 整簇处置', () => {
  it('T9 可排除个例（少数派默认不勾选）+ 默认 all_or_nothing', async () => {
    const minority = makeItem({ work_item_id: RULE_2_ID, subject_token: 'f-2' })
    const cluster = makeCluster({
      size: 2,
      bulk_ready: true,
      bulk_blockers: [],
      work_item_ids: [RULE_ITEM_ID, RULE_2_ID],
      minority_work_item_ids: [RULE_2_ID],
      common_actions: ['reject'],
      recommended_action: 'reject',
    })
    mocks.listInbox.mockResolvedValue(
      makePayload({ items: [makeItem(), minority], clusters: [cluster], total_projected: 2 }),
    )
    mocks.bulkResolve.mockResolvedValue({
      ...resolveOk(makeItem(), 'reject'),
      work_item_id: 'bulk:cluster-a',
      status: 'succeeded',
    })
    renderPage()

    await userEvent.click(await screen.findByRole('button', { name: /整簇处置（2 条）/ }))
    const dialog = await screen.findByRole('dialog')
    const boxes = within(dialog).getAllByRole('checkbox')
    expect(boxes[0]).toBeChecked()
    expect(boxes[1]).not.toBeChecked()
    expect(within(dialog).getByText('少数派')).toBeInTheDocument()
    expect(within(dialog).getByText(/勾选将导致后端 409/)).toBeInTheDocument()
    // 默认 all_or_nothing（radios[0]）
    const radios = within(dialog).getAllByRole('radio')
    expect(radios[0]).toBeChecked()
    expect(within(dialog).getByText(/atomic=false/)).toBeInTheDocument()

    await userEvent.type(within(dialog).getByLabelText('整簇处置理由'), '整簇一次决策')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交整簇处置/ }))

    await waitFor(() => expect(mocks.bulkResolve).toHaveBeenCalledTimes(1))
    expect(mocks.bulkResolve.mock.calls[0][0]).toMatchObject({
      work_item_ids: [RULE_ITEM_ID],
      action: 'reject',
      bulk_mode: 'all_or_nothing',
      rationale: { summary: '整簇一次决策' },
    })
  })

  it('T9b 可达路径：bulk_ready 簇里取消勾选个例 ⇒ 请求只带勾选项', async () => {
    const second = makeItem({ work_item_id: RULE_2_ID, subject_token: 'f-2' })
    const cluster = makeCluster({
      size: 2,
      bulk_ready: true,
      bulk_blockers: [],
      work_item_ids: [RULE_ITEM_ID, RULE_2_ID],
      minority_work_item_ids: [],
      common_actions: ['reject'],
      recommended_action: 'reject',
    })
    mocks.listInbox.mockResolvedValue(
      makePayload({ items: [makeItem(), second], clusters: [cluster], total_projected: 2 }),
    )
    mocks.bulkResolve.mockResolvedValue({
      ...resolveOk(makeItem(), 'reject'),
      work_item_id: 'bulk:cluster-a',
      status: 'succeeded',
    })
    renderPage()

    await userEvent.click(await screen.findByRole('button', { name: /整簇处置（2 条）/ }))
    const dialog = await screen.findByRole('dialog')
    const boxes = within(dialog).getAllByRole('checkbox')
    expect(boxes[1]).toBeChecked()
    // 排除个例：取消第二条
    await userEvent.click(boxes[1])
    await userEvent.type(within(dialog).getByLabelText('整簇处置理由'), '排除个例后整簇处置')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交整簇处置/ }))

    await waitFor(() => expect(mocks.bulkResolve).toHaveBeenCalledTimes(1))
    expect(mocks.bulkResolve.mock.calls[0][0]).toMatchObject({
      work_item_ids: [RULE_ITEM_ID],
      bulk_mode: 'all_or_nothing',
    })
  })

  it('T10 前置失败 409：逐条渲染 detail.items[] 且 committed_before_failure 原文透出', async () => {
    const cluster = makeCluster({
      size: 2,
      bulk_ready: true,
      bulk_blockers: [],
      work_item_ids: [RULE_ITEM_ID, RULE_2_ID],
      common_actions: ['reject'],
    })
    mocks.listInbox.mockResolvedValue(makePayload({ items: [makeItem()], clusters: [cluster] }))
    mocks.bulkResolve.mockRejectedValue({
      response: {
        status: 409,
        data: {
          detail: {
            error: 'bulk_precondition_failed',
            // **中性 message**：不含"不可回滚"/"已提交 N 条" ⇒ 断言只能落在 details 上
            message: 'bulk 前置条件不满足：未发生任何写入',
            details: {
              items: [{ work_item_id: RULE_2_ID, reason: 'bulk_ready_false' }],
              atomic: false,
              committed_before_failure: 2,
            },
          },
        },
      },
    })
    renderPage()

    await userEvent.click(await screen.findByRole('button', { name: /整簇处置/ }))
    const dialog = await screen.findByRole('dialog')
    await userEvent.type(within(dialog).getByLabelText('整簇处置理由'), '整簇一次决策')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交整簇处置/ }))

    await screen.findByText(/整簇处置被拒（后端 409，未发生新的写入）/)
    const alert = bulkErrorAlert()
    expect(within(alert).getByText('bulk 前置条件不满足：未发生任何写入')).toBeInTheDocument()
    // 下列三条只能来自 details（mock message 是中性的）
    expect(
      within(alert).getByText(/atomic=false：此前已提交 2 条，不可回滚（后端原文；非原子来源的既有/),
    ).toBeInTheDocument()
    expect(within(alert).getByText(new RegExp(RULE_2_ID))).toBeInTheDocument()
    expect(within(alert).getByText(/bulk_ready_false/)).toBeInTheDocument()
    expect(within(alert).getByText('atomic=false')).toBeInTheDocument()
    expect(within(alert).queryByText(/已整体回滚/)).not.toBeInTheDocument()
  })

  it('T10b atomic=true 的 409：不得出现"不可回滚"（与后端"已整体回滚"一致）', async () => {
    const cluster = makeCluster({
      size: 2,
      bulk_ready: true,
      bulk_blockers: [],
      work_item_ids: [RULE_ITEM_ID, RULE_2_ID],
      common_actions: ['reject'],
    })
    mocks.listInbox.mockResolvedValue(makePayload({ items: [makeItem()], clusters: [cluster] }))
    mocks.bulkResolve.mockRejectedValue({
      response: {
        status: 409,
        data: {
          detail: {
            error: 'bulk_precondition_failed',
            message:
              'all_or_nothing：wi1:rule_finding:f-2 处置失败（finding_state_conflict），已整体回滚（成功 0 条）',
            details: {
              items: [{ work_item_id: RULE_2_ID, reason: 'finding_state_conflict' }],
              atomic: true,
              committed_before_failure: 0,
            },
          },
        },
      },
    })
    renderPage()

    await userEvent.click(await screen.findByRole('button', { name: /整簇处置/ }))
    const dialog = await screen.findByRole('dialog')
    await userEvent.type(within(dialog).getByLabelText('整簇处置理由'), '整簇一次决策')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交整簇处置/ }))

    await screen.findByText(/整簇处置被拒（后端 409，未发生新的写入）/)
    const alert = bulkErrorAlert()
    // 后端原文（原子源）：已整体回滚（成功 0 条）
    expect(within(alert).getByText(/已整体回滚（成功 0 条）/)).toBeInTheDocument()
    // 本页按 atomic=true 分派，绝不额外加"不可回滚"
    expect(within(alert).getByText(/atomic=true：后端已整体回滚（success 0 条）/)).toBeInTheDocument()
    expect(within(alert).queryByText(/不可回滚/)).not.toBeInTheDocument()
  })
})

describe('T11 处置后自动 revalidate 分档', () => {
  it('T11a ① ⇒ deterministic', async () => {
    renderPage()
    await submitResolveFor()

    await waitFor(() => expect(mocks.revalidate).toHaveBeenCalledTimes(1))
    expect(mocks.revalidate.mock.calls[0][0]).toBe(RULE_ITEM_ID)
    expect(mocks.revalidate.mock.calls[0][1]).toMatchObject({ mode: 'deterministic' })
  })

  it('T11b ④ ⇒ projection', async () => {
    const item = makeItem({
      work_item_id: EVIDENCE_ITEM_ID,
      source: 'evidence_conflict',
      reason_code: 'evidence_conflicting',
      recommended_action: 'edit_source',
      allowed_actions: ['edit_source'],
      source_ref: { fact_candidate_id: 'fc-1', raw_text: '十万元', normalized_value: '100000' },
    })
    mocks.listInbox.mockResolvedValue(
      makePayload({
        items: [item],
        clusters: [makeCluster({ sources: ['evidence_conflict'], recommended_action: 'edit_source', common_actions: ['edit_source'] })],
      }),
    )
    renderPage()
    await userEvent.click(await screen.findByRole('button', { name: ROW_RESOLVE_BUTTON }))
    const dialog = await screen.findByRole('dialog')
    await userEvent.click(within(dialog).getByLabelText('字段 JSON'))
    await userEvent.paste('{"amount":"100000"}')
    await userEvent.type(within(dialog).getByLabelText('处置理由'), '人工修正 OCR 字段')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交处置/ }))

    await waitFor(() => expect(mocks.revalidate).toHaveBeenCalledTimes(1))
    expect(mocks.revalidate.mock.calls[0][1]).toMatchObject({ mode: 'projection' })
  })

  it('T11c ③ 写通道未建立 ⇒ 不提供动作、不调用 revalidate', async () => {
    const item = makeItem({
      source: 'field_binding_conflict',
      recommended_action: null,
      allowed_actions: [],
      cluster_key: 'cluster-b',
    })
    mocks.listInbox.mockResolvedValue(
      makePayload({
        items: [item],
        clusters: [makeCluster({ cluster_key: 'cluster-b', sources: ['field_binding_conflict'], recommended_action: null, common_actions: [], work_item_ids: [item.work_item_id] })],
      }),
    )
    renderPage()

    const button = await screen.findByRole('button', { name: ROW_RESOLVE_BUTTON })
    expect(button).toBeDisabled()
    fireEvent.click(button)
    expect(mocks.resolve).not.toHaveBeenCalled()
    expect(mocks.revalidate).not.toHaveBeenCalled()
    expect(screen.getByText('写通道未建立（allowed_actions 为空）')).toBeInTheDocument()
  })
})

describe('T12/T13 验证失败与异步重跑', () => {
  it('T12 验证失败不得 accepted：红色打回 + 条目移除 + 回执保留', async () => {
    let call = 0
    mocks.listInbox.mockImplementation(async () => {
      call += 1
      return call === 1
        ? makePayload({ items: [makeItem()], total_projected: 1 })
        : makePayload({ items: [], clusters: [], total_projected: 0 })
    })
    mocks.revalidate.mockResolvedValue({
      httpStatus: 200,
      data: {
        mode: 'deterministic',
        status: 'validated',
        passed: false,
        validation_status: 'failed',
        finding_status: 'open',
        reopened: true,
        candidate_demoted: true,
        error_codes: ['amount_mismatch'],
        failed_stages: [
          { stage: 'validator', status: 'failed', candidate_id: 'c-1', reason_code: 'amount_mismatch' },
        ],
      },
    })
    renderPage()
    await submitResolveFor()

    expect(await screen.findByText('验证失败：未进入 accepted')).toBeInTheDocument()
    expect(screen.getByText('打回：Finding 已回到 open')).toBeInTheDocument()
    expect(screen.getByText('降级：候选已降级')).toBeInTheDocument()
    expect(screen.getAllByText(/amount_mismatch/).length).toBeGreaterThan(0)
    await waitFor(() =>
      expect(screen.getByText(/本次投影没有需要人决策的条目/)).toBeInTheDocument(),
    )
    expect(screen.getByText('最近处置回执与重验')).toBeInTheDocument()
  })

  it('T12b reopen_skipped ⇒ 如实显示"未打回"', async () => {
    mocks.revalidate.mockResolvedValue({
      httpStatus: 200,
      data: {
        mode: 'deterministic',
        status: 'validated',
        passed: false,
        validation_status: 'failed',
        finding_status: 'confirmed',
        reopened: false,
        reopen_skipped: 'finding_not_closed',
        candidate_demoted: false,
      },
    })
    renderPage()
    await submitResolveFor()

    expect(await screen.findByText('验证失败：未进入 accepted')).toBeInTheDocument()
    expect(
      screen.getByText(
        '打回：未打回（reopen_skipped=finding_not_closed：Finding 当时不在终态，后端未执行 reopen）',
      ),
    ).toBeInTheDocument()
    expect(screen.getByText('降级：候选未降级（该候选当时未 accepted，无需退回）')).toBeInTheDocument()
    expect(screen.queryByText('打回：Finding 已回到 open')).not.toBeInTheDocument()
    expect(screen.queryByText('降级：候选已降级')).not.toBeInTheDocument()
  })

  it('T12c 后端没有打回字段（validation_status=not_applicable）⇒ 不声称"已回到 open、候选已降级"', async () => {
    mocks.revalidate.mockResolvedValue({
      httpStatus: 200,
      data: {
        mode: 'deterministic',
        status: 'validated',
        passed: false,
        validation_status: 'not_applicable',
        resolution_id: null,
        // 后端在"没有 pending Resolution"时**根本不返回** reopened / candidate_demoted
      },
    })
    renderPage()
    await submitResolveFor()

    expect(await screen.findByText('验证失败：未进入 accepted')).toBeInTheDocument()
    expect(screen.getByText(/打回情况未返回（validation_status=not_applicable/)).toBeInTheDocument()
    expect(screen.getByText('降级：候选是否降级未返回')).toBeInTheDocument()
    // 逐字取证：决不出现这两句后端没说过的话
    expect(screen.queryByText(/已回到 open/)).not.toBeInTheDocument()
    expect(screen.queryByText(/候选已降级/)).not.toBeInTheDocument()
    // 缺失字段如实显示"—（后端未返回）"，不拿 false 充数
    expect(screen.getByText(/reopened=—（后端未返回） · candidate_demoted=—（后端未返回）/)).toBeInTheDocument()
  })

  it('T12d 纯函数：三种组合分别出文案（不合并成一句）', () => {
    expect(describeValidationFailure({ passed: false, reopened: true, candidate_demoted: true })).toEqual({
      message: '验证失败：未进入 accepted',
      reopen: 'Finding 已回到 open',
      demote: '候选已降级',
    })
    expect(
      describeValidationFailure({ passed: false, reopen_skipped: 'finding_not_closed' }),
    ).toMatchObject({ reopen: expect.stringContaining('未打回'), demote: '候选是否降级未返回' })
    expect(describeValidationFailure({ passed: false, validation_status: 'not_applicable' })).toMatchObject({
      reopen: expect.stringContaining('打回情况未返回'),
      demote: '候选是否降级未返回',
    })
  })

  it('T13 rerun 202 ⇒ 显示"已受理"而非"已完成"', async () => {
    const item = makeItem({
      work_item_id: REVIEW_ITEM_ID,
      source: 'review_judge_challenged',
      reason_code: 'judge_verification_failed',
      recommended_action: 'accept_auto_fix',
      allowed_actions: ['accept_auto_fix', 'manual_ast_patch', 'waive'],
      source_ref: { signal: 'review_judge_challenged', members: [] },
    })
    mocks.listInbox.mockResolvedValue(
      makePayload({
        items: [item],
        clusters: [makeCluster({ sources: ['review_judge_challenged'], recommended_action: 'accept_auto_fix', common_actions: ['accept_auto_fix'], work_item_ids: [REVIEW_ITEM_ID] })],
      }),
    )
    mocks.revalidate.mockImplementation(async (_id: string, payload: { mode: string }) =>
      payload.mode === 'rerun'
        ? {
            httpStatus: 202,
            data: { mode: 'rerun', status: 'accepted', review_task_id: 'task-9' },
          }
        : { httpStatus: 200, data: { mode: 'projection', status: 'present' } },
    )
    renderPage()
    await submitResolveFor()

    await userEvent.click(await screen.findByRole('button', { name: /重跑审查（异步建新任务）/ }))
    expect(await screen.findByText(/已受理（202）/)).toBeInTheDocument()
    expect(screen.getByText(/结果不在本请求内/)).toBeInTheDocument()
    expect(screen.queryByText(/重跑已完成/)).not.toBeInTheDocument()
  })
})

describe('T14 需求 ⑦ 撤销的如实表现', () => {
  it('T14a ① 无 undo ⇒ disabled + Tooltip 原文', async () => {
    renderPage()
    await submitResolveFor()

    const undoButton = await screen.findByRole('button', { name: '撤销处置' })
    expect(undoButton).toBeDisabled()
    expect(
      screen.getByText(/撤销不可用：后端未暴露撤销：收件箱 `allowed_actions` 不含 `undo`（八个来源都不含）/),
    ).toBeInTheDocument()
    fireEvent.click(undoButton)
    expect(mocks.ontologyResolve).not.toHaveBeenCalled()
  })

  it('T14b ② 且 validation_status=pending ⇒ 可用，并走既有本体端点', async () => {
    const item = makeItem({
      work_item_id: ONTOLOGY_ITEM_ID,
      source: 'ontology_collision',
      reason_code: 'escalated_collision',
      recommended_action: 'provide_term',
      allowed_actions: ['provide_term', 'reject'],
      source_ref: { candidate_id: 'cand-1', observed_name: '含税总价', matched_canonical: '价税合计' },
    })
    mocks.listInbox.mockResolvedValue(
      makePayload({
        items: [item],
        clusters: [makeCluster({ sources: ['ontology_collision'], recommended_action: 'provide_term', common_actions: ['provide_term', 'reject'], work_item_ids: [ONTOLOGY_ITEM_ID] })],
      }),
    )
    mocks.revalidate.mockResolvedValue({
      httpStatus: 200,
      data: { mode: 'deterministic', status: 'validated', validation_status: 'pending' },
    })
    mocks.ontologyResolve.mockResolvedValue({
      candidate: { id: 'cand-1' },
      action: 'undo',
      status: 'pending_review',
      canonical: null,
      removed: [],
      resolution_id: null,
    })
    renderPage()
    await submitResolveFor()

    const undoButton = await screen.findByRole('button', { name: '撤销处置' })
    await waitFor(() => expect(undoButton).toBeEnabled())
    await userEvent.click(undoButton)

    await waitFor(() =>
      expect(mocks.ontologyResolve).toHaveBeenCalledWith('cand-1', {
        action: 'undo',
        reason: '撤销刚下的处置（尚未发布）',
      }),
    )
  })

  it('T14b2 ② 可达路径：projection 响应无 validation_status ⇒ 仍可用（未消费即可撤销）', async () => {
    const item = makeItem({
      work_item_id: ONTOLOGY_ITEM_ID,
      source: 'ontology_collision',
      reason_code: 'escalated_collision',
      recommended_action: 'reject',
      allowed_actions: ['provide_term', 'reject'],
      source_ref: { candidate_id: 'cand-1' },
    })
    mocks.listInbox.mockResolvedValue(
      makePayload({
        items: [item],
        clusters: [makeCluster({ sources: ['ontology_collision'], common_actions: ['provide_term', 'reject'], work_item_ids: [ONTOLOGY_ITEM_ID] })],
      }),
    )
    // ② 走 deterministic 403/409 后降级 projection；projection 响应**没有** validation_status
    mocks.revalidate.mockResolvedValue({
      httpStatus: 200,
      data: { mode: 'projection', status: 'present', item: null, writes: [], llm_calls: 0 },
    })
    mocks.ontologyResolve.mockResolvedValue({
      candidate: { id: 'cand-1' },
      action: 'undo',
      status: 'pending_review',
      canonical: null,
      removed: [],
      resolution_id: null,
    })
    renderPage()
    await submitResolveFor()

    const undoButton = await screen.findByRole('button', { name: '撤销处置' })
    await waitFor(() => expect(undoButton).toBeEnabled())
    await userEvent.click(undoButton)
    await waitFor(() =>
      expect(mocks.ontologyResolve).toHaveBeenCalledWith('cand-1', {
        action: 'undo',
        reason: '撤销刚下的处置（尚未发布）',
      }),
    )
  })

  it('T14c ② 但已被验证消费（passed）⇒ disabled，并说明改走重验打回', async () => {
    const item = makeItem({
      work_item_id: ONTOLOGY_ITEM_ID,
      source: 'ontology_collision',
      recommended_action: 'reject',
      allowed_actions: ['provide_term', 'reject'],
      source_ref: { candidate_id: 'cand-1' },
    })
    mocks.listInbox.mockResolvedValue(
      makePayload({
        items: [item],
        clusters: [makeCluster({ sources: ['ontology_collision'], common_actions: ['provide_term', 'reject'], work_item_ids: [ONTOLOGY_ITEM_ID] })],
      }),
    )
    mocks.revalidate.mockResolvedValue({
      httpStatus: 200,
      data: { mode: 'deterministic', status: 'validated', validation_status: 'passed', passed: true },
    })
    renderPage()
    await submitResolveFor()

    const undoButton = await screen.findByRole('button', { name: '撤销处置' })
    await waitFor(() => expect(undoButton).toBeDisabled())
    expect(screen.getByText(/该处置已被验证（validation_status=passed）/)).toBeInTheDocument()
  })
})

describe('T15 游标 422 自动重翻', () => {
  it('cursor_invalid ⇒ 清空重拉第一页（第二次调用无 cursor 参数）', async () => {
    mocks.listInbox
      .mockResolvedValueOnce(makePayload({ next_cursor: 'CUR-1' }))
      .mockRejectedValueOnce({
        response: {
          status: 422,
          data: {
            detail: {
              error: 'cursor_invalid',
              message: 'cursor 非法或版本不受支持（当前 v2）：请从第一页重新翻页',
            },
          },
        },
      })
      .mockResolvedValueOnce(makePayload({ next_cursor: null }))
    renderPage()

    await userEvent.click(await screen.findByRole('button', { name: '加载下一页' }))

    await waitFor(() => expect(mocks.listInbox).toHaveBeenCalledTimes(3))
    expect(mocks.listInbox.mock.calls[1][0]).toMatchObject({ cursor: 'CUR-1' })
    expect(mocks.listInbox.mock.calls[2][0]).not.toHaveProperty('cursor')
    expect(await screen.findByText(/翻页口径已升版（v2），已从第一页重新加载/)).toBeInTheDocument()
  })
})

describe('T16/T17 空集与审计', () => {
  it('T16 空集 ≠ 无生产者：来源表仍渲染', async () => {
    mocks.listInbox.mockResolvedValue(
      makePayload({
        items: [],
        clusters: [],
        total_projected: 0,
        sources: [knowledgeNoProducerReport],
      }),
    )
    renderPage()

    expect(await screen.findByText(/knowledge_promotion_failure：no_producer/)).toBeInTheDocument()
    expect(
      screen.getAllByText(/生产者不存在（0 不代表没问题）/).length,
    ).toBeGreaterThan(0)
    expect(
      screen.getByText('自动处理摘要（后端 sources[] 原样表；不改写、不折算）'),
    ).toBeInTheDocument()
    expect(screen.getByText(/本次投影没有需要人决策的条目/)).toBeInTheDocument()
  })

  it('T17 详情只在抽屉打开时单条拉取，并渲染审计历史', async () => {
    mocks.auditHistory.mockResolvedValue({
      work_item_id: RULE_ITEM_ID,
      source: 'rule_finding',
      counts_exact: false,
      unified_action_prefix: 'exceptions.work_item.',
      events: [
        {
          at: '2026-11-23T01:00:00',
          channel: 'audit_logs',
          action: 'exceptions.work_item.resolved',
          actor_user_id: 'u-1',
          target_type: 'exception_work_item',
          target_id: 't-1',
          result: 'success',
          detail: { action: 'reject' },
        },
      ],
      channels: { finding_resolutions: null },
    })
    renderPage()

    await screen.findByTestId('inbox-item-table')
    expect(mocks.get).not.toHaveBeenCalled()
    expect(mocks.auditHistory).not.toHaveBeenCalled()

    await userEvent.click(screen.getByRole('button', { name: /^详\s*情$/ }))

    await waitFor(() => expect(mocks.get).toHaveBeenCalledWith(RULE_ITEM_ID))
    expect(mocks.auditHistory).toHaveBeenCalledWith(RULE_ITEM_ID)
    expect(await screen.findByText('exceptions.work_item.resolved')).toBeInTheDocument()
    expect(screen.getAllByText('counts_exact=false').length).toBeGreaterThan(0)
    expect(screen.getByText('审计历史计数口径（后端值）')).toBeInTheDocument()
    // 未重验时详情里的失败验证点如实说明
    expect(screen.getByText('尚未重验（处置后会自动重验一次）。')).toBeInTheDocument()
  })
})

// ============================================================================
// Task E6.3 C5：③ 的处置载荷（source_ref_digest + rule_field + scope）与 ⑧ 的语义拉伸注记
// ============================================================================

const FIELD_BINDING_ITEM_ID = 'wi1:field_binding_conflict:示例单据|合计'
const FIELD_BINDING_DIGEST = 'digest-3f2a'

function makeFieldBindingItem(overrides: Partial<ExceptionWorkItem> = {}): ExceptionWorkItem {
  return makeItem({
    source: 'field_binding_conflict',
    work_item_id: FIELD_BINDING_ITEM_ID,
    subject_token: '示例单据|合计',
    reason_code: 'field_binding_conflict',
    cluster_key: 'cluster-3',
    allowed_actions: ['provide_term'],
    recommended_action: 'provide_term',
    source_ref: {
      doc_type: '示例单据',
      doc_key: '合计',
      rule_fields: ['金额', '价税合计'],
      binding_ids: ['b-1', 'b-2'],
      source_ref_digest: FIELD_BINDING_DIGEST,
      registry_alias: null,
      prior_decision: null,
      allowed_scopes: ['doc_type'],
    },
    candidates: [
      { rule_field: '金额', binding_id: 'b-1', evidence_count: 3, status: 'observed', origin: 'binding_row' },
      { rule_field: '价税合计', binding_id: 'b-2', evidence_count: 1, status: 'observed', origin: 'binding_row' },
    ],
    ...overrides,
  })
}

/** 打开某条目处置弹窗（不提交）。 */
async function openResolveDialog() {
  await userEvent.click(await screen.findByRole('button', { name: ROW_RESOLVE_BUTTON }))
  return screen.findByRole('dialog')
}


describe('T18/T19 ③ 冲突绑定的处置载荷（E6.3 C5）', () => {
  it('T18 provide_term：回传 source_ref_digest + rule_field 选择器；scope 只给 doc_type', async () => {
    const item = makeFieldBindingItem()
    mocks.listInbox.mockResolvedValue(
      makePayload({
        items: [item],
        clusters: [
          makeCluster({
            cluster_key: 'cluster-3',
            sources: ['field_binding_conflict'],
            recommended_action: 'provide_term',
            common_actions: ['provide_term'],
            work_item_ids: [FIELD_BINDING_ITEM_ID],
          }),
        ],
      }),
    )
    mocks.resolve.mockResolvedValue({
      ...resolveOk(item, 'provide_term'),
      status: 'merged',
      dispatched: [
        {
          channel: 'field_binding_service.resolve_binding_conflict',
          doc_type: '示例单据',
          doc_key: '合计',
          rule_field: '金额',
          scope: 'doc_type',
          excluded: ['价税合计'],
        },
      ],
    })
    renderPage()

    const dialog = await openResolveDialog()
    // 动作由 recommended_action 预选（它在 allowed_actions 内）
    expect(within(dialog).getByText(/后端允许：provide_term/)).toBeInTheDocument()
    // ③ 无主键 ⇒ digest 必须可见并随请求回传
    expect(within(dialog).getByTestId('field-binding-resolve-payload')).toHaveTextContent(
      FIELD_BINDING_DIGEST,
    )
    // 规范字段选择器：选项**逐字**来自 source_ref.rule_fields（不是别名字段）
    const ruleFieldCombobox = within(dialog).getByRole('combobox', { name: '规范字段' })
    expect(await listSelectOptions(ruleFieldCombobox)).toEqual(['金额', '价税合计'])
    await pickSelectOption(ruleFieldCombobox, '价税合计')
    // 适用范围：选项**逐字**来自后端投影 source_ref.allowed_scopes（不是前端写死）
    const scopeCombobox = within(dialog).getByRole('combobox', { name: '适用范围' })
    expect(await listSelectOptions(scopeCombobox)).toEqual(['doc_type'])
    await pickSelectOption(scopeCombobox, 'doc_type')

    await userEvent.type(within(dialog).getByLabelText('处置理由'), '按证据数采纳金额')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交处置/ }))
    await waitFor(() => expect(mocks.resolve).toHaveBeenCalledTimes(1))

    const payload = mocks.resolve.mock.calls[0][1] as Record<string, unknown>
    expect(payload.action).toBe('provide_term')
    expect(payload.source_ref).toEqual({ source_ref_digest: FIELD_BINDING_DIGEST })
    expect(payload.rule_field).toBe('价税合计')
    expect(payload.scope).toBe('doc_type')
    expect(payload.canonical).toBeNull()
    // 面枚举（Q7 第四层）：请求体永不出现别名/绑定字段
    const keys = Object.keys(payload)
    expect(keys.filter((key) => ['aliases', 'field_aliases', 'alias_list'].includes(key))).toEqual([])
    expect(keys.filter((key) => key.startsWith('alias'))).toEqual([])
  })

  it('T18b digest 缺失 ⇒ 前端如实拦下且不发请求（后端必然 422 source_ref_required）', async () => {
    const item = makeFieldBindingItem({ source_ref: { doc_type: '示例单据', doc_key: '合计' } })
    mocks.listInbox.mockResolvedValue(
      makePayload({
        items: [item],
        clusters: [
          makeCluster({
            cluster_key: 'cluster-3',
            sources: ['field_binding_conflict'],
            recommended_action: 'provide_term',
            common_actions: ['provide_term'],
            work_item_ids: [FIELD_BINDING_ITEM_ID],
          }),
        ],
      }),
    )
    renderPage()

    const dialog = await openResolveDialog()
    await userEvent.type(within(dialog).getByLabelText('处置理由'), '试图提交')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交处置/ }))
    expect(await within(dialog).findByText(/source_ref_digest 缺失/)).toBeInTheDocument()
    expect(mocks.resolve).not.toHaveBeenCalled()
  })

  it('T18c 适用范围回退：后端未投影 allowed_scopes ⇒ 回退到 doc_type（仍只一项）', async () => {
    const item = makeFieldBindingItem({
      source_ref: {
        doc_type: '示例单据',
        doc_key: '合计',
        rule_fields: ['金额'],
        source_ref_digest: FIELD_BINDING_DIGEST,
        // 故意**不带** allowed_scopes（老后端/异常载荷）
      },
    })
    mocks.listInbox.mockResolvedValue(
      makePayload({
        items: [item],
        clusters: [
          makeCluster({
            cluster_key: 'cluster-3',
            sources: ['field_binding_conflict'],
            recommended_action: 'provide_term',
            common_actions: ['provide_term'],
            work_item_ids: [FIELD_BINDING_ITEM_ID],
          }),
        ],
      }),
    )
    mocks.resolve.mockResolvedValue({ ...resolveOk(item, 'provide_term'), status: 'merged' })
    renderPage()

    const dialog = await openResolveDialog()
    const scopeCombobox = within(dialog).getByRole('combobox', { name: '适用范围' })
    expect(await listSelectOptions(scopeCombobox)).toEqual(['doc_type'])
    const ruleFieldCombobox = within(dialog).getByRole('combobox', { name: '规范字段' })
    await pickSelectOption(ruleFieldCombobox, '金额')
    await userEvent.type(within(dialog).getByLabelText('处置理由'), '回退用例')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交处置/ }))
    await waitFor(() => expect(mocks.resolve).toHaveBeenCalledTimes(1))
    expect((mocks.resolve.mock.calls[0][1] as Record<string, unknown>).scope).toBe('doc_type')
  })

  it('T18d 适用范围**由数据决定**：后端投影 [doc_type, rule] ⇒ 两个选项，选 rule 即传 rule', async () => {
    const item = makeFieldBindingItem({
      source_ref: {
        doc_type: '示例单据',
        doc_key: '合计',
        rule_fields: ['金额'],
        source_ref_digest: FIELD_BINDING_DIGEST,
        allowed_scopes: ['doc_type', 'rule'],
      },
    })
    mocks.listInbox.mockResolvedValue(
      makePayload({
        items: [item],
        clusters: [
          makeCluster({
            cluster_key: 'cluster-3',
            sources: ['field_binding_conflict'],
            recommended_action: 'provide_term',
            common_actions: ['provide_term'],
            work_item_ids: [FIELD_BINDING_ITEM_ID],
          }),
        ],
      }),
    )
    mocks.resolve.mockResolvedValue({ ...resolveOk(item, 'provide_term'), status: 'merged' })
    renderPage()

    const dialog = await openResolveDialog()
    const scopeCombobox = within(dialog).getByRole('combobox', { name: '适用范围' })
    // 前端没有写死 doc_type：后端投影什么就出现什么
    expect(await listSelectOptions(scopeCombobox)).toEqual(['doc_type', 'rule'])
    await pickSelectOption(scopeCombobox, 'rule')
    const ruleFieldCombobox = within(dialog).getByRole('combobox', { name: '规范字段' })
    await pickSelectOption(ruleFieldCombobox, '金额')
    await userEvent.type(within(dialog).getByLabelText('处置理由'), '按后端投影选 rule')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交处置/ }))
    await waitFor(() => expect(mocks.resolve).toHaveBeenCalledTimes(1))
    expect((mocks.resolve.mock.calls[0][1] as Record<string, unknown>).scope).toBe('rule')
  })

  it('T19 已有裁决 ⇒ allowed_actions 含 undo；中文名按动作逐字映射，undo 不传 rule_field', async () => {
    const item = makeFieldBindingItem({
      allowed_actions: ['provide_term', 'undo'],
      source_ref: {
        doc_type: '示例单据',
        doc_key: '合计',
        rule_fields: ['金额', '价税合计'],
        source_ref_digest: FIELD_BINDING_DIGEST,
        prior_decision: { candidate_id: 'cand-prior', action: 'provide_term' },
        allowed_scopes: ['doc_type'],
      },
    })
    mocks.listInbox.mockResolvedValue(
      makePayload({
        items: [item],
        clusters: [
          makeCluster({
            cluster_key: 'cluster-3',
            sources: ['field_binding_conflict'],
            recommended_action: 'provide_term',
            common_actions: ['provide_term', 'undo'],
            work_item_ids: [FIELD_BINDING_ITEM_ID],
          }),
        ],
      }),
    )
    mocks.resolve.mockResolvedValue({
      ...resolveOk(item, 'undo'),
      status: 'provisional_active',
      dispatched: [{ channel: 'field_binding_service.undo_binding_conflict', removed: ['金额'], restored_binding_ids: ['b-1'] }],
    })
    renderPage()

    const dialog = await openResolveDialog()
    const actionCombobox = within(dialog).getByRole('combobox', { name: '处置动作' })
    // 可选动作**逐字** = 后端 allowed_actions（两个，不多不少）
    expect(await listSelectOptions(actionCombobox)).toEqual(['provide_term', 'undo'])
    await pickSelectOption(actionCombobox, 'undo')
    // 中文名按动作逐字映射（选中后控件显示 label；不新增判据）
    await waitFor(() =>
      expect(screen.getAllByText('撤销上次裁决（undo）').length).toBeGreaterThan(0),
    )
    // undo 不需要规范字段选择器，但 digest 仍回传
    expect(within(dialog).queryByRole('combobox', { name: '规范字段' })).not.toBeInTheDocument()
    expect(within(dialog).getByTestId('field-binding-resolve-payload')).toHaveTextContent(
      FIELD_BINDING_DIGEST,
    )

    await userEvent.type(within(dialog).getByLabelText('处置理由'), '重选规范字段')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交处置/ }))
    await waitFor(() => expect(mocks.resolve).toHaveBeenCalledTimes(1))
    const payload = mocks.resolve.mock.calls[0][1] as Record<string, unknown>
    expect(payload.action).toBe('undo')
    expect(payload.source_ref).toEqual({ source_ref_digest: FIELD_BINDING_DIGEST })
    expect(payload.rule_field).toBeUndefined()
    expect(payload.scope).toBeUndefined()
  })
})

describe('T20 ⑧ knowledge_promotion_failure 的注记（E7.4 双向订正）', () => {
  it('T20 无真生产者条目 ⇒ 来源筛选 label 与来源报告卡都逐字注明；原串保持原文', async () => {
    mocks.listInbox.mockResolvedValue(
      makePayload({ sources: [ruleSourceReport, knowledgeNoProducerReport] }),
    )
    renderPage()

    // ① 来源报告卡（sources[] 原样表）：注记紧跟在来源名旁
    const note = await screen.findByTestId('knowledge-promotion-semantic-stretch')
    expect(note).toHaveTextContent(KNOWLEDGE_PROMOTION_SEMANTIC_STRETCH)
    expect(KNOWLEDGE_PROMOTION_SEMANTIC_STRETCH).toBe(
      '该源 0 条目 + `no_producer`；显示的是 `ontology_candidates.rationale.alias_write_skipped` 的**最近似事实**（语义拉伸），不是知识晋升失败的原始生产者',
    )

    // ② 来源筛选 label：value 仍是后端闭集原串，label 逐字带上注记
    await pickSelectOption(
      screen.getByRole('combobox', { name: '按来源筛选' }),
      'knowledge_promotion_failure',
    )
    await waitFor(() =>
      expect(
        screen.getAllByText(
          `knowledge_promotion_failure｜${KNOWLEDGE_PROMOTION_SEMANTIC_STRETCH}`,
        ).length,
      ).toBeGreaterThan(0),
    )
    // 其余来源的 label 不被污染（不会挂上注记）
    expect(
      screen.queryByText(`rule_finding｜${KNOWLEDGE_PROMOTION_SEMANTIC_STRETCH}`),
    ).toBeNull()
    // 筛选真的按后端闭集原串发出去（value 没被 label 污染）
    await waitFor(() =>
      expect(
        mocks.listInbox.mock.calls[mocks.listInbox.mock.calls.length - 1]?.[0],
      ).toMatchObject({ source: 'knowledge_promotion_failure' }),
    )
  })

  it('T20b **有真生产者条目** ⇒ 注记必须**消失**（否则是把真生产者说成"最近似事实"）', async () => {
    mocks.listInbox.mockResolvedValue(
      makePayload({
        sources: [ruleSourceReport, knowledgeRealReport],
        items: [knowledgeRealItem],
        clusters: [
          makeCluster({
            sources: ['knowledge_promotion_failure'],
            reason_codes: ['knowledge_promotion_failure'],
            recommended_action: 'retire',
            risk_level: 'medium',
            work_item_ids: [knowledgeRealItem.work_item_id],
            common_actions: ['retire'],
            cluster_key: 'cluster-a',
          }),
        ],
      }),
    )
    renderPage()

    // 条目真的渲染出来（来源逐字 + 推荐动作逐字 `retire` = ⑧ 的写通道已建立）
    await waitFor(() =>
      expect(screen.getAllByText('knowledge_promotion_failure').length).toBeGreaterThan(0),
    )
    expect(screen.getAllByText('retire').length).toBeGreaterThan(0)
    // 反向：报告卡里**不再**出现旧注记
    expect(
      screen.queryByTestId('knowledge-promotion-semantic-stretch'),
    ).not.toBeInTheDocument()
    // 筛选 label 也不再加注记（value 仍是后端闭集原串）
    await pickSelectOption(
      screen.getByRole('combobox', { name: '按来源筛选' }),
      'knowledge_promotion_failure',
    )
    await waitFor(() =>
      expect(
        screen.queryAllByText(
          `knowledge_promotion_failure｜${KNOWLEDGE_PROMOTION_SEMANTIC_STRETCH}`,
        ).length,
      ).toBe(0),
    )
    // 旧注记的**文本本身**仍然逐字保留在常量里（订正的是"何时显示"，不是删掉这句话）
    expect(KNOWLEDGE_PROMOTION_SEMANTIC_STRETCH).toContain('最近似事实')
  })
})

describe('T21 ② 跨页身份串与本体卡片一致', () => {
  it('T21 wi1:ontology_collision:<candidate.id> 在收件箱逐字可见（与卡片同一字符串）', async () => {
    const item = makeItem({
      source: 'ontology_collision',
      work_item_id: ONTOLOGY_ITEM_ID,
      subject_token: 'cand-1',
      source_ref: { candidate_id: 'cand-1', ontology_kind: 'doc_type' },
    })
    mocks.listInbox.mockResolvedValue(
      makePayload({
        items: [item],
        clusters: [
          makeCluster({ sources: ['ontology_collision'], work_item_ids: [ONTOLOGY_ITEM_ID] }),
        ],
      }),
    )
    mocks.get.mockResolvedValue({
      item,
      cluster: null,
      cluster_size: 1,
      counts_exact: false,
      mode: 'on',
      shadow: false,
    })
    renderPage()

    await userEvent.click(await screen.findByRole('button', { name: /^详\s*情$/ }))
    await waitFor(() => expect(mocks.get).toHaveBeenCalledWith('wi1:ontology_collision:cand-1'))
    expect(await screen.findByText('wi1:ontology_collision:cand-1')).toBeInTheDocument()
  })
})

describe('T22/T23 E6.4 waive 子表单（scope + **按档位**决定 expires_at 是否必填）', () => {
  /** live 档的阻塞项：后端把 `allowed_actions` 收敛为 `("waive",)`（逐字） */
  const blockingWaiveItem = () =>
    makeItem({
      blocking: true,
      recommended_action: 'waive',
      allowed_actions: ['waive'],
      source_ref: {
        finding_id: 'f-1',
        rule_set_id: 'rs-1',
        target_kind: 'rule',
        target_ref: 'R0001',
        finding_type: 'validation_failed',
        severity: 'error',
        status: 'open',
      },
    })

  it('T22 blocking 项的允许动作**逐字**只有风险豁免（不出现死按钮）', async () => {
    mocks.listInbox.mockResolvedValue(
      makePayload({ items: [blockingWaiveItem()], clusters: [makeCluster({ common_actions: ['waive'] })] }),
    )
    renderPage()

    await userEvent.click(await screen.findByRole('button', { name: ROW_RESOLVE_BUTTON }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByText(/后端允许：waive/)).toBeInTheDocument()

    // 阻塞项已预选 waive ⇒ 子表单直接出现
    expect(within(dialog).getByTestId('waive-payload')).toBeInTheDocument()
    expect(within(dialog).getByRole('combobox', { name: '豁免适用范围' })).toBeInTheDocument()
    expect(within(dialog).getByLabelText('豁免到期时间')).toBeInTheDocument()
  })

  it('T23a live 档缺 expires_at ⇒ **不提交** + 给可读理由（后端会 409 waiver_requires_expiry）', async () => {
    mocks.listInbox.mockResolvedValue(makePayload({ items: [blockingWaiveItem()] }))
    renderPage()

    await userEvent.click(await screen.findByRole('button', { name: ROW_RESOLVE_BUTTON }))
    const dialog = await screen.findByRole('dialog')
    await userEvent.type(within(dialog).getByLabelText('处置理由'), '供应商缺票，先豁免到补票完成')
    // 等档位读完（live）再提交，避免踩到"加载中"的从严分支
    await waitFor(() => expect(mocks.rulesDefectSummary).toHaveBeenCalledWith('rs-1'))
    await userEvent.click(within(dialog).getByRole('button', { name: /提交处置/ }))

    await waitFor(() => expect(submitBlockedReason(dialog)).toContain(WAIVE_EXPIRY_REQUIRED_REASON))
    expect(mocks.resolve).not.toHaveBeenCalled()
  })

  it('T23b 填了 scope + 未来到期时间 ⇒ 提交载荷带 expires_at（ISO8601）与 scope', async () => {
    mocks.listInbox.mockResolvedValue(makePayload({ items: [blockingWaiveItem()] }))
    renderPage()

    await userEvent.click(await screen.findByRole('button', { name: ROW_RESOLVE_BUTTON }))
    const dialog = await screen.findByRole('dialog')
    await userEvent.type(within(dialog).getByLabelText('处置理由'), '供应商缺票，先豁免到补票完成')

    const expiry = within(dialog).getByLabelText('豁免到期时间')
    fireEvent.change(expiry, { target: { value: '2099-12-31 00:00:00' } })
    fireEvent.keyDown(expiry, { key: 'Enter', code: 'Enter' })

    await userEvent.click(within(dialog).getByRole('button', { name: /提交处置/ }))

    await waitFor(() => expect(mocks.resolve).toHaveBeenCalledTimes(1))
    const payload = mocks.resolve.mock.calls[0][1] as { action: string; scope?: string; expires_at?: string }
    expect(payload.action).toBe('waive')
    expect(payload.scope).toBe('finding')
    expect(payload.expires_at).toMatch(/^2099-12-3[01]T/)
  })

  it('T23c 非 rule_finding 来源的 waive：**不收集**后端忽略的字段（避免假数据）', async () => {
    const item = makeItem({
      work_item_id: REVIEW_ITEM_ID,
      source: 'review_judge_challenged',
      reason_code: 'judge_verification_failed',
      recommended_action: 'waive',
      allowed_actions: ['waive'],
      source_ref: { signal: 'review_judge_challenged', members: [] },
    })
    mocks.listInbox.mockResolvedValue(
      makePayload({
        items: [item],
        clusters: [makeCluster({ sources: ['review_judge_challenged'], common_actions: ['waive'], work_item_ids: [REVIEW_ITEM_ID] })],
      }),
    )
    renderPage()

    await userEvent.click(await screen.findByRole('button', { name: ROW_RESOLVE_BUTTON }))
    const dialog = await screen.findByRole('dialog')
    expect(within(dialog).getByTestId('waive-not-applicable')).toBeInTheDocument()
    expect(within(dialog).queryByLabelText('豁免到期时间')).not.toBeInTheDocument()

    await userEvent.type(within(dialog).getByLabelText('处置理由'), '该判定争议已复核确认')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交处置/ }))

    await waitFor(() => expect(mocks.resolve).toHaveBeenCalledTimes(1))
    const payload = mocks.resolve.mock.calls[0][1] as Record<string, unknown>
    expect(payload).not.toHaveProperty('expires_at')
    expect(payload).not.toHaveProperty('scope')
  })

  it('T23d 填了**已过期**的时间 ⇒ 不提交 + 可读理由（过期豁免不覆盖任何 Finding）', async () => {
    mocks.listInbox.mockResolvedValue(makePayload({ items: [blockingWaiveItem()] }))
    renderPage()

    await userEvent.click(await screen.findByRole('button', { name: ROW_RESOLVE_BUTTON }))
    const dialog = await screen.findByRole('dialog')
    await userEvent.type(within(dialog).getByLabelText('处置理由'), '补票后再重验')
    await waitFor(() => expect(mocks.rulesDefectSummary).toHaveBeenCalledWith('rs-1'))

    const expiry = within(dialog).getByLabelText('豁免到期时间')
    fireEvent.change(expiry, { target: { value: '2020-01-01 00:00:00' } })
    fireEvent.keyDown(expiry, { key: 'Enter', code: 'Enter' })
    await userEvent.click(within(dialog).getByRole('button', { name: /提交处置/ }))

    expect(await within(dialog).findByText(WAIVE_EXPIRY_PAST_REASON)).toBeInTheDocument()
    expect(mocks.resolve).not.toHaveBeenCalled()
  })

  it('T23e **off 档** + finding scope + 缺 expires_at ⇒ **允许提交**（永久豁免；不越权收紧）', async () => {
    // 后端事实：`_validate_waiver` 只在 mode == "live" 时要求 expires_at；off/shadow 口径不变
    mocks.rulesDefectSummary.mockResolvedValue({
      total_rules: 1,
      healthy: 0,
      conflict: 0,
      error: 0,
      warning: 0,
      info: 0,
      mode: 'off',
      shadow: false,
      published_version_id: null,
      published_version_no: null,
    })
    const item = makeItem({
      blocking: false,
      recommended_action: 'waive',
      allowed_actions: ['waive'],
      source_ref: { finding_id: 'f-1', rule_set_id: 'rs-1', target_kind: 'rule', target_ref: 'R0001' },
    })
    mocks.listInbox.mockResolvedValue(makePayload({ items: [item] }))
    renderPage()

    await userEvent.click(await screen.findByRole('button', { name: ROW_RESOLVE_BUTTON }))
    const dialog = await screen.findByRole('dialog')
    // 文案必须说清"当前档位不要求期限"，不能写 live 的要求
    await waitFor(() =>
      expect(within(dialog).getByTestId('waive-mode-hint')).toHaveTextContent('mode=off'),
    )
    await userEvent.type(within(dialog).getByLabelText('处置理由'), '一次性让步，不留期限')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交处置/ }))

    await waitFor(() => expect(mocks.resolve).toHaveBeenCalledTimes(1))
    const payload = mocks.resolve.mock.calls[0][1] as Record<string, unknown>
    expect(payload.action).toBe('waive')
    expect(payload.scope).toBe('finding')
    expect(payload).not.toHaveProperty('expires_at')
  })

  it('T23f **取档失败** ⇒ 从严必填 + 文案说清"读不到档位所以从严"（不静默收紧）', async () => {
    mocks.rulesDefectSummary.mockRejectedValue({ response: { status: 500, data: { detail: 'boom' } } })
    mocks.listInbox.mockResolvedValue(
      makePayload({
        items: [
          makeItem({
            blocking: false,
            recommended_action: 'waive',
            allowed_actions: ['waive'],
            source_ref: { finding_id: 'f-1', rule_set_id: 'rs-1' },
          }),
        ],
      }),
    )
    renderPage()

    await userEvent.click(await screen.findByRole('button', { name: ROW_RESOLVE_BUTTON }))
    const dialog = await screen.findByRole('dialog')
    await waitFor(() =>
      expect(within(dialog).getByTestId('waive-mode-hint')).toHaveTextContent('读不到本规则集的档位'),
    )
    await userEvent.type(within(dialog).getByLabelText('处置理由'), '档位读不到，先按严的来')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交处置/ }))

    await waitFor(() => expect(submitBlockedReason(dialog)).toContain(WAIVE_EXPIRY_UNKNOWN_MODE_REASON))
    expect(mocks.resolve).not.toHaveBeenCalled()
  })

  it('T23g scope=rule_set ⇒ **所有档位**都必填（后端 D14 校验，与档位无关）', async () => {
    mocks.rulesDefectSummary.mockResolvedValue({
      total_rules: 1,
      healthy: 0,
      conflict: 0,
      error: 0,
      warning: 0,
      info: 0,
      mode: 'off',
      shadow: false,
      published_version_id: null,
      published_version_no: null,
    })
    mocks.listInbox.mockResolvedValue(
      makePayload({
        items: [
          makeItem({
            blocking: false,
            recommended_action: 'waive',
            allowed_actions: ['waive'],
            source_ref: { finding_id: 'f-1', rule_set_id: 'rs-1' },
          }),
        ],
      }),
    )
    renderPage()

    await userEvent.click(await screen.findByRole('button', { name: ROW_RESOLVE_BUTTON }))
    const dialog = await screen.findByRole('dialog')
    await waitFor(() =>
      expect(within(dialog).getByTestId('waive-mode-hint')).toHaveTextContent('mode=off'),
    )
    // 切到 rule_set（宽豁免）
    await pickSelectOption(within(dialog).getByRole('combobox', { name: '豁免适用范围' }), 'rule_set')
    await userEvent.type(within(dialog).getByLabelText('处置理由'), '整个规则集一次性让步')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交处置/ }))

    await waitFor(() => expect(submitBlockedReason(dialog)).toContain(WAIVE_EXPIRY_RULE_SET_REASON))
    expect(mocks.resolve).not.toHaveBeenCalled()
  })
})

describe('T24 E6.4 blocking 项的处置成功文案**不得宣称已关闭**', () => {
  it('T24a blocking ⇒ "已提交…未验证通过前仍阻塞发布"（status 原文展示）', async () => {
    const item = makeItem({
      blocking: true,
      recommended_action: 'waive',
      allowed_actions: ['waive'],
    })
    mocks.listInbox.mockResolvedValue(makePayload({ items: [item] }))
    mocks.resolve.mockImplementation(async (id: string, payload: { action: string }) => ({
      ...resolveOk(makeItem({ work_item_id: id, blocking: true }), payload.action),
      status: 'open',
    }))
    renderPage()

    await userEvent.click(await screen.findByRole('button', { name: ROW_RESOLVE_BUTTON }))
    const dialog = await screen.findByRole('dialog')
    await userEvent.type(within(dialog).getByLabelText('处置理由'), '先豁免，补票后重验')
    const expiry = within(dialog).getByLabelText('豁免到期时间')
    fireEvent.change(expiry, { target: { value: '2099-12-31 00:00:00' } })
    fireEvent.keyDown(expiry, { key: 'Enter', code: 'Enter' })
    await userEvent.click(within(dialog).getByRole('button', { name: /提交处置/ }))

    const success = (await screen.findByText(/未验证通过前仍阻塞发布/)).closest(
      '.ant-message-notice-content',
    ) as HTMLElement
    expect(success.textContent).toContain('已提交')
    expect(success.textContent).toContain('status=open')
    expect(success.textContent).not.toContain('已关闭')
    expect(success.textContent).not.toContain('已处置')
  })

  it('T24b 非 blocking ⇒ 保持旧文案（"已处置"，不含"仍阻塞发布"）', async () => {
    mocks.listInbox.mockResolvedValue(makePayload({ items: [makeItem({ blocking: false })] }))
    renderPage()
    await submitResolveFor()

    const success = (await screen.findByText(/已处置：拒绝（status=rejected）/)).closest(
      '.ant-message-notice-content',
    ) as HTMLElement
    expect(success.textContent).not.toContain('仍阻塞发布')
  })
})
