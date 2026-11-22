import { Alert, Collapse, Descriptions, Empty, List, Space, Table, Tag, Tooltip, Typography } from 'antd'
import type { ColumnsType } from 'antd/es/table'
import type {
  ExceptionRevalidateResponse,
  ExceptionRevalidateStage,
  ExceptionWorkItem,
} from '../types'

const { Text, Paragraph } = Typography

/**
 * 与 `ResultsPage.formatDetailValue` **同口径**的取值渲染。
 *
 * 结果页里那个函数没有导出，而 E6.2 的文件清单不含 `ResultsPage.tsx`
 * ⇒ 此处按同一语义复刻（字符串原样 / 数字与布尔转字符串 / 其余 `JSON.stringify(…, null, 2)`），
 * 而不是为了复用去改一个本任务范围外的页面。
 */
export function formatDetailValue(value: unknown): string {
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

const REVIEW_SOURCES = [
  'review_evidence_gap',
  'review_manual_review',
  'review_judge_challenged',
]

/** `provenance` 原样字符串 → 白话（**原值仍然展示**，白话只是补充，不替换）。 */
export function provenanceLabel(provenance: string | undefined): string {
  const value = String(provenance ?? '')
  if (!value) return '未提供'
  if (value === 'row') return '逐字来自源数据行'
  if (value.startsWith('derived:')) return `后端按判据派生（${value.slice('derived:'.length)}）`
  if (value === 'unavailable:no_writer') return '没有写者：该字段在源表里没有生产者'
  if (value === 'unavailable:no_source') return '来源没有这个字段'
  if (value === 'unavailable:semantics_mismatch') return '语义不符（原值仍在 source_ref 里）'
  if (value === 'unavailable:source_read_failed') return '来源读取失败'
  return value
}

const asRecord = (value: unknown): Record<string, unknown> =>
  value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {}

const asArray = (value: unknown): unknown[] => (Array.isArray(value) ? value : [])

/** 九字段之一：`attempt_count === null` **不得**显示 0。 */
export function renderAttemptCount(item: ExceptionWorkItem): string {
  if (item.attempt_count !== null && item.attempt_count !== undefined) {
    return String(item.attempt_count)
  }
  const provenance = item.provenance?.attempt_count
  if (provenance === 'unavailable:no_writer') return '—（无写者）'
  return `—（${provenanceLabel(provenance)}）`
}

/**
 * 后端返回的 dict 列表**动态**渲染成表格（列取自各行的键并集，单元格原样取值）。
 *
 * 这样做的原因（红线 1/5）：候选/召回/证据的键由 LLM 侧数据决定，
 * 前端**不得**为某个来源手写"字段 → 中文列名"的映射表。
 */
function GenericDictTable({
  rows,
  emptyText,
}: {
  rows: Array<Record<string, unknown>>
  emptyText: string
}) {
  if (!rows.length) return <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description={emptyText} />
  const keys: string[] = []
  rows.forEach((row) => {
    Object.keys(row).forEach((key) => {
      if (!keys.includes(key)) keys.push(key)
    })
  })
  const columns: ColumnsType<Record<string, unknown>> = keys.map((key) => ({
    title: key,
    dataIndex: key,
    key,
    render: (value: unknown) => (
      <Text style={{ fontSize: 12, whiteSpace: 'pre-wrap' }}>{formatDetailValue(value)}</Text>
    ),
  }))
  return (
    <Table
      size="small"
      rowKey={(row) => JSON.stringify(row)}
      pagination={false}
      columns={columns}
      dataSource={rows}
      scroll={{ x: 'max-content' }}
    />
  )
}

/** ④ 证据冲突：**唯一真实可呈现的"原文 ↔ 候选"**（`raw_text` ↔ `normalized_value`）。 */
function EvidenceConflictDiff({ item }: { item: ExceptionWorkItem }) {
  const ref = asRecord(item.source_ref)
  const siblings = item.candidates
  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <Descriptions size="small" bordered column={1}>
        <Descriptions.Item label="原文（raw_text）">
          <Text strong>{formatDetailValue(ref.raw_text ?? '（未提供）')}</Text>
        </Descriptions.Item>
        <Descriptions.Item label="候选归一值（normalized_value）">
          <Text strong type="success">
            {formatDetailValue(ref.normalized_value ?? '（未提供）')}
          </Text>
        </Descriptions.Item>
        <Descriptions.Item label="字段 / 位置">
          {formatDetailValue(ref.field_key)} · 第 {formatDetailValue(ref.page_no)} 页 ·{' '}
          {formatDetailValue(ref.sheet_name ?? '—')}
        </Descriptions.Item>
        <Descriptions.Item label="证据状态 / 置信">
          <Tag>{formatDetailValue(ref.status)}</Tag>
          <Tag color="blue">{formatDetailValue(ref.confidence)}</Tag>
        </Descriptions.Item>
      </Descriptions>
      <div>
        <Text type="secondary" style={{ fontSize: 12 }}>
          同一槽位的其它候选（后端 `candidates[]` 原样，不求和、不折算）
        </Text>
        <GenericDictTable rows={siblings} emptyText="该条目没有并列候选" />
      </div>
    </Space>
  )
}

