import { useCallback, useEffect, useState } from 'react'
import {
  Alert,
  Button,
  Descriptions,
  Empty,
  Input,
  Modal,
  Space,
  Spin,
  Table,
  Tag,
  Typography,
  message,
} from 'antd'
import { knowledgeApi, getErrorMessage } from '../api/client'
import type {
  KnowledgeLifecycleEntry,
  KnowledgeLifecycleResponse,
  KnowledgeRow,
} from '../types'

const { Text, Paragraph } = Typography
const { TextArea } = Input

/**
 * Task E7.4 C4：修正知识生命周期与生效范围（任务书步骤④）。
 *
 * **一个面，不是第五个页面**：本文件导出两个组件，挂在既有四处
 * （`RulesPage` 知识列 + 抽屉 / `ResultsPage` 详情抽屉 / `DocTypesPage` 展开行 /
 * `SkillTab` 折叠区内的"待批准"区）——不新增路由、不新增一级菜单项。
 *
 * 三条不能踩的线：
 *
 * 1. **档位从后端响应读**（`response.mode` / `response.shadow`，照 E6.4
 *    `defect-summary.mode` 先例）：前端**绝不**自算档位（自算就是第二条真源）。
 * 2. **"是否已生效"与"适用范围"分列两行**：`effective_surface` 恒为 `[]`（今天没有
 *    生效面写入通道）⇒ 逐字显示 {@link EFFECTIVE_SURFACE_PENDING_NOTE}；
 *    `applicability` 是 LLM 泛化的**范围** ⇒ 单独一行 {@link KNOWLEDGE_APPLICABILITY_LABEL}。
 *    **绝不**把"生效面尚未接入"写成"已生效"。
 * 3. **HTTP 失败静默不渲染且不抛**（`off` 档 503 / 网络失败 / 该实例无修正 ⇒ `null`）：
 *    生命周期是**附加说明**，不是页面的承重内容 —— 它失败不能把宿主页面一起打挂。
 */

/** 生效面尚未接入的**逐字**文案（Q5b；`effective_surface` 为空时显示这一句）。 */
export const EFFECTIVE_SURFACE_PENDING_NOTE = '生效面尚未接入（登记 E8.2/E8.3）'

/** 知识适用范围的列名（与人工声明的适用范围**分列**，防混同）。 */
export const KNOWLEDGE_APPLICABILITY_LABEL = '适用范围（LLM 泛化）'

/** 人工声明的适用范围的列名（ResultsPage 的 `human_override.applicability` 用这一句）。 */
export const HUMAN_APPLICABILITY_LABEL = '适用范围（人工声明）'

/** `captured_state` 的显示文案（逐字；`unassigned` = 尚未归属（未泛化））。 */
export const CAPTURED_STATE_LABELS: Record<string, string> = {
  unassigned: '尚未归属（未泛化）',
  assigned: '已归属知识',
}

/** 动作按钮文案（动作名逐字取后端 `allowed_actions`，前端不翻译、不新增）。 */
export const ACTION_LABELS: Record<string, string> = {
  approve: '批准生效',
  retire: '退役',
}

/** 两个写动作的必填理由提示。 */
export const RATIONALE_PLACEHOLDER = '请写明理由（必填，后端要求 rationale）'

interface LifecycleProps {
  subjectType: string
  subjectId: string
  /** 宿主位置（只影响标题与密度，不影响判据）。 */
  title?: string
  onChanged?: () => void
  /** 紧凑模式用于列表/抽屉（少一两行说明）。 */
  compact?: boolean
}

function eventSummary(entry: KnowledgeLifecycleEntry): string {
  const event = entry.event
  const target = event.doc_type ? `${event.doc_type}｜` : ''
  return `${target}${event.field}: ${event.before || '（空）'} → ${event.after || '（空）'}`
}

