import { describe, expect, it } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import RuleFindingDiff, { provenanceLabel, renderAttemptCount } from './RuleFindingDiff'
import type { ExceptionWorkItem } from '../types'

/**
 * Task E6.2 C2：`RuleFindingDiff` 的**数据可用性分派**与三处如实降级。
 *
 * 1. ① 规则 Finding **没有** `source_span`/`ast_diff` 生产者 ⇒ 必须显式说明并只渲染定位事实；
 * 2. ④ 是唯一能真正呈现"原文 ↔ 候选"的来源（`raw_text` ↔ `normalized_value`）；
 * 3. ③⑧ 写通道未建立 ⇒ 只读事实，绝不给动作。
 */

function makeItem(overrides: Partial<ExceptionWorkItem>): ExceptionWorkItem {
  return {
    work_item_id: 'wi1:rule_finding:t-1',
    schema_version: 'e61.v1',
    source: 'rule_finding',
    subject_token: 't-1',
    reason_code: 'compile_failed',
    attempt_count: null,
    source_ref: {},
    candidates: [],
    confidence_gap: null,
    impact_summary: null,
    recommended_action: null,
    bulkable: null,
    risk_level: null,
    provenance: {
      reason_code: 'row',
      attempt_count: 'unavailable:no_writer',
      source_ref: 'row',
      candidates: 'unavailable:no_source',
      confidence_gap: 'unavailable:no_source',
      impact_summary: 'unavailable:no_source',
      recommended_action: 'unavailable:no_source',
      bulkable: 'unavailable:no_source',
      risk_level: 'unavailable:no_source',
    },
    allowed_actions: [],
    cluster_key: 'c-1',
    cluster_origin: 'derived:source_family_code',
    blocking: true,
    bulk_ready: false,
    bulk_blockers: [],
    related_work_item_ids: [],
    sort_at: '2026-11-23T00:00:00',
    ...overrides,
  }
}

describe('RuleFindingDiff：① 规则 Finding 的如实降级', () => {
  const item = makeItem({
    source_ref: {
      finding_id: 'f-1',
      finding_type: 'validation_failed',
      severity: 'error',
      status: 'open',
      target_kind: 'candidate',
      target_ref: 'cand-1',
      reopen_count: 2,
      fingerprint: 'fp-1',
      evidence: [
        { kind: 'validator_rule', ref: { check_id: 'amount_eq', field_path: '总金额' } },
        { kind: 'repair_attempt', ref: { attempt: 1 } },
        { kind: 'llm_failure', ref: { code: 'timeout' } },
      ],
      proposals: [
        { kind: 'reject', merge_plan: { target_fingerprint: 'fp-9', reason: 'duplicate' } },
      ],
      run_id: 'run-1',
    },
  })

  it('显式说明缺 source_span/ast_diff 生产者，绝不伪造 AST 差异', () => {
    render(<RuleFindingDiff item={item} />)
    expect(screen.getByText('该来源未提供规则原文片段与候选 AST')).toBeInTheDocument()
    expect(screen.getByText(/没有 .*source_span.* 与 .*ast_diff.* 的生产者/)).toBeInTheDocument()
    expect(screen.queryByText(/候选 AST 差异/)).not.toBeInTheDocument()
  })

  it('渲染定位事实与 kind=reject 的 merge_plan（原始 JSON 默认收起）', () => {
    render(<RuleFindingDiff item={item} />)
    expect(screen.getAllByText('validator_rule').length).toBeGreaterThan(0)
    expect(screen.getAllByText('repair_attempt').length).toBeGreaterThan(0)
    expect(screen.getAllByText('llm_failure').length).toBeGreaterThan(0)
    expect(screen.getByText(/kind=reject 的合并计划/)).toBeInTheDocument()
    // Collapse 收起 ⇒ 原始 JSON 内容不在 DOM
    expect(screen.queryByText(/"work_item_id": "wi1:rule_finding:t-1"/)).not.toBeInTheDocument()
  })

  it('attempt_count 为 null 时渲染"—（无写者）"，绝不显示 0', () => {
    render(<RuleFindingDiff item={item} />)
    expect(screen.getByText('—（无写者）')).toBeInTheDocument()
    expect(screen.queryByText('0')).not.toBeInTheDocument()
    expect(renderAttemptCount(item)).toBe('—（无写者）')
  })

  it('provenance 原样字符串 + 白话 Tooltip 双份呈现', async () => {
    render(<RuleFindingDiff item={item} />)
    // 原样字符串（机读）与白话（Tooltip）并存，白话不替换原值
    const raw = screen.getByText('unavailable:no_writer')
    expect(raw).toBeInTheDocument()
    expect(screen.getAllByText('row').length).toBeGreaterThan(0)
    await userEvent.hover(raw)
    await waitFor(() =>
      expect(screen.getByText('没有写者：该字段在源表里没有生产者')).toBeInTheDocument(),
    )
    expect(provenanceLabel('derived:fact_status')).toBe('后端按判据派生（fact_status）')
    expect(provenanceLabel('unavailable:semantics_mismatch')).toContain('语义不符')
  })
})

