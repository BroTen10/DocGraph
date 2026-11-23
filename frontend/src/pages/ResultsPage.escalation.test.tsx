/**
 * Task E6.5：`ResultsPage` 的「待人工决策」轴（同一投影的第二视图）回归测试。
 *
 * 覆盖：
 * - `on` 且队列非空 ⇒ 默认 Tab 为「待人工决策 (N)」且 **N 逐字等于后端 `queue_size`**；
 * - 队列**只**渲染 `item.escalation != null` 的行（前端不自算队列）；
 * - `off` ⇒ Tab **恰 2 个**、零新 Tag（冻结断言）；响应无 `escalation` ⇒ 整轴不渲染；
 * - 轴①（业务问题状态）Tag **只出现在被分类行**（不污染既有的按规则/按文档视图）；
 * - `ledger` 横幅与 `shadow` 横幅**逐字**；
 * - ④ 改判走本页既有 PATCH，带 `applicability`；①②③ 只跳收件箱、零写调用；
 * - P7（R10）：任务状态标签回归 —— `completed ⇒ 已完成`（钉住 `statusLabel` 遮蔽 bug）。
 */

import { beforeEach, describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import ResultsPage from './ResultsPage'
import type { ReviewResultByDoc, ReviewResultByRule, ReviewTaskListItem } from '../types'

vi.mock('react-pdf', () => ({
  Document: () => null,
  Page: () => null,
  pdfjs: { GlobalWorkerOptions: { workerSrc: '' } },
}))

vi.mock('pdfjs-dist/build/pdf.worker.min.mjs?url', () => ({ default: 'pdf.worker.mjs' }))

vi.mock('../context/RuleSetContext', () => ({
  useRuleSet: () => ({
    ruleSets: [],
    current: null,
    currentId: 'rs-1',
    loading: false,
    error: null,
    switchTo: vi.fn(),
    create: vi.fn(),
    remove: vi.fn(),
    refresh: vi.fn(),
  }),
}))

const authState = vi.hoisted(() => ({ canEdit: true }))

vi.mock('../auth/AuthContext', () => ({
  useAuth: () => ({
    user: { id: 'u-1', name: '测试用户' },
    tenant: { id: 't-1', name: '测试租户' },
    role: 'reviewer',
    permissions: new Set(['review.view', 'review.execute']),
    hasPermission: () => authState.canEdit,
  }),
}))

const apiMocks = vi.hoisted(() => ({
  reviewList: vi.fn(),
  byRule: vi.fn(),
  byDoc: vi.fn(),
  getOcr: vi.fn(),
  docTypes: vi.fn(),
  updateResultStatus: vi.fn(),
}))

vi.mock('../api/client', async () => {
  const actual = await vi.importActual<typeof import('../api/client')>('../api/client')
  return {
    ...actual,
    reviewsApi: {
      ...actual.reviewsApi,
      list: apiMocks.reviewList,
      byRule: apiMocks.byRule,
      byDoc: apiMocks.byDoc,
      updateResultStatus: apiMocks.updateResultStatus,
    },
    contractsApi: { ...actual.contractsApi, getOcr: apiMocks.getOcr },
    constantsApi: { ...actual.constantsApi, docTypes: apiMocks.docTypes },
  }
})

const task: ReviewTaskListItem = {
  id: 'task-1',
  contract_id: 'contract-1',
  contract_no: 'BX-2026-0312',
  status: 'completed',
  progress: 100,
  stage: null,
  start_time: '2026-11-19T08:00:00Z',
  end_time: '2026-11-19T08:01:00Z',
  error: null,
  summary: { total: 2, pass: 1, fail: 0, unverifiable: 1 },
}

const queuedRow = {
  id: 'r-queue',
  rule_id: 'rule-1',
  rule_text: '发票金额必须等于报销单金额',
  doc_type: '增值税发票',
  check_category: '信息准确性',
  doc_id: 'doc-1',
  doc_name: 'A.pdf',
  related_docs: [],
  result: 'fail' as const,
  status: 'closed',
  status_history: [
    { status: 'closed', at: '2026-11-20T11:00:00', by: 'u-1', note: '豁免', action: 'waive' },
  ],
  severity: 'high' as const,
  deviation: null,
  source: 'judge',
  confidence: 0.5,
  issue_desc: '证据互相冲突',
  detail: {
    evidence_gap: { state: 'escalated', reason_code: 'value_conflict', need_keys: ['need.amount'] },
  },
  suggestion: null,
  escalation: {
    class: 'evidence_conflict',
    source: 'review_evidence_gap',
    reason_code: 'value_conflict',
    writable: false,
  },
}

const verifiedRow = {
  id: 'r-verified',
  rule_id: 'rule-2',
  rule_text: '骑缝章必须完整',
  doc_type: '合同',
  check_category: '印章',
  doc_id: 'doc-2',
  doc_name: 'B.pdf',
  related_docs: [],
  result: 'pass' as const,
  status: 'closed',
  status_history: [],
  severity: null,
  deviation: null,
  source: 'judge',
  confidence: 0.9,
  issue_desc: null,
  detail: { judge: { verified: true } },
  suggestion: null,
  escalation: null,
}

const overrideRow = {
  ...queuedRow,
  id: 'r-override',
  issue_desc: '需人工改判的一条',
  result: 'unverifiable' as const,
  status: 'open',
  status_history: [],
  detail: { manual_review_required: true, manual_review_reason: '证据矛盾无法核验' },
  escalation: {
    class: 'human_override_required',
    source: 'review_manual_review',
    reason_code: 'manual_review_required',
    writable: true,
  },
}

const ESCALATION_SUMMARY = {
  mode: 'on',
  queue_size: 2,
  classes: {
    awaiting_evidence: 0,
    evidence_conflict: 1,
    judge_verification_failed: 0,
    human_override_required: 1,
  },
  applicability_values: ['this_result', 'this_rule', 'this_doc_type', 'this_semantic_cluster', 'tenant'],
  ledger: 'absent_no_producer',
  unverifiable_not_queued: 0,
}

/** R7 的页面文案（后端只给机读标记 `ledger`；这里是逐字固定的说明）。 */
const LEDGER_NOTE =
  '缺口账本的机读状态：缺口账本尚无生产者，补材料/重跑要到收件箱、或按 E5.4/E8 的登记处理——本页只投影已入队项。'

const byRuleOn: ReviewResultByRule = {
  task_id: 'task-1',
  summary: { total: 3, pass: 1, fail: 1, unverifiable: 1, escalation: ESCALATION_SUMMARY },
  results: [queuedRow, verifiedRow, overrideRow],
}

const byDocOn: ReviewResultByDoc = {
  task_id: 'task-1',
  summary: byRuleOn.summary,
  docs: [
    {
      doc_id: 'doc-1',
      file_name: 'A.pdf',
      doc_type: '增值税发票',
      results: [queuedRow, verifiedRow, overrideRow],
    },
  ],
}

const renderPage = () => {
  const user = userEvent.setup({ delay: null, pointerEventsCheck: 0 })
  render(
    <MemoryRouter initialEntries={['/']}>
      <Routes>
        <Route path="/" element={<ResultsPage />} />
        <Route path="/exceptions" element={<div>收件箱页面</div>} />
      </Routes>
    </MemoryRouter>,
  )
  return user
}

beforeEach(() => {
  authState.canEdit = true
  apiMocks.reviewList.mockResolvedValue([task])
  apiMocks.byRule.mockResolvedValue(byRuleOn)
  apiMocks.byDoc.mockResolvedValue(byDocOn)
  apiMocks.docTypes.mockResolvedValue({ doc_types: [], check_categories: [] })
  apiMocks.updateResultStatus.mockResolvedValue({ id: 'r-override' })
})

describe('ResultsPage 待人工决策轴（E6.5）', () => {
  it('on 且队列非空 ⇒ 默认轴为「待人工决策 (N)」，N 逐字等于后端 queue_size', async () => {
    renderPage()
    const tab = await screen.findByRole('tab', { name: /待人工决策/ })
    expect(tab.textContent).toBe('待人工决策 (2)')
    expect(tab.getAttribute('aria-selected')).toBe('true')
    // 三条轴：待人工决策 + 按规则 + 按文档
    expect(screen.getAllByRole('tab')).toHaveLength(3)
  })

  it('队列只渲染 escalation != null 的行（null ⇒ 不出现），且轴① Tag 只在被分类行', async () => {
    renderPage()
    await screen.findByRole('tab', { name: /待人工决策/ })
    // 两条入队行各有一张卡片；verified 行（escalation=null）不进队列
    expect(screen.getByTestId('escalation-card-r-queue')).toBeInTheDocument()
    expect(screen.getByTestId('escalation-card-r-override')).toBeInTheDocument()
    expect(screen.queryByTestId('escalation-card-r-verified')).toBeNull()
    // 轴①（业务问题状态）Tag 只出现在被分类行：2 张卡片 ⇒ 恰 2 个
    expect(screen.getAllByTestId('issue-status-axis')).toHaveLength(2)
    expect(screen.getAllByTestId('verdict-axis')).toHaveLength(2)
    // verified 行没有卡片（前端**只**按后端分类入队，不自算）
    expect(screen.queryByTestId('escalation-card-r-verified')).toBeNull()
  })

  it('ledger 横幅逐字（不得输出"没有问题"）', async () => {
    renderPage()
    await screen.findByRole('tab', { name: /待人工决策/ })
    expect(screen.getByTestId('escalation-ledger-note').textContent).toBe(LEDGER_NOTE)
    expect(screen.getByText(/未入队 ≠ 已自动处理（本页队列 2 条）/)).toBeInTheDocument()
    expect(screen.getByText(/absent_no_producer/)).toBeInTheDocument()
    expect(screen.queryByText(/没有问题/)).toBeNull()
    // 计数口径与后端**同义**（含已受理/已关闭/已改判，或没有任何升级信号的行）
    expect(screen.getByTestId('escalation-not-queued-count').textContent).toContain(
      '含已受理/已关闭/已改判，或没有任何升级信号的行',
    )
  })

  it('queue_size=0 ⇒ R7 横幅**仍在**（早返回不得吞掉"未入队 ≠ 已自动处理"）', async () => {
    apiMocks.byRule.mockResolvedValue({
      task_id: 'task-1',
      summary: {
        total: 5,
        pass: 0,
        fail: 0,
        unverifiable: 5,
        escalation: { ...ESCALATION_SUMMARY, queue_size: 0, unverifiable_not_queued: 5 },
      },
      results: [{ ...verifiedRow, escalation: null }],
    })
    renderPage()
    await screen.findByRole('tab', { name: /待人工决策/ })
    // 横幅（ledger + 计数）必须可见
    expect(screen.getByTestId('escalation-ledger-note').textContent).toBe(LEDGER_NOTE)
    expect(screen.getByText(/未入队 ≠ 已自动处理（本页队列 0 条）/)).toBeInTheDocument()
    expect(screen.getByTestId('escalation-not-queued-count').textContent).toContain('5')
    // 空队列提示里也要带上这句话（不能只显示"没有问题"式的乐观文案）
    expect(screen.getByText(/本任务没有需要人决策的审查项 —— 未入队 ≠ 已自动处理，见上方说明/)).toBeInTheDocument()
    expect(screen.queryByText(/没有问题/)).toBeNull()
  })

  it('不认识的 ledger 码 ⇒ 逐字显示、不解释成"没有问题"（后端换码不会让页面变乐观）', async () => {
    apiMocks.byRule.mockResolvedValue({
      ...byRuleOn,
      summary: {
        ...byRuleOn.summary,
        escalation: { ...ESCALATION_SUMMARY, ledger: 'brand_new_code' },
      },
    })
    renderPage()
    await screen.findByRole('tab', { name: /待人工决策/ })
    const note = screen.getByTestId('escalation-ledger-note').textContent || ''
    expect(note).toContain('brand_new_code')
    expect(note).not.toBe(LEDGER_NOTE)
    expect(note).not.toMatch(/没有问题|一切正常|已自动处理$/)
  })

  it('shadow 档：逐字横幅 + 卡片一律只读（不调用 PATCH）', async () => {
    apiMocks.byRule.mockResolvedValue({
      ...byRuleOn,
      summary: { ...byRuleOn.summary, escalation: { ...ESCALATION_SUMMARY, mode: 'shadow' } },
    })
    const user = renderPage()
    await screen.findByRole('tab', { name: /待人工决策/ })
    expect(screen.getByText(/exceptions\.inbox_v2_mode=shadow：本轴只读/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /确认改判/ })).toBeNull()
    expect(apiMocks.updateResultStatus).not.toHaveBeenCalled()
    // 旧链路（表格内「改判」）仍在：切回按规则视图后可见且可点开
    await user.click(screen.getByRole('tab', { name: /按规则视图/ }))
    expect(await screen.findAllByText('改判')).not.toHaveLength(0)
  })

  it('off（响应无 escalation）⇒ Tab 恰 2 个、零新 Tag（冻结断言）', async () => {
    apiMocks.byRule.mockResolvedValue({
      task_id: 'task-1',
      summary: { total: 3, pass: 1, fail: 1, unverifiable: 1 },
      results: [
        { ...queuedRow, escalation: undefined },
        { ...verifiedRow, escalation: undefined },
        { ...overrideRow, escalation: undefined },
      ],
    })
    renderPage()
    await screen.findByRole('tab', { name: /按规则视图/ })
    expect(screen.getAllByRole('tab')).toHaveLength(2)
    expect(screen.queryByRole('tab', { name: /待人工决策/ })).toBeNull()
    // 零新 Tag / 零新卡片 / 零新横幅
    expect(screen.queryByTestId('escalation-class-tag')).toBeNull()
    expect(screen.queryByTestId('verdict-axis')).toBeNull()
    expect(screen.queryByTestId('issue-status-axis')).toBeNull()
    expect(screen.queryByTestId('escalation-ledger-note')).toBeNull()
  })

  it('④ 改判：适用范围必填 ⇒ 提交后走本页既有 PATCH（带 applicability）', async () => {
    const user = renderPage()
    await screen.findByRole('tab', { name: /待人工决策/ })
    const card = screen.getByTestId('escalation-card-r-override')
    expect(card.getAttribute('data-escalation-class')).toBe('human_override_required')
    expect(within(card).getByText('需人工改判')).toBeInTheDocument()

    const submit = within(card).getByRole('button', { name: /确认改判/ })
    expect(submit).toBeDisabled()
    await user.click(within(card).getByRole('combobox', { name: '适用范围' }))
    await user.click(await screen.findByTitle('同语义簇'))
    // 现结论 unverifiable ⇒ 选一个不同结论（同结论 = no-op ⇒ 后端零写入）
    await user.click(within(card).getByRole('combobox', { name: '改判结论' }))
    await user.click(await screen.findByTitle('不通过'))
    await user.click(within(card).getByRole('button', { name: /确认改判/ }))
    await waitFor(() => expect(apiMocks.updateResultStatus).toHaveBeenCalledTimes(1))
    expect(apiMocks.updateResultStatus.mock.calls[0][0]).toBe('r-override')
    expect(apiMocks.updateResultStatus.mock.calls[0][1]).toMatchObject({
      result: 'fail',
      applicability: 'this_semantic_cluster',
    })
  })

  it('①②③ 只跳收件箱：卡片不写、路由到 /exceptions', async () => {
    const user = renderPage()
    await screen.findByRole('tab', { name: /待人工决策/ })
    const card = screen.getByTestId('escalation-card-r-queue')
    expect(card.getAttribute('data-escalation-class')).toBe('evidence_conflict')
    // ①②③ 的卡片内**零写按钮**（写入口只在 ④ 卡片里）
    expect(within(card).queryByRole('button', { name: /确认改判/ })).toBeNull()
    await user.click(within(card).getByRole('button', { name: /去收件箱处理/ }))
    expect(await screen.findByText('收件箱页面')).toBeInTheDocument()
    expect(apiMocks.updateResultStatus).not.toHaveBeenCalled()
  })

  it('无 review.execute 权限 ⇒ ④ 也不渲染写入口', async () => {
    authState.canEdit = false
    renderPage()
    await screen.findByRole('tab', { name: /待人工决策/ })
    expect(screen.queryByRole('button', { name: /确认改判/ })).toBeNull()
  })

  it('P7（R10）：任务状态标签回归 —— completed ⇒ 已完成（不再是英文原文）', async () => {
    renderPage()
    await screen.findByRole('tab', { name: /待人工决策/ })
    expect(screen.getByText('已完成')).toBeInTheDocument()
    expect(screen.queryByText('completed')).toBeNull()
  })
})
