/**
 * Task E6.5：人工决策卡片（`ResultsPage` 的「待人工决策」轴）。
 *
 * 三条铁律（Lead Q2/Q7/R3/R8）：
 * 1. **同一投影的第二视图**：分类来自后端 `item.escalation`（与收件箱 `review_signal`
 *    同文件同词表）；本组件**绝不用** `result`/`severity`/`reason_code` 自算队列或动作。
 * 2. **只读事实**：①②③ 一律"逐字渲染事实 + 跳收件箱"，**零写按钮**；只有 ④ 复用本页
 *    既有的 `PATCH /api/reviews/results/{id}/status`（不新增任何关闭入口）。
 * 3. **取不到就说取不到**：字段缺失显示"—（后端未返回）"，绝不拿 `false`/`0` 充数；
 *    关闭路径没有 `action` 键时显示"关闭路径未记录"，**不做 action → 文案映射**。
 */

import { useMemo, useState } from 'react'
import { Alert, Button, Descriptions, Divider, Input, Select, Space, Tag, Timeline, Typography } from 'antd'
import { CheckCircleOutlined, WarningOutlined } from '@ant-design/icons'
import type { ReviewEscalation, ReviewResultItem } from '../types'
import { ISSUE_STATUS_LABEL, RESULT_COLOR, RESULT_LABEL } from '../types'

const { Text, Paragraph } = Typography

/** 四类 → 标签（类名逐字来自后端；文案逐字来自任务书「UI 分类」）。 */
export const ESCALATION_CLASS_LABEL: Record<string, string> = {
  awaiting_evidence: '等待补齐证据',
  evidence_conflict: '证据冲突待裁决',
  judge_verification_failed: '判定验证未通过',
  human_override_required: '需人工改判',
}

/** 四类 → 人该做的动作（**展示文案**，不是"原因码 → 动作"映射表）。 */
export const ESCALATION_ACTION_TEXT: Record<string, string> = {
  awaiting_evidence: '补材料 / 重跑',
  evidence_conflict: '选择 / 解释证据',
  judge_verification_failed: '查看验证失败与模型原输出',
  human_override_required: '改判并填写适用范围',
}

/** 适用范围五值的中文标签（**值由后端下发**，前端只做标签；未知值逐字显示）。 */
export const APPLICABILITY_LABEL: Record<string, string> = {
  this_result: '本条结果',
  this_rule: '同规则',
  this_doc_type: '同文件类型',
  this_semantic_cluster: '同语义簇',
  tenant: '整个租户',
}

const CLASS_COLOR: Record<string, string> = {
  awaiting_evidence: 'gold',
  evidence_conflict: 'volcano',
  judge_verification_failed: 'magenta',
  human_override_required: 'blue',
}

/** 后端未返回该字段时的如实占位（绝不编造 `false`/`0`）。 */
export const MISSING = '—（后端未返回）'

const text = (value: unknown): string => {
  if (value === null || value === undefined || value === '') return MISSING
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  try {
    // 数组/短对象一行显示（原样值，不做语义改写）；其余缩进便于阅读
    return JSON.stringify(value, null, Array.isArray(value) ? undefined : 2)
  } catch {
    return String(value)
  }
}

export interface OverridePayload {
  result: 'pass' | 'fail' | 'unverifiable'
  note?: string
  applicability: string
}

export interface ReviewEscalationCardProps {
  item: ReviewResultItem
  escalation: ReviewEscalation
  /** 队列档位（后端 `summary.escalation.mode`）：`shadow` ⇒ 本卡片一律只读。 */
  mode: string
  /** 适用范围可选项（后端 `summary.escalation.applicability_values`）。 */
  applicabilityValues: string[]
  /** 页面权限（`review.execute`）：无权限时 ④ 也不给写入口。 */
  canEdit: boolean
  /** ④ 提交（复用本页既有 PATCH） */
  onSubmitOverride?: (payload: OverridePayload) => Promise<void>
  /** ①②③ 的去处：收件箱（**本页不提供关闭入口**） */
  onOpenInbox: () => void
  /** 打开详情抽屉（原始 detail 的原样视图） */
  onOpenDetail: () => void
}