/** 状态标签（中文逐字取后端 `status_label`，前端不自造）。 */
export function statusTag(knowledge: KnowledgeRow) {
  const color =
    knowledge.status === 'retired'
      ? 'default'
      : knowledge.status === 'ineffective'
        ? 'red'
        : knowledge.status === 'validated'
          ? 'gold'
          : knowledge.status === 'candidate'
            ? 'blue'
            : 'green'
  return <Tag color={color}>{knowledge.status_label}</Tag>
}

/**
 * 一行知识的两条**分列**事实：适用范围（LLM 泛化）与生效面（是否已生效）。
 *
 * 导出成独立函数是为了让"分列"这件事可被**行为测试**逐字断言（`R1`）。
 */
export function knowledgeFacts(knowledge: KnowledgeRow): Array<{ label: string; value: string }> {
  return [
    {
      label: KNOWLEDGE_APPLICABILITY_LABEL,
      value: knowledge.applicability_label || knowledge.applicability || '未声明适用范围',
    },
    {
      label: '生效面',
      // ★ 恒空（今天没有任何生效面写入通道）⇒ 逐字"生效面尚未接入（登记 E8.2/E8.3）"
      value: knowledge.effective_surface.length
        ? knowledge.effective_surface.join('、')
        : EFFECTIVE_SURFACE_PENDING_NOTE,
    },
  ]
}

/** 写动作（`approve` / `retire`）共用的理由弹窗。 */
function useKnowledgeWrite(onDone?: () => void) {
  const [pending, setPending] = useState<{ id: string; action: string } | null>(null)
  const [rationale, setRationale] = useState('')
  const [saving, setSaving] = useState(false)

  const open = useCallback((id: string, action: string) => {
    setPending({ id, action })
    setRationale('')
  }, [])

  const submit = useCallback(async () => {
    if (!pending) return
    if (!rationale.trim()) {
      message.warning('请填写理由（后端必填 rationale）')
      return
    }
    setSaving(true)
    try {
      if (pending.action === 'approve') {
        await knowledgeApi.approve(pending.id, rationale.trim())
      } else if (pending.action === 'retire') {
        await knowledgeApi.retire(pending.id, rationale.trim())
      }
      message.success('已提交')
      setPending(null)
      onDone?.()
    } catch (e) {
      // 后端契约错误（`promotion_gate_failed` / `shadow_mode_read_only`）逐字显示——
      // **绝不**把失败说成成功，也绝不吞掉原因。
      message.error('提交失败: ' + getErrorMessage(e))
    } finally {
      setSaving(false)
    }
  }, [onDone, pending, rationale])

  const modal = (
    <Modal
      title={pending ? `确认「${ACTION_LABELS[pending.action] ?? pending.action}」` : ''}
      open={pending !== null}
      onOk={submit}
      onCancel={() => setPending(null)}
      confirmLoading={saving}
      okText="提交"
      cancelText="取消"
    >
      <Paragraph type="secondary" style={{ fontSize: 12 }}>
        理由会写进知识行与 append-only 审计（谁批的、为什么，必须可追溯）。
      </Paragraph>
      <TextArea
        rows={3}
        aria-label="处理理由"
        value={rationale}
        onChange={(e) => setRationale(e.target.value)}
        placeholder={RATIONALE_PLACEHOLDER}
      />
    </Modal>
  )

  return { open, modal }
}

