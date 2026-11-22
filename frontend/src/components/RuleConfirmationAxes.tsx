/**
 * 规则四轴面板（E6.4 / Q11：**四行一卡，四个独立操作，不是向导**）。
 *
 * 为什么**不是向导**：向导会把四轴重新耦合（"下一步"隐含"上一步已完成/必须一起做"），
 * 而 E6.4 的全部意义就是**拆开**——①内容接受、②执行启停、③缺陷关闭、④waiver 各有独立
 * 通道、独立审计、独立前置条件。本组件因此：
 *
 * 1. 四行**同时**渲染，任意一行都能单独操作，没有"上一步/下一步"、没有步骤条；
 * 2. ③④ 是**只读事实 + 收件箱链接**，**零写按钮**（规则页不新增第二套关闭缺陷/授予豁免
 *    的写路径，Q10 裁决）；
 * 3. 错误一律渲染成**行内 error 态**（不抛出、不弹 toast 轰炸）：一次操作失败不影响其余三行。
 *
 * 档位分派（唯一来源 = 后端 `GET /api/rules/defect-summary` 的 `mode`，前端不自算）：
 * - `off`：本组件不渲染（调用方保证）；
 * - `shadow`：**只读**面板——只有事实 + `would_refuse[]`（"若切到 live，这一次写会被拒在哪"）；
 * - `live`：① 调 `POST /rules/{id}/accept`；② 调 `POST /rules/{id}/execution`；③④ 仍只读。
 *
 * 后端原因码（`RuleAxisRefused.as_detail().error`，**逐字**，不翻译、不改写）：
 * - 轴② 启用：`axis_write_blocked_by_open_defect` / `execution_requires_published_version` /
 *   `execution_disabled_by_published_version`；
 * - 轴① 接受内容在 `live` 档本身不会 409（它正是替代通道），404 表示规则不存在。
 */

import { useMemo, useState } from 'react'
import { Alert, Button, Card, Descriptions, Space, Tag, Tooltip, Typography } from 'antd'
import {
  CheckOutlined,
  InboxOutlined,
  PauseCircleOutlined,
  PlayCircleOutlined,
} from '@ant-design/icons'
import { getApiErrorCode, getErrorDetail, getErrorMessage, rulesApi } from '../api/client'
import type { Rule, RuleAxesMode, RuleBlockedDefect, RuleWouldRefuse } from '../types'
import {
  DEFECT_BUCKET_LABEL,
  blockingDefects,
  classifyDefects,
  isConflictDefect,
  openDefects,
  openSeverityCounts,
  resolvedDefects,
} from '../utils/defects'

const { Text } = Typography

/**
 * 轴② 三个 409 码 → **前端解释**（码本身一律原样展示；这里只解释"为什么被拒"）。
 *
 * **声明边界（不要读成"与后端码表机械同集合"）**：本清单是**逐字登记 + 人手同步**
 * —— 对应后端 `backend/app/services/rule_service.py` 里三个 `RuleAxisRefused`
 * （`axis_write_blocked_by_open_defect`、`execution_requires_published_version`、
 * `execution_disabled_by_published_version`）。前端**没有**跨仓读取后端码表的通道
 * （零依赖 + Vite fs 边界），因此守卫只能机械保证"**本清单不被悄悄改动**"：
 * 后端新增第 4 个码时，**前端不会自动变红**，需要人把新码加进来。
 */
export const EXECUTION_REFUSAL_CODES = [
  'axis_write_blocked_by_open_defect',
  'execution_requires_published_version',
  'execution_disabled_by_published_version',
] as const

export type ExecutionRefusalCode = (typeof EXECUTION_REFUSAL_CODES)[number]

export const EXECUTION_REFUSAL_HINTS: Record<ExecutionRefusalCode, string> = {
  axis_write_blocked_by_open_defect:
    '该规则有未处理的阻塞缺陷（冲突类，或 error/warning 级）。阻塞缺陷不能靠"启用"绕开：关闭须验证通过，或走带有效期的豁免（收件箱）。',
  execution_requires_published_version:
    '启用执行要求该规则属于规则集当前的 published version（投影行且版本一致）；未投影的 legacy 行一律拒绝。',
  execution_disabled_by_published_version:
    '该规则在 published version 里本身就是停用的（`RuleSetVersionItem.enabled=False`）。执行态的事实源是版本 ⇒ 要启用必须发新版本，不能手改这一行。',
}