/** ② 本体冲突：名字级对照（观察名 ↔ 命中规范名 + 召回候选）。 */
function OntologyCollisionDiff({ item }: { item: ExceptionWorkItem }) {
  const ref = asRecord(item.source_ref)
  const recall = asArray(ref.recall_candidates).map(asRecord)
  const options = asArray(ref.ontology_options).map(asRecord)
  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <Descriptions size="small" bordered column={1}>
        <Descriptions.Item label="观察名（observed_name）">
          <Text strong>{formatDetailValue(ref.observed_name ?? '（未提供）')}</Text>
        </Descriptions.Item>
        <Descriptions.Item label="命中规范名（matched_canonical）">
          <Text strong type="success">
            {formatDetailValue(ref.matched_canonical ?? '（未命中）')}
          </Text>
        </Descriptions.Item>
        <Descriptions.Item label="种类 / 归属 / 状态">
          {formatDetailValue(ref.ontology_kind)} · {formatDetailValue(ref.owner_name ?? '—')} ·{' '}
          <Tag>{formatDetailValue(ref.ontology_status)}</Tag>
        </Descriptions.Item>
        <Descriptions.Item label="判据（basis）/ 置信">
          {formatDetailValue(ref.basis ?? '—')} · {formatDetailValue(ref.confidence)}
        </Descriptions.Item>
        <Descriptions.Item label="归档形态（filing）">
          {formatDetailValue(ref.filing)}（candidate+finding = 与联动 Finding 合并为一条）
        </Descriptions.Item>
      </Descriptions>
      <div>
        <Text type="secondary" style={{ fontSize: 12 }}>
          召回候选（recall_candidates）
        </Text>
        <GenericDictTable rows={recall} emptyText="没有召回候选" />
      </div>
      <div>
        <Text type="secondary" style={{ fontSize: 12 }}>
          本体选项（ontology_options）
        </Text>
        <GenericDictTable rows={options} emptyText="没有本体选项" />
      </div>
    </Space>
  )
}

