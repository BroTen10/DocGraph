/**
 * Task E6.5：人工决策卡片单元测试。
 *
 * 覆盖（对应交付要求的取证点）：
 * - 四类文案 + 事实**逐字**（①/② 的 gap、③ 的 judge_errors/judge_rejected、④ 的 manual 理由）；
 * - **分轴同屏互不覆盖**（`fail` + `closed` 同时可见）；`status_history` 原样；
 * - 关闭路径：有 `action` 键 ⇒ `关闭路径=waive`；无键 ⇒ `关闭路径未记录`；
 * - ④ 适用范围**必填**（承重反证：把判据改成可选 ⇒ 本用例复现调用）；
 * - `shadow` 全禁写、`writable=false` 禁写、已改判 ⇒ 只读（无二次改判入口）；
 * - ①②③ **零写按钮**（只有「去收件箱处理」）。
 */

import { describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import ReviewEscalationCard from './ReviewEscalationCard'
import type { ReviewEscalation, ReviewResultItem } from '../types'

const baseItem = (over: Partial<ReviewResultItem> = {}): ReviewResultItem => ({
  id: 'r-1',
  rule_id: 'rule-1',
  rule_text: '发票金额必须等于报销单金额',
  doc_type: '增值税发票',
  check_category: '信息准确性',
  doc_id: 'doc-1',
  doc_name: 'A.pdf',
  related_docs: [],
  result: 'unverifiable',
  status: 'open',
  status_history: [],
  severity: null,
  deviation: null,
  source: 'judge',
  confidence: 0.5,
  issue_desc: '证据缺口未闭环',
  detail: {},
  suggestion: null,
  ...over,
})

const escalation = (over: Partial<ReviewEscalation> = {}): ReviewEscalation => ({
  class: 'awaiting_evidence',
  source: 'review_evidence_gap',
  reason_code: 'material_missing',
  writable: false,
  ...over,
})

/**
 * antd `Select` 在 DOM 里对同一个 `aria-label` 会匹配到包装层与内部 input 两个 combobox
 * ⇒ 统一取第一个（不依赖 antd 内部结构，只依赖可访问名）。
 */
const combobox = (name: string) => screen.getAllByRole('combobox', { name })[0]

const renderCard = (props: Partial<React.ComponentProps<typeof ReviewEscalationCard>> = {}) => {
  const onSubmitOverride = vi.fn().mockResolvedValue(undefined)
  const onOpenInbox = vi.fn()
  const onOpenDetail = vi.fn()
  const user = userEvent.setup({ delay: null, pointerEventsCheck: 0 })
  render(
    <ReviewEscalationCard
      item={baseItem()}
      escalation={escalation()}
      mode="on"
      applicabilityValues={['this_result', 'this_rule', 'this_doc_type', 'this_semantic_cluster', 'tenant']}
      canEdit
      onSubmitOverride={onSubmitOverride}
      onOpenInbox={onOpenInbox}
      onOpenDetail={onOpenDetail}
      {...props}
    />,
  )
  return { user, onSubmitOverride, onOpenInbox, onOpenDetail }
}

describe('ReviewEscalationCard', () => {
  it('① 等待补齐证据：gap 事实逐字渲染 + 只读（零写按钮）', async () => {
    renderCard({
      item: baseItem({
        detail: {
          evidence_gap: {
            state: 'awaiting_evidence',
            reason_code: 'material_missing',
            need_keys: ['need.expense.invoice'],
            attempts: 2,
            blocking_codes: ['multi_page_value_conflict'],
            challenged: false,
          },
        },
      }),
    })

    expect(screen.getByText('等待补齐证据')).toBeInTheDocument()
    expect(screen.getByText('补材料 / 重跑')).toBeInTheDocument()
    expect(screen.getByText('awaiting_evidence')).toBeInTheDocument()
    expect(screen.getByText('material_missing')).toBeInTheDocument()
    expect(screen.getByText('["need.expense.invoice"]')).toBeInTheDocument()
    expect(screen.getByText('2')).toBeInTheDocument()
    expect(screen.getByText('["multi_page_value_conflict"]')).toBeInTheDocument()
    expect(screen.getByText('false')).toBeInTheDocument()
    // ① 的处置入口在收件箱：本页零写按钮
    expect(screen.getByText('去收件箱处理')).toBeInTheDocument()
    expect(screen.queryByText('确认改判')).toBeNull()
  })

  it('② 证据冲突：归 ② 的事实（gap reason_code=value_conflict）', () => {
    renderCard({
      escalation: escalation({ class: 'evidence_conflict', reason_code: 'value_conflict' }),
      item: baseItem({
        detail: {
          evidence_gap: {
            state: 'escalated',
            reason_code: 'value_conflict',
            need_keys: ['need.amount'],
            attempts: 3,
            blocking_codes: [],
            challenged: true,
          },
        },
      }),
    })
    expect(screen.getByText('证据冲突待裁决')).toBeInTheDocument()
    expect(screen.getByText('选择 / 解释证据')).toBeInTheDocument()
    expect(screen.getByText('value_conflict')).toBeInTheDocument()
    expect(screen.getByText('true')).toBeInTheDocument()
    expect(screen.queryByText('确认改判')).toBeNull()
  })

  it('③ 判定验证未通过：模型原输出在最前、失败点逐条、judge.verified 逐字', () => {
    renderCard({
      escalation: escalation({
        class: 'judge_verification_failed',
        source: 'review_judge_challenged',
        reason_code: 'judge_verification_failed',
      }),
      item: baseItem({
        result: 'fail',
        detail: {
          judge_challenged: true,
          judge_errors: ['citation_not_found', 'contract_no_mismatch'],
          judge: { verified: false },
          judge_rejected: { verdict: 'fail', reason: '引用不存在' },
        },
      }),
    })
    expect(screen.getByText('判定验证未通过')).toBeInTheDocument()
    expect(screen.getByText('查看验证失败与模型原输出')).toBeInTheDocument()
    expect(screen.getByText('citation_not_found')).toBeInTheDocument()
    expect(screen.getByText('contract_no_mismatch')).toBeInTheDocument()
    const rejected = screen.getByTestId('judge-rejected')
    expect(rejected.textContent).toContain('引用不存在')
    expect(screen.getByText(/detail\.judge\.verified/)).toBeInTheDocument()
    expect(screen.queryByText('确认改判')).toBeNull()
  })

  it('④ 需人工改判：适用范围**必填**（未选 ⇒ 提交禁用，零调用）', async () => {
    const { user, onSubmitOverride } = renderCard({
      escalation: escalation({
        class: 'human_override_required',
        source: 'review_manual_review',
        reason_code: 'manual_review_required',
        writable: true,
      }),
      item: baseItem({
        result: 'fail',
        detail: { manual_review_required: true, manual_review_reason: '证据矛盾' },
      }),
    })

    expect(screen.getByText('需人工改判')).toBeInTheDocument()
    expect(screen.getByText('改判并填写适用范围')).toBeInTheDocument()
    expect(screen.getByText('证据矛盾')).toBeInTheDocument()

    // **承重反证**：把「适用范围必填」改成可选（去掉按钮的 disabled 判据）⇒
    // 这次点击会真的调用 `onSubmitOverride` ⇒ 本用例立刻变红。
    const submit = screen.getByRole('button', { name: /确认改判/ })
    expect(submit).toBeDisabled()
    // ④ 的另一个禁用判据：结论与现结论相同（后端 no-op ⇒ "已改判"提示会是假话）
    expect(screen.getByText(/与现有结论相同/)).toBeInTheDocument()
    await user.click(submit)
    expect(onSubmitOverride).not.toHaveBeenCalled()
  })

  it('④ 选了适用范围即可提交，且 submitted payload 带 result/note/applicability', async () => {
    const { user, onSubmitOverride } = renderCard({
      escalation: escalation({
        class: 'human_override_required',
        source: 'review_manual_review',
        reason_code: 'manual_review_required',
        writable: true,
      }),
      item: baseItem({ result: 'fail', detail: { manual_review_required: true } }),
    })

    const submit = screen.getByRole('button', { name: /确认改判/ })
    expect(submit).toBeDisabled()
    // 选"同规则"（antd Select 的 combobox 以 aria-label 命名）
    await user.click(combobox('适用范围'))
    await user.click(await screen.findByTitle('同规则'))
    // 现结论是 fail ⇒ 必须选一个**不同**的结论（同结论 = no-op，后端零写入）
    await user.click(combobox('改判结论'))
    await user.click(await screen.findByTitle('通过'))
    await user.type(screen.getByLabelText('改判依据'), '合同约定容差内')
    await user.click(screen.getByRole('button', { name: /确认改判/ }))
    expect(onSubmitOverride).toHaveBeenCalledTimes(1)
    expect(onSubmitOverride.mock.calls[0][0]).toEqual({
      result: 'pass',
      note: '合同约定容差内',
      applicability: 'this_rule',
    })
  })

  it('分轴同屏：verdict=fail 与 status=closed 同时渲染、互不覆盖；history 原样 + 关闭路径', () => {
    renderCard({
      escalation: escalation({ class: 'evidence_conflict', reason_code: 'value_conflict' }),
      item: baseItem({
        result: 'fail',
        status: 'closed',
        status_history: [
          { status: 'confirmed', at: '2026-11-20T10:00:00', by: 'u-1', by_name: '张三', note: '已受理' },
          { status: 'closed', at: '2026-11-20T11:00:00', by: 'u-1', by_name: '张三', note: '豁免', action: 'waive' },
        ],
        detail: { evidence_gap: { reason_code: 'value_conflict', state: 'escalated' } },
      }),
    })
    expect(screen.getByTestId('verdict-axis').textContent).toContain('不通过')
    expect(screen.getByTestId('issue-status-axis').textContent).toContain('已关闭')
    // status_history 原样（存储词表不被翻译成"已验证关闭"）
    expect(screen.getByText(/confirmed/)).toBeInTheDocument()
    expect(screen.queryByText(/已验证关闭/)).toBeNull()
    // 关闭路径：有 action 键 ⇒ 逐字；不做 action → 文案映射
    expect(screen.getByText(/关闭路径=waive/)).toBeInTheDocument()
  })

  it('关闭路径无 action 键 ⇒ 显示"关闭路径未记录"（绝不假装记录过）', () => {
    renderCard({
      escalation: escalation({
        class: 'human_override_required',
        source: 'review_manual_review',
        writable: true,
      }),
      item: baseItem({
        status: 'closed',
        status_history: [{ status: 'closed', at: '2026-11-20T11:00:00', by: 'u-1' }],
        detail: { manual_review_required: true },
      }),
    })
    expect(screen.getAllByText(/关闭路径未记录/).length).toBeGreaterThan(0)
  })

  it('字段缺失 ⇒ "—（后端未返回）"，不拿 false/0 充数', () => {
    renderCard({
      item: baseItem({ detail: { evidence_gap: { reason_code: 'material_missing' } } }),
    })
    // state / need_keys / attempts / blocking_codes / challenged 全缺 ⇒ 占位
    expect(screen.getAllByText('—（后端未返回）').length).toBe(5)
  })

  it('shadow 档：④ 也一律只读（零写按钮 + 逐字说明）', () => {
    renderCard({
      mode: 'shadow',
      escalation: escalation({
        class: 'human_override_required',
        source: 'review_manual_review',
        writable: false,
      }),
      item: baseItem({ detail: { manual_review_required: true } }),
    })
    expect(screen.queryByText('确认改判')).toBeNull()
    expect(screen.getByText('shadow 档：本卡片只读')).toBeInTheDocument()
    expect(screen.getByText(/exceptions\.inbox_v2_mode=shadow/)).toBeInTheDocument()
  })

  it('已改判 ⇒ 不提供二次改判（只读 + 留痕逐字）', () => {
    renderCard({
      escalation: escalation({
        class: 'human_override_required',
        source: 'review_manual_review',
        writable: false,
      }),
      item: baseItem({
        result: 'pass',
        detail: {
          manual_review_required: false,
          human_override: {
            from: 'fail',
            to: 'pass',
            reason: '人工核对',
            applicability: 'this_rule',
          },
        },
      }),
    })
    expect(screen.queryByText('确认改判')).toBeNull()
    expect(screen.getByText('本条已人工改判，不再提供二次改判')).toBeInTheDocument()
    expect(screen.getByText(/fail → pass/)).toBeInTheDocument()
    expect(screen.getByText(/适用范围：this_rule/)).toBeInTheDocument()
  })

  it('无权限 ⇒ ④ 只读（不渲染写入口）', () => {
    renderCard({
      canEdit: false,
      escalation: escalation({
        class: 'human_override_required',
        source: 'review_manual_review',
        writable: true,
      }),
      item: baseItem({ detail: { manual_review_required: true } }),
    })
    expect(screen.queryByText('确认改判')).toBeNull()
    expect(screen.getByText(/无 review\.execute 权限/)).toBeInTheDocument()
  })

  it('写入口只信 writable：**不认识的类名** + writable=true ⇒ 表单照样渲染（反证无本地类名判据）', () => {
    renderCard({
      escalation: escalation({
        // 后端将来换类名 / 加新类：本组件不得因此少渲染写入口
        class: 'some_future_decision_class',
        source: 'review_manual_review',
        reason_code: 'manual_review_required',
        writable: true,
      }),
      item: baseItem({ result: 'fail', detail: { manual_review_required: true } }),
    })
    expect(combobox('适用范围')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /确认改判/ })).toBeInTheDocument()
    // 类名只影响标签：未知类名**逐字显示**（Tag + 动作文案两处回落），不用本地硬编码文案
    expect(screen.getAllByText('some_future_decision_class').length).toBeGreaterThan(0)
    // 事实块由 **detail 数据**驱动（manual 两键在 ⇒ 渲染），与类名无关
    // （antd Divider 对同一标题会渲染多个文本节点 ⇒ 用 getAllByText 数"至少一处"）
    expect(screen.getAllByText('为什么需要人改判（detail 逐字）').length).toBeGreaterThan(0)
  })

  it('writable=false + 未知类名 ⇒ 只读（不渲染表单，给出收件箱入口）', () => {
    renderCard({
      escalation: escalation({ class: 'some_future_decision_class', writable: false }),
      item: baseItem({ detail: { evidence_gap: { reason_code: 'value_conflict' } } }),
    })
    expect(screen.queryByRole('button', { name: /确认改判/ })).toBeNull()
    expect(screen.getByRole('button', { name: /去收件箱处理/ })).toBeInTheDocument()
  })

  it('①②③ 的按钮点击只跳收件箱/详情，绝不触发写', async () => {
    const { user, onSubmitOverride, onOpenInbox, onOpenDetail } = renderCard()
    await user.click(screen.getByRole('button', { name: /去收件箱处理/ }))
    expect(onOpenInbox).toHaveBeenCalledTimes(1)
    await user.click(screen.getByRole('button', { name: /详情/ }))
    expect(onOpenDetail).toHaveBeenCalledTimes(1)
    expect(onSubmitOverride).not.toHaveBeenCalled()
  })
})