/** ④ 的豁免事实行（**当前后端 `RuleOut` 不返回**；调用方有数据时才传，见文件末说明）。 */
export interface RuleWaiverFact {
  /** `applicability.expires_at`（live 档**必填**）。 */
  expires_at: string | null
  /** `applicability.scope`（`finding` / `finding_type` / `target` / `rule_set`）。 */
  scope: string
  /** 操作者（`FindingResolution.actor_user_id` 或 `resolver_id`）。 */
  operator: string | null
  /** 撤销指向（有值 = 该豁免已被撤销）。 */
  reverted_by?: string | null
}

export interface RuleConfirmationAxesProps {
  rule: Rule
  /** 后端 `defect-summary.mode`；调用方必须从后端读，**不自算**。 */
  mode: RuleAxesMode | string
  /** `shadow` 档：最近一次变更响应的 `would_refuse[]`（只读展示）。 */
  wouldRefuse?: RuleWouldRefuse[]
  /** `defect-summary.published_version_id`（`null` = 当前没有 published 版本）。 */
  publishedVersionId?: string | null
  /** `defect-summary.published_version_no`（仅用于展示 `v{n}`）。 */
  publishedVersionNo?: number | null
  /** 轴①/② 的写权限（`rules.manage`）；`false` ⇒ 面板只读。 */
  canManage?: boolean
  /** ③④ 的唯一出口：收件箱（本组件**没有**授予豁免/关闭缺陷的写按钮）。 */
  onOpenInbox?: () => void
  /** 操作成功后刷新上游数据（规则列表 / defect-summary）。 */
  onChanged?: () => void | Promise<void>
  /** ④ 的豁免事实（后端暂未提供读面 ⇒ 缺省时如实说明，不编造）。 */
  waivers?: RuleWaiverFact[]
}

/** 从 `provenance` 读投影身份（E2.7 的登记契约键；读不到 ⇒ 未投影）。 */
export function projectionFacts(rule: Rule): {
  projected: boolean
  versionId: string | null
  versionNo: number | null
} {
  const provenance = (rule.provenance || {}) as Record<string, unknown>
  const sourceType = String(provenance.source_type ?? '')
  const projected = sourceType === 'rule_set_version'
  const versionId = provenance.source_version_id ? String(provenance.source_version_id) : null
  const rawNo = provenance.source_version_no
  const versionNo = typeof rawNo === 'number' ? rawNo : null
  return { projected, versionId, versionNo }
}

interface AxisRefusal {
  code: string
  message: string
  blocked: RuleBlockedDefect[]
}

function refusalOf(error: unknown): AxisRefusal {
  const code = getApiErrorCode(error) || '（后端未返回机读码）'
  const detail = getErrorDetail(error)
  const details =
    detail && typeof detail === 'object'
      ? ((detail as { details?: unknown }).details as { blocked?: unknown } | undefined)
      : undefined
  const blocked = Array.isArray(details?.blocked) ? (details?.blocked as RuleBlockedDefect[]) : []
  return { code, message: getErrorMessage(error, '请求失败'), blocked }
}