/** 一条知识行的详情块（状态 + 两条分列事实 + 动作按钮）。 */
function KnowledgeBlock({
  knowledge,
  mode,
  onOpenAction,
}: {
  knowledge: KnowledgeRow
  mode: string
  onOpenAction: (id: string, action: string) => void
}) {
  return (
    <div style={{ marginTop: 4 }}>
      <Space size={6} wrap>
        {statusTag(knowledge)}
        {knowledge.knowledge_kind && <Tag>{knowledge.knowledge_kind}</Tag>}
        <Text type="secondary" style={{ fontSize: 12 }}>
          复发 {knowledge.recurrence_count}｜成员 {knowledge.member_count}
        </Text>
        {knowledge.requires_human_approval && (
          <Tag color="gold">高风险：需人工批准</Tag>
        )}
      </Space>
      {knowledge.statement && (
        <Paragraph style={{ margin: '4px 0 0', fontSize: 12 }}>{knowledge.statement}</Paragraph>
      )}
      <Descriptions size="small" column={1} style={{ marginTop: 4 }}>
        {knowledgeFacts(knowledge).map((fact) => (
          <Descriptions.Item key={fact.label} label={fact.label}>
            {fact.label === '生效面' ? (
              <Text type="warning">{fact.value}</Text>
            ) : (
              <Text>{fact.value}</Text>
            )}
          </Descriptions.Item>
        ))}
      </Descriptions>
      {knowledge.allowed_actions.length > 0 && (
        <Space size={6}>
          {knowledge.allowed_actions.map((action) => (
            <Button
              key={action}
              size="small"
              type={action === 'approve' ? 'primary' : 'default'}
              danger={action === 'retire'}
              disabled={mode === 'shadow'}
              onClick={() => onOpenAction(knowledge.id, action)}
            >
              {ACTION_LABELS[action] ?? action}
            </Button>
          ))}
          {mode === 'shadow' && <Text type="secondary">shadow 档只读</Text>}
        </Space>
      )}
    </div>
  )
}

/**
 * 按**实例**读知识生命周期（`RulesPage` 抽屉 / `ResultsPage` 详情抽屉 / `DocTypesPage` 行内）。
 *
 * `subjectType` 取后端闭集 `rule` / `review_result` / `document_type`；
 * `subjectId` 是字符串（后端不做 UUID 强制转换）。
 */
export default function KnowledgeLifecycle({
  subjectType,
  subjectId,
  title = '修正知识生命周期',
  compact = false,
  onChanged,
}: LifecycleProps) {
  const [data, setData] = useState<KnowledgeLifecycleResponse | null>(null)
  const [loading, setLoading] = useState(false)

  const load = useCallback(async () => {
    if (!subjectType || !subjectId) return
    setLoading(true)
    try {
      const response = await knowledgeApi.lifecycle({
        subject_type: subjectType,
        subject_id: subjectId,
      })
      setData(response)
    } catch {
      // 静默不渲染（`off` 档 503 / 网络失败 / 无权限）：不抛、不弹错、不留脏状态。
      setData(null)
    } finally {
      setLoading(false)
    }
  }, [subjectId, subjectType])

  const { open, modal } = useKnowledgeWrite(() => {
    onChanged?.()
    void load()
  })

  useEffect(() => {
    void load()
  }, [load])

  if (!subjectType || !subjectId) return null
  // ★ HTTP 失败 / off 档 ⇒ **什么都不渲染**（宿主页面照常）。
  if (data === null) return loading ? <Spin size="small" /> : null
  if (data.entries.length === 0 && compact) return null

  return (
    <div>
      <Space size={6} wrap style={{ marginBottom: 6 }}>
        <Text strong>{title}</Text>
        <Tag>{data.entries.length} 条修正</Tag>
        {data.producer === 'none' && <Tag color="default">该实例类型尚无生产者</Tag>}
      </Space>
      {data.entries.length === 0 ? (
        <Empty
          image={Empty.PRESENTED_IMAGE_SIMPLE}
          description={`暂无修正事件（该实例类型生产者：${data.producer}）`}
        />
      ) : (
        <Table<KnowledgeLifecycleEntry>
          rowKey={(row) => row.event.id}
          size="small"
          pagination={false}
          dataSource={data.entries}
          columns={[
            {
              title: '修正',
              key: 'event',
              render: (_: unknown, row) => (
                <Space direction="vertical" size={0}>
                  <Text style={{ fontSize: 12 }}>{eventSummary(row)}</Text>
                  <Text type="secondary" style={{ fontSize: 11 }}>
                    {row.event.scope}
                    {row.event.human_rationale ? `｜${row.event.human_rationale}` : ''}
                  </Text>
                </Space>
              ),
            },
            {
              title: '捕获',
              key: 'captured',
              width: 160,
              render: (_: unknown, row) => (
                <Tag color={row.captured_state === 'assigned' ? 'green' : 'orange'}>
                  {CAPTURED_STATE_LABELS[row.captured_state] ?? row.captured_state}
                </Tag>
              ),
            },
            {
              title: '知识',
              key: 'knowledge',
              render: (_: unknown, row) =>
                row.knowledge === null ? (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {row.captured_basis}
                  </Text>
                ) : (
                  <KnowledgeBlock
                    knowledge={row.knowledge}
                    mode={data.mode}
                    onOpenAction={open}
                  />
                ),
            },
          ]}
        />
      )}
      {!compact && (
        <Alert
          type="info"
          showIcon
          style={{ marginTop: 8 }}
          message="captured 的机读定义"
          description={
            <span style={{ fontSize: 12 }}>
              {data.captured_definition.unassigned}；{data.captured_definition.assigned}。
              {data.captured_definition.knowledge_row_created === false &&
                'captured 不落知识行（不借 status 的 server_default 造行）。'}
            </span>
          }
        />
      )}
      {modal}
    </div>
  )
}