/** ① 规则 Finding：**如实降级** —— 后端没有 `source_span` / `ast_diff` 生产者。 */
function RuleFindingDiffBody({ item }: { item: ExceptionWorkItem }) {
  const ref = asRecord(item.source_ref)
  const evidence = asArray(ref.evidence).map(asRecord)
  const proposals = asArray(ref.proposals).map(asRecord)
  const rejectProposals = proposals.filter((row) => String(row.kind ?? '') === 'reject')
  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <Alert
        type="warning"
        showIcon
        message="该来源未提供规则原文片段与候选 AST"
        description={
          <span>
            后端 `evidence` 里只有**定位事实**（kind 形如 validator_rule / critic_dimension /
            source_coverage / repair_attempt / llm_failure），全仓没有 `source_span` 与 `ast_diff`
            的生产者 ⇒ 本页**不伪造**"原文 ↔ 候选 AST"差异，只原样呈现定位事实与提案。
          </span>
        }
      />
      <Descriptions size="small" bordered column={1}>
        <Descriptions.Item label="Finding 类型 / 严重度">
          {formatDetailValue(ref.finding_type)} · {formatDetailValue(ref.severity)}
        </Descriptions.Item>
        <Descriptions.Item label="状态 / 重开次数">
          <Tag>{formatDetailValue(ref.status)}</Tag> · {formatDetailValue(ref.reopen_count)}
        </Descriptions.Item>
        <Descriptions.Item label="定位（target）">
          {formatDetailValue(ref.target_kind)} · {formatDetailValue(ref.target_ref)}
        </Descriptions.Item>
        <Descriptions.Item label="指纹（fingerprint）">
          <Text code style={{ fontSize: 12 }}>
            {formatDetailValue(ref.fingerprint)}
          </Text>
        </Descriptions.Item>
      </Descriptions>
      <div>
        <Text type="secondary" style={{ fontSize: 12 }}>
          定位事实（evidence[]，逐条原样；这也是静态"失败验证点"的唯一来源）
        </Text>
        <GenericDictTable rows={evidence} emptyText="该 Finding 没有 evidence 行" />
      </div>
      <div>
        <Text type="secondary" style={{ fontSize: 12 }}>
          提案（proposals[]；唯一生产者 rule_dedup_v2 只产 kind=reject）
        </Text>
        {rejectProposals.length > 0 ? (
          rejectProposals.map((row, index) => (
            <Collapse
              key={`reject-${index}`}
              style={{ marginBottom: 8 }}
              items={[
                {
                  key: 'merge_plan',
                  label: `kind=reject 的合并计划（merge_plan） #${index + 1}`,
                  children: (
                    <pre style={{ margin: 0, fontSize: 12, whiteSpace: 'pre-wrap' }}>
                      {formatDetailValue(row.merge_plan ?? row)}
                    </pre>
                  ),
                },
              ]}
            />
          ))
        ) : (
          <GenericDictTable rows={proposals} emptyText="该 Finding 没有 proposals" />
        )}
      </div>
    </Space>
  )
}

/** ⑤⑥⑦ 审查侧：成员行 + 判定错误 + 证据缺口。 */
function ReviewDiff({ item }: { item: ExceptionWorkItem }) {
  const ref = asRecord(item.source_ref)
  const members = asArray(ref.members).map(asRecord)
  const judgeErrors = asArray(ref.judge_errors)
  const gap = asRecord(ref.gap)
  const planGap = ref.plan_gap
  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <Descriptions size="small" bordered column={1}>
        <Descriptions.Item label="信号 / 原因来源">
          {formatDetailValue(ref.signal)} · {formatDetailValue(ref.reason_source)}
        </Descriptions.Item>
        <Descriptions.Item label="模型结论是否被挑战（judge_challenged）">
          {String(Boolean(ref.judge_challenged))}
        </Descriptions.Item>
        <Descriptions.Item label="人工标记原因">
          {formatDetailValue(ref.manual_review_reason ?? '—')}
        </Descriptions.Item>
        <Descriptions.Item label="缺口（gap）">
          {Object.keys(gap).length ? formatDetailValue(gap) : '—（无 evidence_gap）'}
        </Descriptions.Item>
        <Descriptions.Item label="计划缺口（plan_gap）">
          {planGap === null || planGap === undefined || asArray(planGap).length === 0
            ? '—（未命中 extraction_plans.stats.gap）'
            : formatDetailValue(planGap)}
        </Descriptions.Item>
      </Descriptions>
      <div>
        <Text type="secondary" style={{ fontSize: 12 }}>
          涉及结果行（members[]，后端折叠后的成员）
        </Text>
        <GenericDictTable rows={members} emptyText="没有成员行" />
      </div>
      <div>
        <Text type="secondary" style={{ fontSize: 12 }}>
          失败验证点（judge_errors[]）
        </Text>
        {judgeErrors.length ? (
          <List
            size="small"
            bordered
            dataSource={judgeErrors}
            renderItem={(entry) => (
              <List.Item>
                <Text style={{ fontSize: 12 }}>{formatDetailValue(entry)}</Text>
              </List.Item>
            )}
          />
        ) : (
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="没有 judge_errors" />
        )}
      </div>
    </Space>
  )
}