export default function RuleConfirmationAxes({
  rule,
  mode,
  wouldRefuse,
  publishedVersionId = null,
  publishedVersionNo = null,
  canManage = true,
  onOpenInbox,
  onChanged,
  waivers,
}: RuleConfirmationAxesProps) {
  const readOnly = mode !== 'live' || !canManage
  const [accepting, setAccepting] = useState(false)
  const [executing, setExecuting] = useState(false)
  const [acceptError, setAcceptError] = useState<AxisRefusal | null>(null)
  const [executionError, setExecutionError] = useState<AxisRefusal | null>(null)
  const [acceptNote, setAcceptNote] = useState<string | null>(null)
  const [executionNote, setExecutionNote] = useState<string | null>(null)

  const projection = useMemo(() => projectionFacts(rule), [rule])
  const bucket = useMemo(() => classifyDefects(rule.defects), [rule.defects])
  const blocking = useMemo(() => blockingDefects(rule.defects), [rule.defects])
  const counts = useMemo(() => openSeverityCounts(rule.defects), [rule.defects])
  const conflictCount = useMemo(
    () => openDefects(rule.defects).filter(isConflictDefect).length,
    [rule.defects],
  )
  const handled = useMemo(() => resolvedDefects(rule.defects).length, [rule.defects])

  /**
   * 轴② 的**只读预测**（按钮是否可点 + Tooltip 里的后端原因码原文）。
   *
   * 只预测**本地事实可判定**的两条；`execution_disabled_by_published_version` 需要
   * `RuleSetVersionItem.enabled`，`RuleOut` 里没有 ⇒ **不预测**，交给后端 409 如实返回
   * （宁可不拦，也不要"前端猜错 ⇒ 按钮死掉"）。
   */
  const executionRefusals = useMemo(() => {
    const refusals: Array<{ code: ExecutionRefusalCode; why: string }> = []
    if (blocking.length > 0) {
      refusals.push({
        code: 'axis_write_blocked_by_open_defect',
        why: `本行有 ${blocking.length} 条未处理的阻塞缺陷（冲突类 / error / warning）。`,
      })
    }
    if (!projection.projected) {
      refusals.push({
        code: 'execution_requires_published_version',
        why: '本行是未投影的 legacy 行（`provenance.source_type != "rule_set_version"`）。',
      })
    } else if (!publishedVersionId || projection.versionId !== publishedVersionId) {
      refusals.push({
        code: 'execution_requires_published_version',
        why: publishedVersionId
          ? `本行投影自 v${projection.versionNo ?? '?'}（${projection.versionId ?? '未知'}），不是当前 published 版本。`
          : '当前规则集没有 published 版本（`published_version_id=null`）。',
      })
    }
    return refusals
  }, [blocking.length, projection, publishedVersionId])

  const accept = async () => {
    setAccepting(true)
    setAcceptError(null)
    setAcceptNote(null)
    try {
      const response = await rulesApi.acceptContent(rule.id)
      setAcceptNote(
        response.changed
          ? `已接受内容（status=${response.status}）；执行与缺陷两轴未改动`
          : `内容此前已接受（changed=false，confirmed_at/confirmed_by 保持原值）；执行与缺陷两轴未改动`,
      )
      await onChanged?.()
    } catch (error) {
      setAcceptError(refusalOf(error))
    } finally {
      setAccepting(false)
    }
  }

  const setExecution = async (enabled: boolean) => {
    setExecuting(true)
    setExecutionError(null)
    setExecutionNote(null)
    try {
      const response = await rulesApi.setExecution(rule.id, enabled)
      setExecutionNote(
        `${enabled ? '已启用执行' : '已停用执行'}（mode=${response.mode}；reason=${response.reason}；changed=${String(response.changed)}）`,
      )
      await onChanged?.()
    } catch (error) {
      setExecutionError(refusalOf(error))
    } finally {
      setExecuting(false)
    }
  }

  const refusalTooltip = executionRefusals.length ? (
    <div>
      {executionRefusals.map((item) => (
        <div key={item.code} style={{ marginBottom: 4 }}>
          <Text code>{item.code}</Text>
          <div style={{ fontSize: 12 }}>{item.why}</div>
          <div style={{ fontSize: 12 }}>{EXECUTION_REFUSAL_HINTS[item.code]}</div>
        </div>
      ))}
    </div>
  ) : null

  return (
    <Card
      size="small"
      data-testid="rule-confirmation-axes"
      title={
        <Space size={8} wrap>
          <span>规则四轴</span>
          <Tag>{rule.rule_code}</Tag>
          <Tag color={mode === 'live' ? 'green' : mode === 'shadow' ? 'gold' : 'default'}>
            mode={mode}
          </Tag>
          {readOnly && <Tag color="gold">只读（{mode === 'shadow' ? 'shadow 档' : '无写权限或非 live 档'}）</Tag>}
        </Space>
      }
    >
      <Text type="secondary" style={{ fontSize: 12, display: 'block', marginBottom: 8 }}>
        四个通道**各自独立**：一次只动一轴，各有独立审计与前置条件（**不是向导**，没有先后顺序）。
      </Text>

      {readOnly && mode === 'shadow' && (
        <Alert
          type="warning"
          showIcon
          data-testid="axes-shadow-readonly"
          style={{ marginBottom: 8 }}
          message="shadow 档：本面板只读，写入仍走旧链路（与 off 逐字节一致）"
          description={
            wouldRefuse && wouldRefuse.length > 0 ? (
              <div>
                <div>若切到 live，最近一次写会被拒绝在：</div>
                {wouldRefuse.map((entry, index) => (
                  <div key={`${entry.code}-${index}`} data-testid="axes-would-refuse">
                    <Text code>{entry.code}</Text>
                    <span>{`（keys=${entry.keys.join(',')}）`}</span>
                    {entry.blocked.map((item, i) => (
                      <div key={`${item.rule_code || 'r'}-${i}`} style={{ fontSize: 12 }}>
                        {`${item.type}/${item.severity}：${item.description}`}
                      </div>
                    ))}
                  </div>
                ))}
              </div>
            ) : (
              '最近一次写没有被拒绝的轴键（would_refuse 为空）。'
            )
          }
        />
      )}

      <Space direction="vertical" size={10} style={{ width: '100%' }}>
        {/* ===== 轴① 内容接受 ===== */}
        <div data-testid="axis-content">
          <Space size={8} wrap>
            <Tag color="blue">① 内容</Tag>
            {rule.status === 'confirmed' ? (
              <Tag color="green">已确认</Tag>
            ) : (
              <Tag color="orange">待确认</Tag>
            )}
            <Button
              size="small"
              type="primary"
              icon={<CheckOutlined />}
              loading={accepting}
              disabled={readOnly || rule.status === 'confirmed'}
              onClick={() => void accept()}
            >
              {rule.status === 'confirmed' ? '已接受' : '接受内容'}
            </Button>
            <Text type="secondary" style={{ fontSize: 12 }}>
              只写 status/confirmed_*（幂等）；**不碰**执行与缺陷
            </Text>
          </Space>
          {acceptNote && (
            <Alert type="success" showIcon style={{ marginTop: 6 }} message={acceptNote} />
          )}
          {acceptError && (
            <Alert
              type="error"
              showIcon
              data-testid="axis-content-error"
              style={{ marginTop: 6 }}
              message={`轴① 接受内容失败（后端 ${acceptError.code}）：${acceptError.message}`}
            />
          )}
        </div>

        {/* ===== 轴② 执行启停 ===== */}
        <div data-testid="axis-execution">
          <Space size={8} wrap>
            <Tag color="blue">② 执行</Tag>
            {rule.enabled ? <Tag color="green">已启用</Tag> : <Tag color="default">已停用</Tag>}
            {projection.projected ? (
              <Tooltip title={`provenance.source_version_id=${projection.versionId ?? '—'}`}>
                <Tag color="geekblue">
                  {projection.versionNo != null
                    ? `所属版本 v${projection.versionNo}`
                    : `所属版本 ${projection.versionId?.slice(0, 8) ?? '未知'}`}
                </Tag>
              </Tooltip>
            ) : (
              <Tooltip title="provenance.source_type != 'rule_set_version'：这是 legacy 导入/回填写的行，不属于任何版本">
                <Tag>未投影（legacy 行）</Tag>
              </Tooltip>
            )}
            <Text type="secondary" style={{ fontSize: 12 }}>
              当前 published：{publishedVersionId ? `v${publishedVersionNo ?? '?'}` : '（无）'}
            </Text>
            {rule.enabled ? (
              <Tooltip title="停用执行**恒放行**（安全方向；不需要任何前置条件）">
                <Button
                  size="small"
                  icon={<PauseCircleOutlined />}
                  loading={executing}
                  disabled={readOnly}
                  onClick={() => void setExecution(false)}
                >
                  停用执行
                </Button>
              </Tooltip>
            ) : (
              <Tooltip title={refusalTooltip}>
                {/* antd：disabled 的 Button 不派发鼠标事件 ⇒ 必须用 span 兜住 hover 目标，
                    否则"禁用时 Tooltip 给后端原因码原文"在真实浏览器里根本弹不出来。 */}
                <span style={{ display: 'inline-block' }}>
                  <Button
                    size="small"
                    type="primary"
                    icon={<PlayCircleOutlined />}
                    loading={executing}
                    disabled={readOnly || executionRefusals.length > 0}
                    onClick={() => void setExecution(true)}
                  >
                    启用执行
                  </Button>
                </span>
              </Tooltip>
            )}
          </Space>
          {!rule.enabled && executionRefusals.length > 0 && (
            <div data-testid="axis-execution-refusal-tooltip" style={{ marginTop: 4 }}>
              <Text type="secondary" style={{ fontSize: 12 }}>
                启用被拒的**后端原因码**（逐字）：
              </Text>
              {executionRefusals.map((item) => (
                <div key={item.code} style={{ fontSize: 12 }}>
                  <Text code>{item.code}</Text>
                  <span>{` —— ${item.why}`}</span>
                </div>
              ))}
            </div>
          )}
          {executionNote && (
            <Alert type="success" showIcon style={{ marginTop: 6 }} message={executionNote} />
          )}
          {executionError && (
            <Alert
              type="error"
              showIcon
              data-testid="axis-execution-error"
              style={{ marginTop: 6 }}
              message={`轴② 执行态未改动（后端 ${executionError.code}）`}
              description={
                <div>
                  <div data-testid="axis-execution-error-message">{executionError.message}</div>
                  {executionError.code in EXECUTION_REFUSAL_HINTS && (
                    <div style={{ fontSize: 12 }}>
                      {EXECUTION_REFUSAL_HINTS[executionError.code as ExecutionRefusalCode]}
                    </div>
                  )}
                  {executionError.blocked.map((item, index) => (
                    <div key={`${item.rule_code || 'r'}-${index}`} style={{ fontSize: 12 }}>
                      {`blocked[]：${item.type}/${item.severity}：${item.description}`}
                    </div>
                  ))}
                </div>
              }
            />
          )}
        </div>

        {/* ===== 轴③ 缺陷（只读事实 + 收件箱链接；**零写按钮**） ===== */}
        <div data-testid="axis-defects">
          <Space size={8} wrap>
            <Tag color="blue">③ 缺陷</Tag>
            <Tag color={bucket === 'healthy' ? 'green' : bucket === 'info' ? 'blue' : 'red'}>
              归桶：{DEFECT_BUCKET_LABEL[bucket]}
            </Tag>
            <Text style={{ fontSize: 12 }}>
              {`未处理：冲突 ${conflictCount} / 错误 ${counts.error} / 警告 ${counts.warning} / 提示 ${counts.info}`}
            </Text>
            {blocking.length > 0 && <Tag color="red">阻塞 {blocking.length}</Tag>}
            {handled > 0 && <Tag>已处理 {handled}</Tag>}
          </Space>
          <div style={{ marginTop: 4 }}>
            <Text type="secondary" style={{ fontSize: 12 }}>
              缺陷关闭须**验证通过**（`RuleFinding.status='verified_resolved'` 且存在
              `FindingResolution.validation_status='passed'` 的处置行）；普通确认**不会**关闭缺陷，
              本页也**不提供**关闭按钮 —— 唯一人类出口是收件箱的**带有效期风险豁免**。
            </Text>
          </div>
          <Button size="small" icon={<InboxOutlined />} onClick={onOpenInbox} disabled={!onOpenInbox}>
            去收件箱处置缺陷
          </Button>
        </div>

        {/* ===== 轴④ waiver（只读事实 + 收件箱链接；**零写按钮**） ===== */}
        <div data-testid="axis-waiver">
          <Space size={8} wrap>
            <Tag color="blue">④ waiver</Tag>
            {waivers && waivers.length > 0 ? (
              <Tag color="gold">生效/历史豁免 {waivers.length} 条</Tag>
            ) : (
              <Tag>豁免事实：—</Tag>
            )}
          </Space>
          {waivers && waivers.length > 0 ? (
            <Descriptions size="small" column={1} style={{ marginTop: 4 }}>
              {waivers.map((waiver, index) => (
                <Descriptions.Item
                  key={`${waiver.scope}-${index}`}
                  label={`#${index + 1}`}
                >
                  <Space size={8} wrap>
                    <span>{`scope=${waiver.scope}`}</span>
                    <span>{`expires_at=${waiver.expires_at ?? '—（无期限）'}`}</span>
                    <span>{`操作者=${waiver.operator ?? '—（后端未返回）'}`}</span>
                    {waiver.reverted_by && <Tag color="default">已被撤销</Tag>}
                  </Space>
                </Descriptions.Item>
              ))}
            </Descriptions>
          ) : (
            <div style={{ marginTop: 4 }}>
              <Text type="secondary" style={{ fontSize: 12 }} data-testid="axis-waiver-no-source">
                本行**没有**可展示的豁免事实：`RuleOut` 不返回 waiver 字段，且 legacy
                `rules.defects` 与 Finding 世界的 `FindingResolution.action='waive'` 不是同一张表
                —— 本页**不编造**、也**不提供**授予/撤销入口。
              </Text>
            </div>
          )}
          <div style={{ marginTop: 4 }}>
            <Text type="secondary" style={{ fontSize: 12 }}>
              豁免四要素：理由 / 范围 / 操作者 / **有效期**；`live` 档 `expires_at` 必填
              （缺失 ⇒ 后端 409 `waiver_requires_expiry`）。唯一写入口是收件箱 `action='waive'`。
            </Text>
          </div>
          <Button size="small" icon={<InboxOutlined />} onClick={onOpenInbox} disabled={!onOpenInbox}>
            去收件箱授予/撤销豁免
          </Button>
        </div>
      </Space>
    </Card>
  )
}