describe('RuleFindingDiff：④ 真差异（原文 ↔ 归一值）', () => {
  it('渲染 raw_text 与 normalized_value 以及并列候选', () => {
    const item = makeItem({
      source: 'evidence_conflict',
      reason_code: 'evidence_conflicting',
      source_ref: {
        candidates_kind: 'canonical_fact',
        field_key: 'amount',
        raw_text: '壹拾万元整',
        normalized_value: '100000.00',
        page_no: 2,
        sheet_name: null,
        status: 'conflicting',
        confidence: 0.62,
      },
      candidates: [
        { fact_candidate_id: 'fc-1', raw_text: '十万", ', normalized_value: '100000', status: 'conflicting' },
      ],
      allowed_actions: ['edit_source'],
    })
    render(<RuleFindingDiff item={item} />)
    expect(screen.getByText('原文（raw_text）')).toBeInTheDocument()
    expect(screen.getByText('壹拾万元整')).toBeInTheDocument()
    expect(screen.getByText('100000.00')).toBeInTheDocument()
    expect(screen.getByText('fc-1')).toBeInTheDocument()
  })
})

describe('RuleFindingDiff：② 名字级对照', () => {
  it('渲染 observed_name ↔ matched_canonical 与召回候选', () => {
    const item = makeItem({
      source: 'ontology_collision',
      reason_code: 'escalated_collision',
      source_ref: {
        filing: 'candidate_only',
        ontology_kind: 'field',
        ontology_status: 'escalated_collision',
        observed_name: '含税总价',
        matched_canonical: '价税合计',
        owner_name: '采购合同',
        basis: 'recall_component',
        confidence: 0.71,
        recall_candidates: [{ name: '价税合计', score: 0.71 }],
        ontology_options: [{ name: '总价', score: 0.55 }],
      },
      allowed_actions: ['provide_term', 'reject'],
    })
    render(<RuleFindingDiff item={item} />)
    expect(screen.getAllByText('含税总价').length).toBeGreaterThan(0)
    expect(screen.getAllByText('价税合计').length).toBeGreaterThan(0)
    expect(screen.getByText('召回候选（recall_candidates）')).toBeInTheDocument()
    expect(screen.getByText('本体选项（ontology_options）')).toBeInTheDocument()
  })
})

describe('RuleFindingDiff：⑤⑥⑦ 审查侧', () => {
  it('渲染 members / judge_errors / gap / plan_gap', () => {
    const item = makeItem({
      source: 'review_judge_challenged',
      reason_code: 'judge_verification_failed',
      source_ref: {
        signal: 'review_judge_challenged',
        reason_source: 'row',
        judge_challenged: true,
        manual_review_reason: null,
        judge_errors: ['judge_verifier: schema_violation'],
        gap: { need_keys: ['invoice_no'], plan_id: 'p-1' },
        plan_gap: [{ need_key: 'invoice_no', reason_code: 'material_missing', state: 'awaiting' }],
        members: [
          {
            review_result_id: 'rr-1',
            task_id: 'task-1',
            result: 'unverifiable',
            status: 'pending',
            doc_type: '增值税发票',
            rule_id: 'rule-1',
          },
        ],
      },
      allowed_actions: ['accept_auto_fix', 'manual_ast_patch', 'waive'],
    })
    render(<RuleFindingDiff item={item} />)
    expect(screen.getByText('涉及结果行（members[]，后端折叠后的成员）')).toBeInTheDocument()
    expect(screen.getByText('rr-1')).toBeInTheDocument()
    expect(screen.getAllByText('judge_verifier: schema_violation').length).toBeGreaterThan(0)
    expect(screen.getAllByText(/material_missing/).length).toBeGreaterThan(0)
  })
})