/** ③⑧ 只读事实 + "写通道未建立"（归 E6.3 / E7.2-E7.3）。 */
function ReadonlyFactDiff({
  item,
  pendingChannel,
}: {
  item: ExceptionWorkItem
  pendingChannel: string
}) {
  const ref = asRecord(item.source_ref)
  const rows = Object.entries(ref)
    .filter(([key]) => key !== 'doc_types')
    .map(([key, value]) => ({ key, value }))
  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <Alert
        type="info"
        showIcon
        message={`写通道未建立（${pendingChannel}）`}
        description="后端 `allowed_actions` 为空 ⇒ 本页不提供任何动作，只呈现在箱事实（绝不新建写通道）。"
      />
      <Table
        size="small"
        rowKey="key"
        pagination={false}
        columns={[
          { title: '键', dataIndex: 'key', key: 'key', width: 200 },
          {
            title: '值（后端原样）',
            dataIndex: 'value',
            key: 'value',
            render: (value: unknown) => (
              <Text style={{ fontSize: 12, whiteSpace: 'pre-wrap' }}>
                {formatDetailValue(value)}
              </Text>
            ),
          },
        ]}
        dataSource={rows}
      />
      <div>
        <Text type="secondary" style={{ fontSize: 12 }}>
          候选（candidates[]）
        </Text>
        <GenericDictTable rows={item.candidates} emptyText="没有候选行" />
      </div>
    </Space>
  )
}

/** 数据可用性分派（Q3）：**按来源决定能呈现什么**，呈现不了就明说。 */
export function RuleFindingDiffBodyFor({ item }: { item: ExceptionWorkItem }) {
  switch (item.source) {
    case 'evidence_conflict':
      return <EvidenceConflictDiff item={item} />
    case 'ontology_collision':
      return <OntologyCollisionDiff item={item} />
    case 'rule_finding':
      return <RuleFindingDiffBody item={item} />
    case 'field_binding_conflict':
      return <ReadonlyFactDiff item={item} pendingChannel="归 E6.3" />
    case 'knowledge_promotion_failure':
      return <ReadonlyFactDiff item={item} pendingChannel="归 E7.2 / E7.3" />
    default:
      return REVIEW_SOURCES.includes(String(item.source)) ? (
        <ReviewDiff item={item} />
      ) : (
        <Alert
          type="warning"
          showIcon
          message={`未知来源 ${String(item.source)}`}
          description="后端 source 是八值闭集；出现闭集外的值说明前后端版本不一致，本页只原样展示原始载荷，不猜测语义。"
        />
      )
  }
}

const stageColumns: ColumnsType<ExceptionRevalidateStage> = [
  { title: '阶段', dataIndex: 'stage', key: 'stage' },
  { title: '状态', dataIndex: 'status', key: 'status' },
  { title: '候选', dataIndex: 'candidate_id', key: 'candidate_id' },
  { title: '原因码', dataIndex: 'reason_code', key: 'reason_code' },
]

/** 这些来源的正文里已经渲染了静态 `evidence[]` / `judge_errors[]`，失败验证点区不再重复。 */
const BODY_RENDERS_STATIC_EVIDENCE = ['rule_finding', ...REVIEW_SOURCES]

