import { memo, useCallback, useEffect, useMemo, useState } from 'react'
import {
  Alert, Button, Card, Descriptions, Empty, Input, Modal, Select, Space, Spin,
  Table, Tag, Tooltip, Typography, message,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'
import {
  exceptionsApi,
  getApiErrorCode,
  getErrorMessage,
  ontologyCandidatesApi,
} from '../api/client'
import type { OntologyCandidate, OntologyResolutionAction, OntologyResolutionRequest } from '../types'
import { useAuth } from '../auth/AuthContext'
import { formatDetailValue } from './RuleFindingDiff'

const { Text, Paragraph } = Typography

/**
 * 本体候选裁决卡片（Task E6.3 C4）。
 *
 * 铁律（Q7/Q8，逐条对应实现）：
 * 1. **按钮集合 = 后端 `allowed_actions`（逐字）**——本文件不写死任何动作清单，
 *    也不新增判据（后端 `not in allowed_actions ⇒ 422`）；
 * 2. 规范名只在 `recall_candidates[].canonical` + 服务端算出的 `recommended_canonical`
 *    里**单选**，**不给自由文本**；推荐值只展示、**不预选**（前端不自选 top1）；
 * 3. 请求体只有 `{action, canonical, reason}`（`ONTOLOGY_RESOLUTION_REQUEST_KEYS`）——
 *    **永不出现别名 / 绑定字段**（Q7 第四层：面枚举断言见 `src/api/ontologySurface.test.ts`）；
 * 4. `shadow === true` ⇒ 顶部横幅 + **全部按钮 disabled**（写端点一律 409）。
 *    `mode === "off"` ⇒ 徽标"本体解析未启用"但按钮可用（与后端 off 语义一致）；
 * 5. `request_sample` 零知识资产写入且 `status` 不变 ⇒ 文案如实说"状态未变更、仍在待裁决"，
 *    候选**仍在卡片里**（绝不显示"已处理/已请求成功"）。
 */

/** 五个动作的中文名（**只用于展示**；可选集合一律来自 `allowed_actions`）。 */
export const ONTOLOGY_ACTION_LABELS: Record<string, string> = {
  undo: '撤销上次裁决',
  provide_term: '合并为推荐概念',
  new_provisional: '作为新概念（provisional）',
  reject: '拒绝并保留负知识',
  request_sample: '请求补样例',
}

/** 按钮/选项文案 = 中文名（动作原文）——动作原文逐字可见，便于与后端集合对账。 */
export function ontologyActionLabel(action: string): string {
  const label = ONTOLOGY_ACTION_LABELS[action]
  return label ? `${label}（${action}）` : action
}

/**
 * ② 的**跨页身份串**（Q8）：与例外收件箱**同一字符串**。
 *
 * 收件箱侧 `work_item_id` 由后端投影生成；本卡片按同一格式拼出并展示，两侧测试各钉一次。
 */
export function ontologyCollisionWorkItemId(candidateId: string): string {
  return `wi1:ontology_collision:${candidateId}`
}

/** ③ 的只读指针（本卡片**不**新建第二写通道）。 */
export const FIELD_BINDING_POINTER_HINT =
  '处置入口在例外收件箱 `/exceptions`（本卡片不新建第二写通道）'

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === 'object' && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {}
}

/** 后端 dict 列表**动态**渲染（列取自各行的键并集；不为某个来源手写"字段 → 中文列名"）。 */
function DictTable({
  rows,
  emptyText,
  testId,
}: {
  rows: Array<Record<string, unknown>>
  emptyText: string
  testId?: string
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
      data-testid={testId}
      size="small"
      rowKey={(row, index) => `${index}-${JSON.stringify(row)}`}
      pagination={false}
      columns={columns}
      dataSource={rows}
      scroll={{ x: 'max-content' }}
    />
  )
}