/**
 * "待批准知识"区（`SkillTab` 折叠区内）——**与 ④ 同一个面**，不新增第五个页面。
 *
 * 只列 `status='validated'` 且服务端给出 `approve` 动作的行；
 * 按钮集合逐字取 `allowed_actions`（前端不自算）。
 */
export function PendingKnowledgeApprovals({ onChanged }: { onChanged?: () => void }) {
  const [rows, setRows] = useState<KnowledgeRow[]>([])
  const [loading, setLoading] = useState(false)
  const [gone, setGone] = useState(false)

  const load = useCallback(async () => {
    setLoading(true)
    try {
      const response = await knowledgeApi.list({ status: 'validated' })
      setRows(response.items.filter((row) => row.allowed_actions.includes('approve')))
      setGone(false)
    } catch {
      // `off` 档 / 无权限 ⇒ 静默不渲染
      setRows([])
      setGone(true)
    } finally {
      setLoading(false)
    }
  }, [])

  const { open, modal } = useKnowledgeWrite(() => {
    onChanged?.()
    void load()
  })

  useEffect(() => {
    void load()
  }, [load])

  if (gone || (rows.length === 0 && !loading)) return null

  return (
    <div>
      <Paragraph type="secondary" style={{ fontSize: 12 }}>
        这些修正已被 LLM 泛化并通过六门评测，但属高风险 ⇒ **停在等待人工批准**；
        未经批准不会生效（按钮集合由服务端 `allowed_actions` 给出）。
      </Paragraph>
      <Table<KnowledgeRow>
        rowKey="id"
        size="small"
        loading={loading}
        pagination={false}
        dataSource={rows}
        columns={[
          {
            title: '知识',
            key: 'statement',
            render: (_: unknown, row) => (
              <Space direction="vertical" size={0}>
                <Space size={6}>
                  {statusTag(row)}
                  {row.knowledge_kind && <Tag>{row.knowledge_kind}</Tag>}
                </Space>
                <Text style={{ fontSize: 12 }}>{row.statement}</Text>
              </Space>
            ),
          },
          {
            title: '适用范围 / 生效面',
            key: 'facts',
            render: (_: unknown, row) => (
              <Space direction="vertical" size={0}>
                {knowledgeFacts(row).map((fact) => (
                  <Text
                    key={fact.label}
                    type={fact.label === '生效面' ? 'warning' : undefined}
                    style={{ fontSize: 12 }}
                  >
                    {fact.label}：{fact.value}
                  </Text>
                ))}
              </Space>
            ),
          },
          {
            title: '动作',
            key: 'actions',
            width: 180,
            render: (_: unknown, row) => (
              <Space size={6}>
                {row.allowed_actions.map((action) => (
                  <Button
                    key={action}
                    size="small"
                    type={action === 'approve' ? 'primary' : 'default'}
                    danger={action === 'retire'}
                    onClick={() => open(row.id, action)}
                  >
                    {ACTION_LABELS[action] ?? action}
                  </Button>
                ))}
              </Space>
            ),
          },
        ]}
      />
      {modal}
    </div>
  )
}