/** 失败验证点：**两处真源**（来源静态 evidence + 操作后新鲜的 revalidate 产物）。 */
function FailurePoints({
  item,
  revalidate,
}: {
  item: ExceptionWorkItem
  revalidate?: ExceptionRevalidateResponse | null
}) {
  const ref = asRecord(item.source_ref)
  const staticEvidence = asArray(ref.evidence).map(asRecord)
  const judgeErrors = asArray(ref.judge_errors)
  const failedStages = asArray(revalidate?.failed_stages).map(asRecord)
  const includeStatic = !BODY_RENDERS_STATIC_EVIDENCE.includes(String(item.source))
  return (
    <Space direction="vertical" size={12} style={{ width: '100%' }}>
      <Text strong>失败验证点</Text>
      {includeStatic ? (
        <div>
          <Text type="secondary" style={{ fontSize: 12 }}>
            来源静态证据（source_ref.evidence[] / judge_errors[]）
          </Text>
          {staticEvidence.length ? (
            <GenericDictTable rows={staticEvidence} emptyText="没有静态证据行" />
          ) : judgeErrors.length ? (
            <List
              size="small"
              bordered
              dataSource={judgeErrors}
              renderItem={(entry) => (
                <List.Item>
                  <Text style={{ fontSize: 12 }}>{formatDetailValue(entry)}</Text>
                </List.Item>
              )}
            />
          ) : (
            <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="来源没有失败验证点载荷" />
          )}
        </div>
      ) : (
        <Text type="secondary" style={{ fontSize: 12 }}>
          来源静态证据已在上方呈现（evidence[] / judge_errors[]），此处只放重验产物。
        </Text>
      )}
      <div>
        <Text type="secondary" style={{ fontSize: 12 }}>
          最近一次重验产物（后端无 `response_model` ⇒ 字段全部可选，读取处一律存在性判断）
        </Text>
        {revalidate ? (
          <Space direction="vertical" size={8} style={{ width: '100%' }}>
            <Descriptions size="small" bordered column={2}>
              <Descriptions.Item label="档位">{formatDetailValue(revalidate.mode)}</Descriptions.Item>
              <Descriptions.Item label="运行状态">
                {formatDetailValue(revalidate.run_status ?? revalidate.status)}
              </Descriptions.Item>
              <Descriptions.Item label="错误数 / 警告数">
                {formatDetailValue(revalidate.errors ?? '—')} /{' '}
                {formatDetailValue(revalidate.warnings ?? '—')}
              </Descriptions.Item>
              <Descriptions.Item label="字段校验">
                {formatDetailValue(revalidate.field_validation_status ?? '—')}
              </Descriptions.Item>
              <Descriptions.Item label="error_codes" span={2}>
                {asArray(revalidate.error_codes).length
                  ? asArray(revalidate.error_codes).map((code) => (
                      <Tag color="red" key={String(code)}>
                        {String(code)}
                      </Tag>
                    ))
                  : '—（无 error_codes）'}
              </Descriptions.Item>
            </Descriptions>
            {failedStages.length ? (
              <Table
                size="small"
                rowKey={(row) =>
                  `${row.stage}|${row.status}|${row.candidate_id}|${row.reason_code}`
                }
                pagination={false}
                columns={stageColumns}
                dataSource={failedStages as unknown as ExceptionRevalidateStage[]}
              />
            ) : (
              <Text type="secondary" style={{ fontSize: 12 }}>
                本次重验没有 failed_stages。
              </Text>
            )}
          </Space>
        ) : (
          <Text type="secondary" style={{ fontSize: 12 }}>
            尚未重验（处置后会自动重验一次）。
          </Text>
        )}
      </div>
    </Space>
  )
}