export default function ReviewEscalationCard({
  item,
  escalation,
  mode,
  applicabilityValues,
  canEdit,
  onSubmitOverride,
  onOpenInbox,
  onOpenDetail,
}: ReviewEscalationCardProps) {
  const detail = (item.detail || {}) as Record<string, unknown>
  const gap = (detail.evidence_gap || null) as Record<string, unknown> | null
  const judge = (detail.judge || null) as Record<string, unknown> | null
  const override = (detail.human_override || null) as Record<string, unknown> | null
  const judgeErrors = useMemo(
    () => (Array.isArray(detail.judge_errors) ? (detail.judge_errors as unknown[]) : []),
    [detail.judge_errors],
  )
  const history = Array.isArray(item.status_history) ? item.status_history : []
  const lastHistory = history.length > 0 ? (history[history.length - 1] as Record<string, unknown>) : null
  const closingAction = lastHistory && 'action' in lastHistory ? text(lastHistory.action) : null

  const [verdict, setVerdict] = useState<'pass' | 'fail' | 'unverifiable'>(
    (item.result as 'pass' | 'fail' | 'unverifiable') || 'pass',
  )
  const [applicability, setApplicability] = useState<string | undefined>(undefined)
  const [note, setNote] = useState('')
  const [saving, setSaving] = useState(false)

  const classKey = String(escalation.class)
  const shadow = mode === 'shadow'
  /**
   * 写入口的**唯一判据** = 后端 `escalation.writable`（它已含"档位 ∧ 该类 ∧ 未改判"）
   * ＋ 页面权限 ＋ 非 shadow。**本组件不做任何"类名 == …"判断**（类名换了也必须照样
   * 渲染表单；由 `test_override_form_follows_writable_not_class_name` 反证）。
   */
  const canOverride = Boolean(escalation.writable) && canEdit && !shadow && !override
  /** 人写过的"需改判原因"事实（**数据驱动**：detail 里有这两键就渲染，与类名无关）。 */
  const hasManualFacts = detail.manual_review_required != null || detail.manual_review_reason != null
  const noPermission = Boolean(escalation.writable) && !canEdit && !shadow && !override
  const showReadOnlyNotice = !canOverride && !shadow && !override && !noPermission
  // 适用范围**必填**（前端从严；后端可选 ⇒ 有意偏离，见交付报告）；
  // 改判结论与现有结论相同时**禁用**：否则调用是 no-op（后端不写 human_override / 不记账），
  // 而"已改判"的成功提示就成了假话（收件箱同一情形是 422 action_payload_invalid）。
  const sameVerdict = verdict === item.result
  const submitDisabled = !applicability || saving || sameVerdict

  const submit = async () => {
    if (!onSubmitOverride || !applicability) return
    setSaving(true)
    try {
      await onSubmitOverride({
        result: verdict,
        note: note.trim() || undefined,
        applicability,
      })
    } finally {
      setSaving(false)
    }
  }

  return (
    <div
      data-testid={`escalation-card-${item.id}`}
      data-escalation-class={classKey}
      style={{
        border: '1px solid #e2e8f0',
        borderRadius: 8,
        padding: 12,
        marginBottom: 12,
        background: '#fff',
      }}
    >
      {/* 标题行：分类 + **两轴**（判定 verdict / 业务问题状态）——两轴同屏、互不覆盖 */}
      <Space size={8} wrap style={{ marginBottom: 8 }}>
        <Tag color={CLASS_COLOR[classKey] || 'default'} data-testid="escalation-class-tag">
          {ESCALATION_CLASS_LABEL[classKey] || classKey}
        </Tag>
        <Text type="secondary" style={{ fontSize: 12 }}>
          {ESCALATION_ACTION_TEXT[classKey] || classKey}
        </Text>
        <Tag color={RESULT_COLOR[item.result]} data-testid="verdict-axis">
          判定：{RESULT_LABEL[item.result] || item.result}
        </Tag>
        <Tag data-testid="issue-status-axis">
          问题状态：{ISSUE_STATUS_LABEL[item.status || ''] || item.status || MISSING}
        </Tag>
      </Space>

      <div style={{ fontSize: 12, color: '#64748b', marginBottom: 8 }}>
        {item.check_category || '（未分类检查项）'}
        {item.doc_type ? ` · ${item.doc_type}` : ''}
        {item.rule_text ? ` · ${item.rule_text}` : ''}
      </div>
      {item.issue_desc && (
        <Paragraph style={{ whiteSpace: 'pre-wrap', fontSize: 13, marginBottom: 8 }}>
          {item.issue_desc}
        </Paragraph>
      )}

      {/* 事实区：按分类**逐字**渲染数据位置，不翻译、不推断 */}
      {gap && (
        <>
          <Divider orientation="left" plain style={{ margin: '8px 0' }}>
            证据缺口（detail.evidence_gap 逐字）
          </Divider>
          <Descriptions column={1} size="small" bordered>
            <Descriptions.Item label="state">{text(gap.state)}</Descriptions.Item>
            <Descriptions.Item label="reason_code">{text(gap.reason_code)}</Descriptions.Item>
            <Descriptions.Item label="need_keys">
              {Array.isArray(gap.need_keys) ? text(gap.need_keys) : MISSING}
            </Descriptions.Item>
            <Descriptions.Item label="attempts">{text(gap.attempts)}</Descriptions.Item>
            <Descriptions.Item label="blocking_codes">
              {Array.isArray(gap.blocking_codes) ? text(gap.blocking_codes) : MISSING}
            </Descriptions.Item>
            <Descriptions.Item label="challenged">{text(gap.challenged)}</Descriptions.Item>
          </Descriptions>
        </>
      )}

      {judgeErrors.length > 0 && (
        <>
          <Divider orientation="left" plain style={{ margin: '8px 0' }}>
            验证失败点（detail.judge_errors 逐字）
          </Divider>
          <ul style={{ paddingLeft: 20, margin: 0, fontSize: 12 }}>
            {judgeErrors.map((err, index) => (
              <li key={index}>{text(err)}</li>
            ))}
          </ul>
        </>
      )}
      {detail.judge_rejected != null && (
        <>
          <Divider orientation="left" plain style={{ margin: '8px 0' }}>
            模型当时的原输出（detail.judge_rejected 逐字）
          </Divider>
          <pre
            data-testid="judge-rejected"
            style={{ background: '#f8fafc', padding: 8, borderRadius: 6, fontSize: 12, whiteSpace: 'pre-wrap' }}
          >
            {text(detail.judge_rejected)}
          </pre>
        </>
      )}
      {(judgeErrors.length > 0 || judge) && (
        <div style={{ fontSize: 12, color: '#64748b', marginTop: 4 }}>
          模型结论是否通过验证（detail.judge.verified）：{text(judge ? judge.verified : undefined)}
          {' · '}
          是否被 challenge（detail.judge_challenged）：{text(detail.judge_challenged)}
        </div>
      )}

      {hasManualFacts && (
        <>
          <Divider orientation="left" plain style={{ margin: '8px 0' }}>
            为什么需要人改判（detail 逐字）
          </Divider>
          <Descriptions column={1} size="small" bordered>
            <Descriptions.Item label="manual_review_required">
              {text(detail.manual_review_required)}
            </Descriptions.Item>
            <Descriptions.Item label="manual_review_reason">
              {text(detail.manual_review_reason)}
            </Descriptions.Item>
            <Descriptions.Item label="status_history 末条 action（关闭路径）">
              {closingAction === null ? '关闭路径未记录' : `关闭路径=${closingAction}`}
            </Descriptions.Item>
          </Descriptions>
        </>
      )}

      {/* 状态轨迹：**原样**渲染（存储词表，不翻译成需求书里的另一套词） */}
      {history.length > 0 && (
        <>
          <Divider orientation="left" plain style={{ margin: '8px 0' }}>
            状态轨迹（status_history 原样）
          </Divider>
          <Timeline
            items={history.map((entry, index) => {
              const row = entry as Record<string, unknown>
              return {
                key: index,
                children: (
                  <span style={{ fontSize: 12 }}>
                    {text(row.status)} · {text(row.at)} · {text(row.by_name ?? row.by)}
                    {row.note ? ` · ${text(row.note)}` : ''}
                    {'action' in row ? ` · 关闭路径=${text(row.action)}` : ' · 关闭路径未记录'}
                  </span>
                ),
              }
            })}
          />
        </>
      )}

      {/* 动作区 */}
      {override && (
        <Alert
          type="info"
          showIcon
          style={{ marginTop: 8 }}
          message="本条已人工改判，不再提供二次改判"
          description={
            <Space direction="vertical" size={2}>
              <Text style={{ fontSize: 12 }}>
                改判留痕：{text(override.from)} → {text(override.to)}
                {override.applicability ? ` · 适用范围：${text(override.applicability)}` : ''}
              </Text>
              <Text type="secondary" style={{ fontSize: 12 }}>
                再次改判会把互斥的纠正同时留在回灌清单里（自相矛盾）；撤销与版本化归 E7.1。
              </Text>
            </Space>
          }
        />
      )}

      {showReadOnlyNotice && (
        <Alert
          type="warning"
          showIcon
          icon={<WarningOutlined />}
          style={{ marginTop: 8 }}
          message="本页对这条审查项只读"
          description={
            <Text style={{ fontSize: 12 }}>
              补材料/重跑（①）、证据裁决（②）、验证失败复核（③）、以及本轮不可改判（④ 之外的档位/状态）
              的处置入口都在「统一例外收件箱」；本页不新增任何关闭入口。
            </Text>
          }
        />
      )}

      {shadow && (
        <Alert
          type="warning"
          showIcon
          style={{ marginTop: 8 }}
          message="shadow 档：本卡片只读"
          description={
            <Text style={{ fontSize: 12 }}>
              exceptions.inbox_v2_mode=shadow ⇒ 卡片不写入（与 off 档一致）；表格内既有的「改判」
              行为不变（不改旧链路）。
            </Text>
          }
        />
      )}
      {noPermission && (
        <Alert
          type="info"
          showIcon
          style={{ marginTop: 8 }}
          message="无 review.execute 权限：只读"
        />
      )}

      {canOverride && (
        <Space direction="vertical" size={8} style={{ width: '100%', marginTop: 8 }}>
          <div>
            <Text strong style={{ fontSize: 12 }}>
              适用范围（必填）
            </Text>
            <Select
              aria-label="适用范围"
              style={{ width: '100%', marginTop: 4 }}
              value={applicability}
              placeholder="这条修正适用于什么范围？"
              onChange={(value) => setApplicability(value)}
              options={applicabilityValues.map((value) => ({
                value,
                label: APPLICABILITY_LABEL[value] || value,
              }))}
            />
          </div>
          <div>
            <Text strong style={{ fontSize: 12 }}>
              改判结论
            </Text>
            {sameVerdict && (
              <Text type="secondary" style={{ fontSize: 12, marginLeft: 8 }}>
                与现有结论相同 ⇒ 无需改判（要采信现有结论请到收件箱用「采信现有结论」）
              </Text>
            )}
            <Select
              aria-label="改判结论"
              style={{ width: '100%', marginTop: 4 }}
              value={verdict}
              onChange={(value) => setVerdict(value)}
              options={[
                { value: 'pass', label: '通过' },
                { value: 'fail', label: '不通过' },
                { value: 'unverifiable', label: '无法核验' },
              ]}
            />
          </div>
          <div>
            <Text strong style={{ fontSize: 12 }}>
              改判依据（建议填写）
            </Text>
            <Input.TextArea
              aria-label="改判依据"
              rows={2}
              maxLength={500}
              style={{ marginTop: 4 }}
              value={note}
              onChange={(event) => setNote(event.target.value)}
            />
          </div>
        </Space>
      )}

      <Space size={8} wrap style={{ marginTop: 12 }}>
        <Button size="small" icon={<CheckCircleOutlined />} onClick={onOpenDetail}>
          详情
        </Button>
        {!canOverride && (
          <Button size="small" type="primary" onClick={onOpenInbox}>
            去收件箱处理
          </Button>
        )}
        {canOverride && (
          <Button
            size="small"
            type="primary"
            loading={saving}
            disabled={submitDisabled}
            onClick={() => void submit()}
          >
            确认改判
          </Button>
        )}
      </Space>
    </div>
  )
}