/** 规范名候选：`recall_candidates[].canonical` + 服务端 `recommended_canonical`（去重、保序）。 */
export function canonicalOptionsFor(candidate: OntologyCandidate): string[] {
  const names: string[] = []
  const push = (value: unknown) => {
    const name = String(value ?? '').trim()
    if (name && !names.includes(name)) names.push(name)
  }
  ;(candidate.recall_candidates || []).forEach((row) => push(asRecord(row).canonical))
  push(candidate.recommended_canonical)
  return names
}

export interface OntologyResolutionCardProps {
  /** 要拉取的候选种类（每个 kind 一次 `GET /api/ontology-candidates?kind=…`）。 */
  kinds: string[]
  /** 归属名（DocTypesPage 传当前文档类型名 ⇒ 只显示归属该类型的 `field` 候选）。 */
  ownerName?: string
  title?: string
  /** 裁决成功后回调（页面据此刷新自身数据）。 */
  onResolved?: () => void
  /** 页面级只读（权限不足时由页面显式传入，与 `rules.manage` 判定取或）。 */
  readOnly?: boolean
}

function OntologyResolutionCard({
  kinds,
  ownerName,
  title,
  onResolved,
  readOnly,
}: OntologyResolutionCardProps) {
  const { hasPermission } = useAuth()
  const canManage = hasPermission('rules.manage')
  const permissionReadOnly = Boolean(readOnly) || !canManage

  const kindList = useMemo(() => kinds.filter(Boolean), [kinds])
  const kindsKey = kindList.join('|')

  const [items, setItems] = useState<OntologyCandidate[]>([])
  const [loading, setLoading] = useState(false)
  const [loadError, setLoadError] = useState<unknown>(null)
  const [shadow, setShadow] = useState(false)
  const [modes, setModes] = useState<Record<string, string>>({})

  const [conflictCount, setConflictCount] = useState<number | 'unavailable' | null>(null)

  const [active, setActive] = useState<{ candidate: OntologyCandidate; action: string } | null>(
    null,
  )
  const [canonical, setCanonical] = useState<string | undefined>(undefined)
  const [reason, setReason] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [actionError, setActionError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)

  const [details, setDetails] = useState<Record<string, OntologyCandidate>>({})
  const [detailLoading, setDetailLoading] = useState<string | null>(null)
  const [detailError, setDetailError] = useState<string | null>(null)

  const load = useCallback(async () => {
    if (!kindsKey) {
      setItems([])
      return
    }
    const requested = kindsKey.split('|')
    setLoading(true)
    setLoadError(null)
    try {
      // 每个 kind 一次列表请求（**不为每行调详情**）；详情只在人点开时单条拉取。
      const responses = await Promise.all(
        requested.map((kind) => ontologyCandidatesApi.list({ kind, limit: 200 })),
      )
      const nextModes: Record<string, string> = {}
      requested.forEach((kind, index) => {
        nextModes[kind] = String(responses[index].mode ?? '')
      })
      const merged: OntologyCandidate[] = []
      requested.forEach((kind, index) => {
        responses[index].candidates.forEach((candidate) => {
          // field 候选只显示归属当前文档类型的那些（ownerName 缺省 ⇒ 不筛）
          if (kind === 'field' && ownerName && String(candidate.owner_name || '') !== ownerName) {
            return
          }
          merged.push(candidate)
        })
      })
      setItems(merged)
      setModes(nextModes)
      setShadow(
        responses.some(
          (response) =>
            Boolean(response.shadow) || response.candidates.some((candidate) => candidate.shadow),
        ),
      )
    } catch (error) {
      // 403 / 网络错误一律渲染成 error / permission 态：不抛出、不 toast 轰炸
      setLoadError(error)
      setItems([])
    } finally {
      setLoading(false)
    }
  }, [kindsKey, ownerName])

  useEffect(() => {
    void load()
  }, [load])

  // ③ 的只读指针：条数**只**来自例外收件箱投影（本卡片不新建写通道、不自算冲突）。
  useEffect(() => {
    if (!ownerName || !kindsKey.split('|').includes('field')) {
      setConflictCount(null)
      return
    }
    let alive = true
    setConflictCount(null)
    exceptionsApi
      .listInbox({ source: 'field_binding_conflict', limit: 200 })
      .then((data) => {
        if (!alive) return
        const mine = (data.items || []).filter(
          (item) => String(asRecord(item.source_ref).doc_type ?? '') === ownerName,
        )
        setConflictCount(mine.length)
      })
      .catch(() => {
        // 收件箱未启用（503）/ 权限不足：如实显示"未取到"，不编造数字、不弹 toast
        if (alive) setConflictCount('unavailable')
      })
    return () => {
      alive = false
    }
  }, [ownerName, kindsKey])

  const canWrite = !permissionReadOnly && !shadow

  const modeBadge = useMemo(() => {
    const values = Object.entries(modes)
    if (!values.length) return null
    const distinct = Array.from(new Set(values.map(([, value]) => value)))
    if (distinct.length === 1) return distinct[0]
    return `多 kind 不一致（${values.map(([kind, value]) => `${kind}=${value}`).join('、')}）`
  }, [modes])

  const openResolve = (candidate: OntologyCandidate, action: string) => {
    setActive({ candidate, action })
    // recommended_canonical **不预选**（服务端只是提示；前端不自选 top1）
    setCanonical(undefined)
    setReason('')
    setActionError(null)
    setNotice(null)
  }

  const loadDetail = async (candidate: OntologyCandidate) => {
    setDetailLoading(candidate.id)
    setDetailError(null)
    try {
      const data = await ontologyCandidatesApi.get(candidate.id)
      setDetails((previous) => ({ ...previous, [candidate.id]: data }))
    } catch (error) {
      setDetailError(
        `详情加载失败（GET /api/ontology-candidates/${candidate.id}）：` +
          `${getApiErrorCode(error) ?? getErrorMessage(error, '未知错误')}`,
      )
    } finally {
      setDetailLoading(null)
    }
  }

  const submit = async () => {
    if (!active) return
    const { candidate, action } = active
    if (!canWrite) {
      setActionError('当前档位/权限不允许写：本卡片不发请求（shadow 档后端一律 409）')
      return
    }
    if (action === 'reject' && !reason.trim()) {
      setActionError('拒绝必须填写理由（负知识要能被人读懂，后端也要求留痕）')
      return
    }
    const payload: OntologyResolutionRequest = {
      action: action as OntologyResolutionAction,
      reason: reason.trim(),
    }
    // 只给结论：规范名来自单选（可为空 ⇒ 后端按观察名立新概念）；**绝不出现别名清单**
    if (action === 'provide_term') payload.canonical = canonical?.trim() ? canonical.trim() : null
    setSubmitting(true)
    setActionError(null)
    try {
      const response = await ontologyCandidatesApi.resolve(candidate.id, payload)
      if (action === 'request_sample') {
        // ④ 零知识资产写入、status **不变** ⇒ 候选仍在卡片里，文案不得暗示状态变化
        setNotice(
          `补样例请求已记录（第 ${response.sample_request_count ?? '—'} 次）：状态未变更` +
            `（status 仍为 ${response.status}），候选仍在待裁决、仍在卡片里；零知识资产写入。`,
        )
        message.info('补样例请求已记录：状态未变更、仍在待裁决')
      } else if (action === 'undo') {
        setNotice(
          `已撤销：status=${response.status}；removed=[${
            response.removed.join('、') || '（无别名被回收）'
          }]`,
        )
        message.success(`已撤销：status=${response.status}`)
      } else {
        setNotice(
          `裁决已提交：action=${response.action}，status=${response.status}，` +
            `canonical=${response.canonical ?? '（无）'}，` +
            `promoted_alias=${response.candidate?.promoted_alias ?? '（无）'}`,
        )
        message.success(`裁决已提交：${response.action}（status=${response.status}）`)
      }
      setActive(null)
      await load()
      onResolved?.()
    } catch (error) {
      const code = getApiErrorCode(error)
      setActionError(
        `裁决失败${code ? `（${code}）` : ''}：${getErrorMessage(error, '写入失败')}` +
          (code === 'ontology_write_disabled'
            ? '；shadow 档只读，后端零知识资产写入。'
            : ''),
      )
    } finally {
      setSubmitting(false)
    }
  }

  const renderCandidate = (candidate: OntologyCandidate) => {
    const recall = (candidate.recall_candidates || []).map(asRecord)
    const detail = details[candidate.id]
    const isEscalatedCollision = String(candidate.status) === 'escalated_collision'
    return (
      <Card
        key={candidate.id}
        size="small"
        type="inner"
        data-testid={`ontology-candidate-${candidate.id}`}
        title={
          <Space size={8} wrap>
            <Text strong>{candidate.observed_name}</Text>
            <Tag>{candidate.kind}</Tag>
            {candidate.owner_name && <Tag color="geekblue">归属：{candidate.owner_name}</Tag>}
            {/* status / basis / confidence 一律**逐字**渲染后端值 */}
            <Tag color="blue">status={candidate.status}</Tag>
            <Tag>basis={candidate.basis}</Tag>
            <Tag color="purple">confidence={String(candidate.confidence)}</Tag>
            {candidate.alias_written && <Tag color="green">alias_written=true</Tag>}
          </Space>
        }
        extra={
          <Button
            size="small"
            loading={detailLoading === candidate.id}
            onClick={() => void loadDetail(candidate)}
          >
            详情（GET /api/ontology-candidates/{'{id}'}）
          </Button>
        }
      >
        <Space direction="vertical" size={10} style={{ width: '100%' }}>
          <Descriptions size="small" column={2} bordered>
            <Descriptions.Item label="观察名（observed_name）">
              {candidate.observed_name}
            </Descriptions.Item>
            <Descriptions.Item label="归一化（normalized_name）">
              {candidate.normalized_name}
            </Descriptions.Item>
            <Descriptions.Item label="命中规范名（matched_canonical）">
              {candidate.matched_canonical ?? '—（未命中）'}
            </Descriptions.Item>
            <Descriptions.Item label="置信差（confidence_gap）">
              {candidate.confidence_gap === null ? '—（后端为 null）' : String(candidate.confidence_gap)}
            </Descriptions.Item>
            <Descriptions.Item label="推荐规范名（recommended_canonical，服务端算）">
              {candidate.recommended_canonical ?? '—（没有可用候选，服务端不编造）'}
            </Descriptions.Item>
            <Descriptions.Item label="观察 / 独立来源 / 冲突 / tombstone">
              {candidate.observation_count} / {candidate.distinct_source_count} /{' '}
              {candidate.collision_count} / {candidate.tombstone_hits}
            </Descriptions.Item>
            <Descriptions.Item label="档位（mode / shadow）">
              <Tag>{candidate.mode}</Tag>
              {candidate.shadow ? <Tag color="orange">shadow=true</Tag> : <Tag>shadow=false</Tag>}
            </Descriptions.Item>
            <Descriptions.Item label="来源（source_kind / source_ref）">
              {candidate.source_kind} · {candidate.source_ref ?? '—'}
            </Descriptions.Item>
          </Descriptions>
          <div data-testid={`ontology-artifact-${candidate.id}`}>
            <Text type="secondary" style={{ fontSize: 12 }}>
              产物（本次裁决将写入 / 已写入的别名与绑定；数据一律由服务生成，人只给结论）
            </Text>
            <Descriptions size="small" column={2} bordered>
              <Descriptions.Item label="将写入的别名（promoted_alias）">
                {candidate.promoted_alias ?? '—（尚未写出别名）'}
              </Descriptions.Item>
              <Descriptions.Item label="别名是否已落注册表（alias_written）">
                {String(candidate.alias_written)}
              </Descriptions.Item>
              <Descriptions.Item label="写入目标（matched_canonical）">
                {candidate.matched_canonical ?? '—（未命中）'}
              </Descriptions.Item>
              <Descriptions.Item label="判据 / 置信（basis / confidence）">
                {candidate.basis} · {String(candidate.confidence)}
              </Descriptions.Item>
            </Descriptions>
          </div>
          {isEscalatedCollision && (
            <Text style={{ fontSize: 12 }} data-testid={`ontology-work-item-${candidate.id}`}>
              例外收件箱身份（同一字符串）：
              <Text code>{ontologyCollisionWorkItemId(candidate.id)}</Text>
            </Text>
          )}
          <div>
            <Text type="secondary" style={{ fontSize: 12 }}>
              召回候选（recall_candidates，后端原样——"为什么不是别的"）
            </Text>
            <DictTable
              testId={`ontology-recall-${candidate.id}`}
              rows={recall}
              emptyText="没有召回候选（后端 recall_candidates 为空）"
            />
          </div>
          <div data-testid={`ontology-actions-${candidate.id}`}>
            <Text type="secondary" style={{ fontSize: 12 }}>
              动作（逐字取自后端 allowed_actions）
            </Text>
            <div>
              {candidate.allowed_actions.length ? (
                <Space size={6} wrap>
                  {candidate.allowed_actions.map((action) => (
                    <Tooltip
                      key={action}
                      title={
                        shadow
                          ? 'shadow 档只读：写端点一律 409 且零知识资产写入'
                          : `POST /api/ontology-candidates/{id}/resolution {action:"${action}"}`
                      }
                    >
                      <Button
                        size="small"
                        disabled={!canWrite}
                        onClick={() => openResolve(candidate, action)}
                      >
                        {ontologyActionLabel(action)}
                      </Button>
                    </Tooltip>
                  ))}
                </Space>
              ) : (
                <Text type="secondary">该状态没有合法动作（后端 allowed_actions 为空）</Text>
              )}
            </div>
          </div>
          {detail && (
            <Card size="small" type="inner" title={`详情（GET /api/ontology-candidates/${candidate.id} 的响应）`}>
              <Space direction="vertical" size={10} style={{ width: '100%' }}>
                <div>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    召回分量（recall_components）
                  </Text>
                  <pre style={{ margin: 0, fontSize: 12, whiteSpace: 'pre-wrap' }}>
                    {formatDetailValue(detail.recall_components)}
                  </pre>
                </div>
                <div>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    证据（evidence）
                  </Text>
                  <DictTable rows={(detail.evidence || []).map(asRecord)} emptyText="没有证据行" />
                </div>
                <div>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    裁决收据（rationale / resolution_action / resolved_at）
                  </Text>
                  <pre style={{ margin: 0, fontSize: 12, whiteSpace: 'pre-wrap' }}>
                    {formatDetailValue({
                      rationale: detail.rationale,
                      resolution_action: detail.resolution_action,
                      resolution_id: detail.resolution_id,
                      resolver_type: detail.resolver_type,
                      resolver_id: detail.resolver_id,
                      resolved_at: detail.resolved_at,
                    })}
                  </pre>
                </div>
              </Space>
            </Card>
          )}
        </Space>
      </Card>
    )
  }

  const canonicalOptions = active ? canonicalOptionsFor(active.candidate) : []

  return (
    <Card
      size="small"
      data-testid="ontology-resolution-card"
      title={title ?? '本体候选与人工裁决'}
      extra={
        <Space size={8} wrap>
          {modeBadge !== null && (
            <span data-testid="ontology-mode-badge">
              {modeBadge === 'off' ? (
                <Tag color="default">本体解析未启用（rules.parser_v2_mode=off）</Tag>
              ) : (
                <Tag color="blue">mode={modeBadge}</Tag>
              )}
            </span>
          )}
          <Button size="small" onClick={() => void load()} loading={loading}>
            刷新
          </Button>
        </Space>
      }
    >
      <Space direction="vertical" size={10} style={{ width: '100%' }}>
        {shadow && (
          <Alert
            data-testid="ontology-shadow-banner"
            type="warning"
            showIcon
            message="shadow 档只读：写端点一律 409 且零知识资产写入"
            description="列表照常渲染；本卡片已禁用全部动作（后端 `_shadow_gate` ⇒ 409 ontology_write_disabled）。"
          />
        )}
        {permissionReadOnly && (
          <Alert
            type="info"
            showIcon
            data-testid="ontology-permission-alert"
            message={
              canManage
                ? '页面传入只读：本卡片只展示，不提供动作'
                : '当前账号缺少 rules.manage：本卡片只读展示'
            }
            description="权限不在此处放宽：写操作需要 governance 同一批人的 rules.manage（后端同样按该权限校验）。"
          />
        )}
        {notice && (
          <Alert
            data-testid="ontology-notice"
            type="info"
            showIcon
            message="最近一次裁决回执"
            description={notice}
          />
        )}
        {conflictCount !== null && (
          <Alert
            data-testid="field-binding-conflict-pointer"
            type="info"
            showIcon
            message="字段绑定冲突（③）的处置入口不在本卡片"
            description={
              conflictCount === 'unavailable'
                ? `本类型的字段绑定冲突条数未取到（例外收件箱未启用或读取失败）→ ${FIELD_BINDING_POINTER_HINT}`
                : `本类型有 ${conflictCount} 条字段绑定冲突 → ${FIELD_BINDING_POINTER_HINT}`
            }
          />
        )}
        {detailError && <Alert type="error" showIcon message={detailError} />}
        {loading ? (
          <Spin />
        ) : loadError ? (
          <Alert
            data-testid="ontology-error"
            type="error"
            showIcon
            message={`加载失败（GET /api/ontology-candidates）：${
              getApiErrorCode(loadError) ?? getErrorMessage(loadError, '未知错误')
            }`}
            description="只读列表取不到时本卡片不渲染任何动作，也不抛出（页面其余部分照常）。"
            action={
              <Button size="small" onClick={() => void load()}>
                重试
              </Button>
            }
          />
        ) : items.length === 0 ? (
          <Empty image={Empty.PRESENTED_IMAGE_SIMPLE} description="无待裁决候选" />
        ) : (
          <>
            <Text type="secondary" style={{ fontSize: 12 }}>
              共 {items.length} 条候选（每 kind 一次列表请求；后端 `total` 只对单 kind 有意义，
              故此处按本卡片实际渲染条数显示）
            </Text>
            {items.map(renderCandidate)}
          </>
        )}
      </Space>

      {/* ===== 裁决弹窗：动作来自 allowed_actions；无别名/绑定输入控件 =====
          仅在有人点动作按钮时才挂载（jsdom/慢机上"永远挂着一个关闭的 Modal"会白付 rc-dialog
          的挂载成本；列表页每次渲染都要还这笔账）。 */}
      {active !== null && (
        <Modal
          open
          title={`本体裁决 · ${active.candidate.observed_name}`}
          onCancel={() => setActive(null)}
          onOk={() => void submit()}
          okText="提交裁决"
          confirmLoading={submitting}
          okButtonProps={{ disabled: !canWrite }}
          destroyOnHidden
        >
          <Space direction="vertical" size={10} style={{ width: '100%' }}>
            <Alert
              type="info"
              showIcon
              message="动作只能从后端 allowed_actions 里选（不在集合内 ⇒ 后端 422）"
              description={`该候选后端允许：${
                active.candidate.allowed_actions.length
                  ? active.candidate.allowed_actions.join('、')
                  : '（空：该状态没有合法动作）'
              }`}
            />
            <Descriptions size="small" column={1} bordered>
              <Descriptions.Item label="动作（逐字）">
                <Text code>{active.action}</Text> · {ontologyActionLabel(active.action)}
              </Descriptions.Item>
              <Descriptions.Item label="候选">
                {active.candidate.observed_name} · status={active.candidate.status}
              </Descriptions.Item>
            </Descriptions>
            {active.action === 'provide_term' && (
              <div>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  规范名（单选：recall_candidates[].canonical + 服务端 recommended_canonical；
                  不提供自由文本）
                </Text>
                <div style={{ fontSize: 12, marginBottom: 4 }}>
                  <Text type="secondary">
                    服务端推荐（recommended_canonical）：
                    {active.candidate.recommended_canonical ?? '—（没有可用候选）'}
                    （仅提示，**不预选**：推荐由服务端算，前端不自选 top1）
                  </Text>
                </div>
                <Select
                  id="ontology-canonical-select"
                  aria-label="规范名（单选）"
                  data-testid="ontology-canonical-select"
                  style={{ width: '100%' }}
                  placeholder="留空 ⇒ 后端按观察到的叫法建新概念（status=new）"
                  value={canonical}
                  onChange={(value: string | undefined) => setCanonical(value || undefined)}
                  options={canonicalOptions.map((name) => ({ value: name, label: name }))}
                />                {canonicalOptions.length === 0 && (
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    召回清单没有可用规范名 ⇒ 只能留空（后端不编造候选）
                  </Text>
                )}
              </div>
            )}
            {active.action === 'new_provisional' && (
              <Alert
                type="info"
                showIcon
                message="作为新概念 provisional"
                description="后端复用 `_ensure_registry_row` 建/复用注册行，候选停 `provisional_active`（不阻塞编译）。"
              />
            )}
            {active.action === 'request_sample' && (
              <Alert
                type="info"
                showIcon
                message="请求补样例：零知识资产写入"
                description="只在候选 rationale 里记 `sample_request` 与计数；**status 不变**，候选仍在待裁决、仍在卡片里（不会显示「已处理」）。"
              />
            )}
            {active.action === 'reject' && (
              <Alert
                type="warning"
                showIcon
                message="拒绝并保留负知识（tombstone）"
                description="后端回收已写别名（删除一律放行）并把 status 置为 `rejected_tombstone`；理由必填。"
              />
            )}
            {active.action === 'undo' && (
              <Alert
                type="info"
                showIcon
                message="撤销上一次裁决"
                description="后端删除本候选写出的别名 / 反悔 tombstone，候选回自身状态；仅在 allowed_actions 含 undo 时可达。"
              />
            )}
            <div>
              <Text type="secondary" style={{ fontSize: 12 }}>
                理由（人工结论留痕；reject 必填）
              </Text>
              <Input.TextArea
                aria-label="裁决理由"
                rows={3}
                value={reason}
                onChange={(event) => setReason(event.target.value)}
              />
            </div>
            <Paragraph type="secondary" style={{ fontSize: 12, marginBottom: 0 }}>
              请求体：`{'{action, canonical?, reason}'}` —— 别名与绑定数据由服务生成，
              本卡片**没有**别名输入控件。
            </Paragraph>
            {actionError && <Alert type="error" showIcon message={actionError} />}
          </Space>
        </Modal>
      )}
    </Card>
  )
}

/**
 * `memo`：页面级表单每敲一个字都会重渲染父组件；本卡片只在自己状态变化时重渲染
 * （props 由调用方保持身份稳定：`kinds` 用模块常量、`onResolved` 用 `useCallback`）。
 * 这不改变任何契约，只是不让"人在这页打字"变成卡片的重渲染风暴。
 */
export default memo(OntologyResolutionCard)