/** 九字段 + 逐字段 provenance（原样字符串 + 白话 Tooltip）。 */
function ProvenanceTable({ item }: { item: ExceptionWorkItem }) {
  const fields: Array<{ key: string; label: string; value: unknown; provenance?: string }> = [
    { key: 'reason_code', label: '原因码', value: item.reason_code, provenance: item.provenance?.reason_code },
    {
      key: 'attempt_count',
      label: '已尝试次数',
      value: renderAttemptCount(item),
      provenance: item.provenance?.attempt_count,
    },
    { key: 'source_ref', label: '来源/证据', value: item.source_ref, provenance: item.provenance?.source_ref },
    { key: 'candidates', label: '候选', value: item.candidates, provenance: item.provenance?.candidates },
    {
      key: 'confidence_gap',
      label: '置信差',
      value: item.confidence_gap ?? '—（取不到）',
      provenance: item.provenance?.confidence_gap,
    },
    {
      key: 'impact_summary',
      label: '影响范围',
      value: item.impact_summary ?? '—（取不到）',
      provenance: item.provenance?.impact_summary,
    },
    {
      key: 'recommended_action',
      label: '推荐动作',
      value: item.recommended_action ?? '—（来源没有推荐）',
      provenance: item.provenance?.recommended_action,
    },
    { key: 'bulkable', label: '是否可批量', value: item.bulkable ?? '—（取不到）', provenance: item.provenance?.bulkable },
    { key: 'risk_level', label: '风险等级', value: item.risk_level ?? '—（取不到）', provenance: item.provenance?.risk_level },
  ]
  return (
    <Space direction="vertical" size={8} style={{ width: '100%' }}>
      <Text strong>九字段与逐字段 provenance</Text>
      <Table
        size="small"
        rowKey="key"
        pagination={false}
        columns={[
          { title: '字段', dataIndex: 'label', key: 'label', width: 120 },
          {
            title: '值',
            dataIndex: 'value',
            key: 'value',
            render: (value: unknown) => (
              <Text style={{ fontSize: 12, whiteSpace: 'pre-wrap' }}>{formatDetailValue(value)}</Text>
            ),
          },
          {
            title: 'provenance',
            dataIndex: 'provenance',
            key: 'provenance',
            width: 260,
            render: (value: unknown) => {
              const raw = value === undefined ? '' : String(value)
              return (
                <Tooltip title={provenanceLabel(raw)}>
                  <Text code style={{ fontSize: 12 }}>
                    {raw || '（未提供）'}
                  </Text>
                </Tooltip>
              )
            },
          },
        ]}
        dataSource={fields}
      />
    </Space>
  )
}

export interface RuleFindingDiffProps {
  item: ExceptionWorkItem
  /** 最近一次 `revalidate` 的响应（**字段全部可选**）。 */
  revalidate?: ExceptionRevalidateResponse | null
}

/**
 * 原文 ↔ 候选差异组件（需求 ③）。
 *
 * **数据可用性分派**（Lead Q3 裁决）：能呈现真差异的来源就呈现（④ / ②），
 * 呈现不了的（①）**显式说明缺哪个生产者**，绝不编造差异、也不要求人通读全部 JSON。
 */
export default function RuleFindingDiff({ item, revalidate }: RuleFindingDiffProps) {
  return (
    <Space direction="vertical" size={16} style={{ width: '100%' }}>
      <RuleFindingDiffBodyFor item={item} />
      <FailurePoints item={item} revalidate={revalidate} />
      <ProvenanceTable item={item} />
      <Collapse
        items={[
          {
            key: 'raw',
            label: '原始 JSON（默认收起；不必通读）',
            children: (
              <Paragraph>
                <pre style={{ margin: 0, fontSize: 12, whiteSpace: 'pre-wrap', maxHeight: 360, overflow: 'auto' }}>
                  {formatDetailValue(item)}
                </pre>
              </Paragraph>
            ),
          },
        ]}
      />
    </Space>
  )
}