describe('RuleFindingDiff：③⑧ 只读事实', () => {
  it('③ 显示写通道未建立且不渲染任何动作', () => {
    const item = makeItem({
      source: 'field_binding_conflict',
      reason_code: 'field_binding_conflict',
      source_ref: {
        doc_type: '采购合同',
        doc_key: 'amount',
        rule_fields: ['amount'],
        binding_ids: ['b-1'],
        statuses: ['conflict'],
      },
      allowed_actions: [],
    })
    render(<RuleFindingDiff item={item} />)
    expect(screen.getByText('写通道未建立（归 E6.3）')).toBeInTheDocument()
    // 组件本身不渲染任何动作按钮；收件箱页的按钮集合 = allowed_actions（此处为空 ⇒ 无动作）
    for (const label of ['采纳自动修复', '退回重编译', '提供术语解释', '编辑原文', '风险豁免', '拒绝']) {
      expect(screen.queryByRole('button', { name: new RegExp(label) })).not.toBeInTheDocument()
    }
  })

  it('⑧ 显示写通道未建立（归 E7.2 / E7.3）并标出"最近似事实"来源', () => {
    const item = makeItem({
      source: 'knowledge_promotion_failure',
      reason_code: 'alias_write_skipped',
      source_ref: {
        candidate_id: 'cand-1',
        observed_name: '含税总价',
        matched_canonical: '价税合计',
        alias_written: false,
        rationale_keys: ['alias_write_skipped'],
        producer: 'ontology_resolver.resolve_batch',
        nearest_fact: true,
      },
      allowed_actions: [],
    })
    render(<RuleFindingDiff item={item} />)
    expect(screen.getByText('写通道未建立（归 E7.2 / E7.3）')).toBeInTheDocument()
    expect(screen.getByText('ontology_resolver.resolve_batch')).toBeInTheDocument()
  })
})

describe('RuleFindingDiff：失败验证点的新鲜来源（revalidate 字段全部可选）', () => {
  it('渲染 failed_stages / error_codes', () => {
    const item = makeItem({ source: 'rule_finding' })
    render(
      <RuleFindingDiff
        item={item}
        revalidate={{
          mode: 'deterministic',
          status: 'validated',
          run_status: 'failed',
          errors: 2,
          warnings: 1,
          error_codes: ['amount_mismatch'],
          field_validation_status: 'failed',
          failed_stages: [
            { stage: 'validator', status: 'failed', candidate_id: 'c-1', reason_code: 'amount_mismatch' },
          ],
          passed: false,
          validation_status: 'failed',
          finding_status: 'open',
          reopened: true,
          candidate_demoted: true,
        }}
      />,
    )
    expect(screen.getAllByText('amount_mismatch').length).toBeGreaterThan(0)
    expect(screen.getAllByText('validator').length).toBeGreaterThan(0)
  })

  it('响应只有少数字段（后端无 response_model）也不崩，且不编造缺失值', () => {
    const item = makeItem({ source: 'rule_finding' })
    render(<RuleFindingDiff item={item} revalidate={{ mode: 'rerun', status: 'accepted' }} />)
    expect(screen.getByText('本次重验没有 failed_stages。')).toBeInTheDocument()
    expect(screen.getByText('—（无 error_codes）')).toBeInTheDocument()
  })

  it('未重验时如实说明', () => {
    const item = makeItem({ source: 'rule_finding' })
    render(<RuleFindingDiff item={item} />)
    expect(screen.getByText('尚未重验（处置后会自动重验一次）。')).toBeInTheDocument()
  })
})

describe('RuleFindingDiff：未知来源不猜测语义', () => {
  it('闭集外的 source 只提示版本不一致', () => {
    const item = makeItem({ source: 'something_new' })
    render(<RuleFindingDiff item={item} />)
    const alert = screen.getByText('未知来源 something_new')
    expect(alert).toBeInTheDocument()
    expect(within(alert.closest('.ant-alert') as HTMLElement).getByText(/八值闭集/)).toBeInTheDocument()
  })
})
