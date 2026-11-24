import { useCallback, useEffect, useMemo, useState } from 'react'
import {
  Alert,
  Badge,
  Button,
  Card,
  Checkbox,
  Collapse,
  DatePicker,
  Descriptions,
  Divider,
  Drawer,
  Empty,
  Input,
  List,
  Modal,
  Radio,
  Select,
  Space,
  Spin,
  Table,
  Tag,
  Tooltip,
  Typography,
  message,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'
import {
  ExclamationCircleOutlined,
  InfoCircleOutlined,
  ReloadOutlined,
  SafetyCertificateOutlined,
  WarningOutlined,
} from '@ant-design/icons'
import {
  exceptionsApi,
  getApiErrorCode,
  getApiErrorStatus,
  getErrorDetail,
  getErrorMessage,
  ontologyCandidatesApi,
  rulesApi,
} from '../api/client'
import type {
  ExceptionAuditHistoryResponse,
  ExceptionCluster,
  ExceptionRevalidateResponse,
  ExceptionResolveResponse,
  ExceptionSourceReport,
  ExceptionWorkItem,
} from '../types'
import { useAuth } from '../auth/AuthContext'
import PageHeader from '../components/PageHeader'
import RuleFindingDiff, { formatDetailValue } from '../components/RuleFindingDiff'
import dayjs, { type Dayjs } from 'dayjs'

/**
 * `waive`（风险豁免）的适用范围候选（E6.4 / Q7）。
 *
 * **逐字对齐后端派发代码**（`exception_inbox_service._dispatch_rule_finding`）：
 * 只有 `rule_set` 会被显式写进 `applicability.scope`，其余一律落回 `finding`
 * ⇒ 本页**只提供这两个选项**（列 `finding_type`/`target` 会是假选项：后端静默降级）。
 */
export const WAIVE_SCOPE_OPTIONS = [
  { value: 'finding', label: 'finding（仅本条 Finding；后端默认）' },
  { value: 'rule_set', label: 'rule_set（整个规则集；宽豁免，必须有到期时间）' },
] as const

/** `waive` 子表单只在**后端真的消费** `scope`/`expires_at` 的来源上出现（rule_finding）。 */
export const WAIVE_PAYLOAD_SOURCE = 'rule_finding'

/**
 * `expires_at` 在 `live` 档缺失时的可读理由（把后端事实一起说清，不发明口径）。
 *
 * 后端事实：`rule_lifecycle_service._validate_waiver`（`:2380`）**只在 `mode == "live"`**
 * 时要求 `applicability.expires_at`；`off`/`shadow` 档口径不变（既有调用逐字节不变）。
 */
export const WAIVE_EXPIRY_REQUIRED_REASON =
  'live 档（rules.lifecycle_v2_mode=live）后端对**所有** scope 的豁免都要求到期时间（expires_at），' +
  '缺失 ⇒ 409 waiver_requires_expiry；请选一个未来的时间点。'

/**
 * **读不到档位**时的可读理由：`live` 才要求有效期，读不到就不能假设是 off（那会漏拦），
 * 也不能假装知道 —— 从严并在文案里说清"为什么从严"（**不许静默收紧**）。
 */
export const WAIVE_EXPIRY_UNKNOWN_MODE_REASON =
  '读不到本规则集的档位（`rules.lifecycle_v2_mode`，取档失败或该 Finding 未带 rule_set_id）' +
  '⇒ 从严处理：一律要求到期时间。live 档缺失 expires_at 会被后端 409 waiver_requires_expiry，' +
  '读不到档位时无法排除 live，故本页不放松。'

/** `expires_at` 填了但已过期（任何档位都不覆盖）时的可读理由。 */
export const WAIVE_EXPIRY_PAST_REASON =
  '到期时间必须晚于当前时间：已过期的豁免不覆盖任何 Finding（后端 `waiver_covers_finding` 判 `expired`、' +
  '发布门按 `waiver_expired` 复核）⇒ 等于没授。'

/** **档位读取中**时的可读理由（瞬时状态；同样从严，但不说"读失败"——那是假话）。 */
export const WAIVE_EXPIRY_LOADING_REASON =
  '正在读取本规则集的档位（`rules.lifecycle_v2_mode`）…；在读到之前无法排除 live，' +
  '故此刻提交一律要求到期时间（读到 off/shadow 后可选）。'

/** `scope='rule_set'` 的宽豁免在**所有档位**都要求有效期（后端 D14 校验，与档位无关）。 */
export const WAIVE_EXPIRY_RULE_SET_REASON =
  'scope=rule_set 是宽豁免：后端 `ApplicabilitySpec`（D14）在**所有档位**都要求 expires_at —— ' +
  '整规则集的豁免不允许无期限（`rule_lifecycle_service.waiver_covers_finding` 对 rule_set 兜底 missing_expiry）。'

/** 该 work item 的规则集 id（`source_ref.rule_set_id`；取不到 ⇒ null，不猜）。 */
export function waiveRuleSetId(item: ExceptionWorkItem | null): string | null {
  if (!item) return null
  const ref = (item.source_ref || {}) as Record<string, unknown>
  const value = ref.rule_set_id
  return value === undefined || value === null || String(value) === '' ? null : String(value)
}

const { Text, Paragraph } = Typography

/** 需求 ④ 的六个动作 + E6.3 新增三个 → 中文（**只用于展示**；可选动作一律来自 `allowed_actions`）。 */
const ACTION_LABELS: Record<string, string> = {
  accept_auto_fix: '采纳自动修复',
  manual_ast_patch: '人工改判（补丁）',
  edit_source: '编辑原文',
  provide_term: '提供术语解释 / 选定规范字段',
  waive: '风险豁免',
  reject: '拒绝',
  // E6.3 C5：③ 的 provide_term 与 undo、以及本体面的新动作（逐字映射，不新增判据）
  new_provisional: '作为新概念（provisional）',
  request_sample: '请求补样例',
  undo: '撤销上次裁决',
}

/**
 * ⑧ 的**注记**（E6.2 引入的"语义拉伸"注记在 **E7.4 订正**；双向测试钉住）。
 *
 * **E7.4 之前**，⑧ 没有原始生产者，投影出来的是
 * `ontology_candidates.rationale.alias_write_skipped` 的**最近似事实** —— 所以旧注记
 * 必须警告"这不是知识晋升失败"。**E7.4 起 ⑧ 有了真生产者**（后端读者 =
 * `correction_knowledge WHERE status='ineffective'` ∪ `knowledge_promotion_failure` 失败指标；
 * 条目身份 `wi1:knowledge_promotion_failure:knowledge|<id>`；动作闭集 `('retire',)`）：
 *
 * - **有真生产者时本注记必须消失**（否则是在说谎：把真生产者说成"最近似事实"）；
 * - **无生产者时仍逐字出现**（组件按 `sources[]` 报的 `status`/`producer` 分流）。
 *
 * ⚠️ 后端在"本档零条目"时**仍**报 `no_producer`（Q6 口径不变），因此**不能**用
 * `no_producer` 判定"语义拉伸"——判据是"**有没有 `knowledge|<id>` 形状的条目**"
 * （见 {@link hasRealKnowledgeProducer}）。这是这次订正的关键：旧判据把
 * "本档没产出"误当成"生产者不存在"。
 */
export const KNOWLEDGE_PROMOTION_SEMANTIC_STRETCH =
  '该源 0 条目 + `no_producer`；显示的是 `ontology_candidates.rationale.alias_write_skipped` 的**最近似事实**（语义拉伸），不是知识晋升失败的原始生产者'

/** E7.4 起 ⑧ 的真实条目身份前缀（后端 `KNOWLEDGE_SUBJECT_PREFIX`，逐字）。 */
export const KNOWLEDGE_SUBJECT_PREFIX = 'knowledge|'

/**
 * ⑧ 是否由**真生产者**产出（判据：本批条目里有 `knowledge|<id>` 形状的身份）。
 *
 * **不用** `sources[].status`：后端为了不改变既有渲染口径，在"本档零条目"时仍报
 * `no_producer`（它说的是"没有产出条目"，不是"生产者不存在"）。
 */
export function hasRealKnowledgeProducer(
  source: string,
  items: Array<{ source: string; subject_token: string }>,
): boolean {
  return items.some(
    (item) => item.source === source && item.subject_token.startsWith(KNOWLEDGE_SUBJECT_PREFIX),
  )
}

const REVIEW_SOURCES = [
  'review_evidence_gap',
  'review_manual_review',
  'review_judge_challenged',
]

const ALL_SOURCES = [
  'rule_finding',
  'ontology_collision',
  'field_binding_conflict',
  'evidence_conflict',
  'review_evidence_gap',
  'review_manual_review',
  'review_judge_challenged',
  'knowledge_promotion_failure',
]

/** `bulk_blockers[]` 的**七个固定串** → 中文解释（后端闭集；前端不新增判据）。 */
const BULK_BLOCKER_LABELS: Record<string, string> = {
  source_write_channel_pending: '来源写通道尚未建立（归 E6.3 / E7.2-E7.3）',
  cluster_size_lt_2: '簇内不足 2 条',
  recommended_action_mismatch: '簇内推荐动作不一致',
  risk_level_mismatch: '簇内风险等级不一致',
  no_common_action: '簇内没有共同允许动作',
  recommended_action_not_allowed: '推荐动作不在允许动作集合内',
  row_bulkable_false: '该行被源数据标记为不可批量',
}

const SOURCE_STATUS_LABELS: Record<string, string> = {
  ok: '有条目',
  empty: '空集（读了，确实没有）',
  unavailable: '读失败（该源降级）',
  no_producer: '生产者不存在（0 不代表没问题）',
}

interface Filters {
  source?: string
  blocking: 'all' | 'yes' | 'no'
}

const DEFAULT_FILTERS: Filters = { blocking: 'all' }

interface ReceiptRecord {
  /** 处置前的条目快照（用于撤销判据与展示）。 */
  item: ExceptionWorkItem
  response: ExceptionResolveResponse
}

interface RevalidateRecord {
  httpStatus: number
  data: ExceptionRevalidateResponse
}

/**
 * 自动重验分档（Q6）：③⑧ 不调用；① 只走 `deterministic`；
 * ② 先 `deterministic`（无 run ⇒ 必然 409）再降级 `projection`；④ 与 ⑤⑥⑦ 走 `projection`。
 */
function revalidatePlan(
  source: string,
): { mode: 'deterministic' | 'projection'; fallback?: 'projection' } | null {
  if (source === 'rule_finding') return { mode: 'deterministic' }
  if (source === 'ontology_collision') return { mode: 'deterministic', fallback: 'projection' }
  if (source === 'evidence_conflict') return { mode: 'projection' }
  if (REVIEW_SOURCES.includes(source)) return { mode: 'projection' }
  return null
}

/** 后端无 `response_model` ⇒ 缺失字段显示"—（后端未返回）"，**不拿 false 充数**。 */
function rawField(value: unknown): string {
  return value === undefined || value === null ? '—（后端未返回）' : String(value)
}

/**
 * ③ 的冲突字段清单（`source_ref.rule_fields`，后端投影的**冲突字段**选择器来源）。
 *
 * 取不到就**不提供选项**（`rule_field` 缺省 + `canonical` 缺省 ⇒ 后端 422），
 * 绝不为"让弹窗看起来完整"而编造字段名。
 */
function fieldBindingRuleFields(item: ExceptionWorkItem): string[] {
  const ref = (item.source_ref || {}) as Record<string, unknown>
  const raw = ref.rule_fields
  const fields = Array.isArray(raw) ? raw.map((value) => String(value)).filter(Boolean) : []
  if (fields.length) return fields
  return (item.candidates || [])
    .map((row) => String((row as Record<string, unknown>).rule_field ?? ''))
    .filter(Boolean)
}

/** ③ 无主键 ⇒ 必须回传 `source_ref.source_ref_digest`（服务端重算比对）。 */
function fieldBindingDigest(item: ExceptionWorkItem): string {
  return String(((item.source_ref || {}) as Record<string, unknown>).source_ref_digest ?? '').trim()
}

/**
 * ③ 的**适用范围**候选：**只读后端投影** `source_ref.allowed_scopes`（E6.3 C2 闭集）。
 *
 * 前端不写死 `doc_type`——闭集由 `field_binding_service.BINDING_SCOPES` 决定并经投影带上来；
 * 投影缺失（老后端/异常载荷）才回退成 `['doc_type']`（引擎唯一读取的粒度）。
 */
function fieldBindingAllowedScopes(item: ExceptionWorkItem): string[] {
  const ref = (item.source_ref || {}) as Record<string, unknown>
  const raw = ref.allowed_scopes
  const scopes = Array.isArray(raw) ? raw.map((value) => String(value)).filter(Boolean) : []
  return scopes.length ? scopes : ['doc_type']
}

/** 适用范围选项文案：`doc_type` 有白话解释，其余**原样**（不替后端编语义）。 */
function scopeOptionLabel(scope: string): string {
  if (scope === 'doc_type') return 'doc_type（本类型全部规则共用；引擎唯一读取的粒度）'
  return `${scope}（后端投影的适用范围）`
}

function rawBool(value: unknown): string {
  return typeof value === 'boolean' ? String(value) : '—（后端未返回）'
}

/**
 * `passed === false` 的横幅文案：**逐字段**读 `reopened` / `candidate_demoted` / `reopen_skipped`。
 *
 * 后端确实会产出多种组合（例如 `validation_status="not_applicable"` 时**没有** pending
 * Resolution ⇒ `reopened` / `candidate_demoted` 根本不在响应里；`undo_resolution` 又可能
 * `reopened=True` 而 `candidate_demoted=False`）⇒ 绝不用一句话覆盖三种情况。
 */
export function describeValidationFailure(data: ExceptionRevalidateResponse | undefined | null): {
  message: string
  reopen: string
  demote: string
} {
  const value = data ?? {}
  let reopen: string
  if (value.reopen_skipped === 'finding_not_closed') {
    reopen = '未打回（reopen_skipped=finding_not_closed：Finding 当时不在终态，后端未执行 reopen）'
  } else if (value.reopened === true) {
    reopen = 'Finding 已回到 open'
  } else if (value.reopened === false) {
    reopen = '未打回（后端返回 reopened=false）'
  } else if (value.reopen_skipped) {
    reopen = `未打回（reopen_skipped=${value.reopen_skipped}）`
  } else {
    reopen = `打回情况未返回（validation_status=${rawField(value.validation_status)}；后端无 response_model ⇒ 该字段可能缺失）`
  }
  let demote: string
  if (value.candidate_demoted === true) {
    demote = '候选已降级'
  } else if (value.candidate_demoted === false) {
    demote = '候选未降级（该候选当时未 accepted，无需退回）'
  } else {
    demote = '候选是否降级未返回'
  }
  return { message: '验证失败：未进入 accepted', reopen, demote }
}

/** 整簇处置被拒时的 `detail.details` 解析（`InboxError.as_detail()` = {error, message, details}）。 */
export function bulkFailureDetails(error: unknown): {
  items: Array<Record<string, unknown>>
  atomic: unknown
  committed: unknown
} {
  const detail = getErrorDetail(error)
  const payload = detail && typeof detail === 'object' ? (detail as Record<string, unknown>) : {}
  const details =
    payload.details && typeof payload.details === 'object'
      ? (payload.details as Record<string, unknown>)
      : payload
  return {
    items: Array.isArray(details.items) ? (details.items as Array<Record<string, unknown>>) : [],
    atomic: details.atomic,
    committed: details.committed_before_failure,
  }
}

/**
 * `off` 档 503 的机读原因（E6.3 C3）逐字码 → **人话注解 + 去哪儿处理**。
 *
 * ⚠️ 两条边界（改这里必须守住）：
 * 1. **只解释，不判定**：本表不决定任何开关行为，也不决定"能不能开"；真正的行为
 *    一律由后端 `settings_service._resolve_flag`（P1–P8）裁决，码本身**逐字展示**。
 * 2. **未知码不许猜**：不在表里的 reason（后端将来新增）只显示原码 + 一句"未识别"，
 *    **绝不**回退成"大概是没开"。
 *
 * 码的取值域来自 `backend/app/services/settings_service.py` 的 `REASON_*` 常量。
 */
const OFF_REASON_NOTES: Record<string, { note: string; advice: string }> = {
  MODE_OFF: {
    note: '该开关声明的值就是 off（默认值）——新链路整档未启用。',
    advice: '需要租户管理员到「系统设置 → 运行设置 → 实验开关」把「统一例外收件箱」改成 shadow（影子，只读预读）或更高档位，改完回本页点「重试」。',
  },
  KILL_SWITCH: {
    note: '全链路 Kill Switch 打开：十个实验开关一律解析为 off（最高优先级，压过白名单与放量）。',
    advice: '到「系统设置 → 运行设置」关闭 pipeline.kill_switch 后回本页点「重试」。',
  },
  FLAGS_INVALID_MODE_VALUE: {
    note: '该开关的值不是合法档位（off/shadow/canary/on），后端按 off 处理。',
    advice: '到「系统设置 → 运行设置 → 实验开关」重设该开关的值。',
  },
  SCOPE_MISS_TENANT: {
    note: '本租户不在 pipeline.tenant_allowlist 内 ⇒ 该开关对本租户一律 off。',
    advice: '到「系统设置 → 运行设置」把本租户加入租户白名单，或清空白名单。',
  },
  SCOPE_MISS_RULE_SET: {
    note: '本规则集不在该开关的规则集白名单内 ⇒ 本规则集一律 off。',
    advice: '调整该开关的「规则集白名单」，或清空它。',
  },
  SCOPE_MISS_RULE_SET_NULL: {
    note: '该开关声明了非空规则集白名单，而本页请求不带 rule_set_id（收件箱是租户级视图）⇒ 一律按「名单外」处理、恒为 off。',
    advice: '这是配置把它挡在门外，不是开关没开：请清空该开关的规则集白名单（或改走租户白名单）。',
  },
  CANARY_MISS: {
    note: 'canary（放量）档本次抽样未命中 ⇒ 本次为 off。',
    advice: '改用 shadow/on，或调高 pipeline.canary_percent；本页点「重试」不会改变抽样结果。',
  },
  DB_ERROR: {
    note: '读取运行参数失败，后端 fail-closed 按 off 处理（不抛错、不静默放行）。',
    advice: '查后端日志与数据库连接；本页重试无效时请让运维介入。',
  },
  NO_DB: {
    note: '后端没有可用的数据库会话，按全 off 处理。',
    advice: '查后端启动状态与数据库连接。',
  },
}

/** 503 的 `detail.reason` 原样值（后端未返回 / 非字符串 ⇒ `null`）。 */
export function offReasonOf(error: unknown): string | null {
  const detail = getErrorDetail(error)
  if (!detail || typeof detail !== 'object') return null
  const reason = (detail as { reason?: unknown }).reason
  return typeof reason === 'string' && reason ? reason : null
}

/**
 * `off` 档横幅的三段文案：`reason` **逐字**、注解、去哪儿处理。
 *
 * 后端没给 `reason` 时（旧版本后端 / 非闸门类 503）**如实说"未返回"**，
 * 不再让用户去猜"两种可能原因"。
 */
export function describeOffReason(reason: string | null): {
  raw: string
  note: string
  advice: string
} {
  if (!reason) {
    return {
      raw: '—（后端未返回 reason）',
      note: '本次 503 没带机读原因，无法从响应判断是哪一档把它压成 off。',
      advice: '请本人（或运维）按后端日志确认；若后端较旧，请升级后再看 reason。',
    }
  }
  const known = OFF_REASON_NOTES[reason]
  if (!known) {
    return {
      raw: reason,
      note: '未识别的 reason 码（后端新增了本页尚未注解的档位）——原样展示，不做推测。',
      advice: '请按上面的原码查后端 settings_service 的档位解析说明。',
    }
  }
  return { raw: reason, note: known.note, advice: known.advice }
}

export default function ExceptionInboxPage() {
  const { hasPermission } = useAuth()
  const canManage = hasPermission('rules.manage')

  const [items, setItems] = useState<ExceptionWorkItem[]>([])
  const [clusters, setClusters] = useState<ExceptionCluster[]>([])
  const [sources, setSources] = useState<ExceptionSourceReport[]>([])
  const [notes, setNotes] = useState<string[]>([])
  const [truncatedSources, setTruncatedSources] = useState<string[]>([])
  const [countsExact, setCountsExact] = useState(false)
  const [totalProjected, setTotalProjected] = useState(0)
  const [mode, setMode] = useState<string>('on')
  const [shadow, setShadow] = useState(false)
  const [nextCursor, setNextCursor] = useState<string | null>(null)

  const [loading, setLoading] = useState(false)
  const [offMessage, setOffMessage] = useState<string | null>(null)
  // E6.3 C3 的 `detail.reason`（机读档位原因）——**逐字展示**，前端不猜。
  const [offReason, setOffReason] = useState<string | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [filters, setFilters] = useState<Filters>(DEFAULT_FILTERS)

  const [receipts, setReceipts] = useState<Record<string, ReceiptRecord>>({})
  const [revalidations, setRevalidations] = useState<Record<string, RevalidateRecord>>({})
  const [actionError, setActionError] = useState<string | null>(null)

  const [detailItem, setDetailItem] = useState<ExceptionWorkItem | null>(null)
  const [detailLoading, setDetailLoading] = useState(false)
  const [audit, setAudit] = useState<ExceptionAuditHistoryResponse | null>(null)
  const [auditLoading, setAuditLoading] = useState(false)

  const [resolveTarget, setResolveTarget] = useState<ExceptionWorkItem | null>(null)
  const [resolveAction, setResolveAction] = useState<string | undefined>(undefined)
  const [resolveRationale, setResolveRationale] = useState('')
  const [resolveCanonical, setResolveCanonical] = useState('')
  // E6.3 C5：③ 的规范字段选择器与适用范围（只给 `doc_type`；别的值后端 422 binding_scope_unsupported）
  const [resolveRuleField, setResolveRuleField] = useState<string | undefined>(undefined)
  const [resolveScope, setResolveScope] = useState<string>('doc_type')
  // E6.4 / Q7：`waive` 的第 5 要素（有效期）+ 适用范围（后端只认 finding/rule_set）
  const [resolveWaiveScope, setResolveWaiveScope] = useState<string>('finding')
  const [resolveWaiveExpiresAt, setResolveWaiveExpiresAt] = useState<Dayjs | null>(null)
  /**
   * `waive` 的**档位**（`rules.lifecycle_v2_mode`）——决定 `expires_at` 是否必填。
   *
   * 注意：收件箱响应里的 `mode` 是 `exceptions.inbox_v2_mode`，**不是**这个开关
   * （`exception_inbox_service.blocking_policy_for` 走 `rule_conflict_detector.resolve_detection_mode`）
   * ⇒ 只能按 `source_ref.rule_set_id` 单拉一次 `GET /api/rules/defect-summary` 取 `mode`。
   * 取不到（失败 / 缺 rule_set_id）⇒ 从严（必填）并在文案里说明原因。
   */
  const [waiveMode, setWaiveMode] = useState<'unknown' | 'loading' | 'off' | 'shadow' | 'live'>(
    'unknown',
  )
  const [resolveVerdict, setResolveVerdict] = useState<string | undefined>(undefined)
  const [resolveFields, setResolveFields] = useState('')
  const [submitting, setSubmitting] = useState(false)

  const [bulkCluster, setBulkCluster] = useState<ExceptionCluster | null>(null)
  const [bulkSelected, setBulkSelected] = useState<string[]>([])
  const [bulkAction, setBulkAction] = useState<string | undefined>(undefined)
  const [bulkMode, setBulkMode] = useState<'all_or_nothing' | 'best_effort'>('all_or_nothing')
  const [bulkRationale, setBulkRationale] = useState('')
  const [bulkError, setBulkError] = useState<unknown>(null)

  const fetchPage = useCallback(
    async (activeFilters: Filters, cursor: string | null) => {
      const params: {
        source?: string
        blocking?: boolean
        limit: number
        cursor?: string
      } = { limit: 50 }
      if (activeFilters.source) params.source = activeFilters.source
      if (activeFilters.blocking !== 'all') params.blocking = activeFilters.blocking === 'yes'
      // 游标**只走请求参数**（绝不写 localStorage / sessionStorage / URL）
      if (cursor) params.cursor = cursor
      return exceptionsApi.listInbox(params)
    },
    [],
  )

  const applyPage = useCallback(
    (
      data: Awaited<ReturnType<typeof exceptionsApi.listInbox>>,
      append: boolean,
    ) => {
      setItems((previous) => (append ? [...previous, ...data.items] : data.items))
      setClusters(data.clusters)
      setSources(data.sources)
      setNotes(data.notes || [])
      setTruncatedSources(data.truncated_sources || [])
      setCountsExact(Boolean(data.counts_exact))
      setTotalProjected(Number(data.total_projected || 0))
      setMode(String(data.mode || 'on'))
      setShadow(Boolean(data.shadow))
      setNextCursor(data.next_cursor ?? null)
      setOffMessage(null)
      setOffReason(null)
      setLoadError(null)
    },
    [],
  )

  const handleLoadFailure = useCallback((error: unknown) => {
    const status = getApiErrorStatus(error)
    const code = getApiErrorCode(error)
    if (status === 503 || code === 'inbox_disabled') {
      // off ⇒ 整页"未启用"态：**不渲染筛选器与表格**
      setOffMessage(getErrorMessage(error, '收件箱未启用'))
      // E6.3 C3 起 503 带 `detail.reason`（后端 `_gate` 逐字取 flags.reason）⇒ 按档给不同处置。
      setOffReason(offReasonOf(error))
      setItems([])
      setClusters([])
      setSources([])
      setNotes([])
      setNextCursor(null)
      return
    }
    setLoadError(getErrorMessage(error, '加载收件箱失败'))
  }, [])

  const loadPage = useCallback(
    async (activeFilters: Filters, cursor: string | null, append = false) => {
      setLoading(true)
      try {
        const data = await fetchPage(activeFilters, cursor)
        applyPage(data, append)
      } catch (error) {
        if (cursor && getApiErrorCode(error) === 'cursor_invalid') {
          // 口径升版：清空重拉第一页 + 明确提示，**不静默重试**
          message.info('翻页口径已升版（v2），已从第一页重新加载')
          setItems([])
          setNextCursor(null)
          try {
            const fresh = await fetchPage(activeFilters, null)
            applyPage(fresh, false)
          } catch (second) {
            handleLoadFailure(second)
          }
          return
        }
        handleLoadFailure(error)
      } finally {
        setLoading(false)
      }
    },
    [applyPage, fetchPage, handleLoadFailure],
  )

  useEffect(() => {
    void loadPage(DEFAULT_FILTERS, null, false)
  }, [loadPage])

  const changeFilters = (next: Filters) => {
    setFilters(next)
    // 改筛选**必须清空游标与 items**（游标是在过滤后的 items 上算出来的）
    setItems([])
    setNextCursor(null)
    void loadPage(next, null, false)
  }

  const reloadCurrent = useCallback(
    () => loadPage(filters, null, false),
    [filters, loadPage],
  )

  const openDetail = (item: ExceptionWorkItem) => {
    setDetailItem(item)
    setAudit(null)
    setDetailLoading(true)
    setAuditLoading(true)
    // 详情**只在抽屉打开时**单条拉取（严禁对每行调 detail）
    void exceptionsApi
      .get(item.work_item_id)
      .then((data) => setDetailItem(data.item))
      .catch((error) => message.error('加载详情失败：' + getErrorMessage(error)))
      .finally(() => setDetailLoading(false))
    void exceptionsApi
      .auditHistory(item.work_item_id)
      .then((data) => setAudit(data))
      .catch((error) => message.error('加载审计历史失败：' + getErrorMessage(error)))
      .finally(() => setAuditLoading(false))
  }

  const openResolve = (item: ExceptionWorkItem) => {
    setResolveTarget(item)
    // 推荐动作**只在它确实属于 allowed_actions 时**才预选；否则不预选（绝不映射成别的动作）
    const recommended = item.recommended_action
    setResolveAction(
      recommended && item.allowed_actions.includes(recommended) ? recommended : undefined,
    )
    setResolveRationale('')
    setResolveCanonical('')
    setResolveRuleField(undefined)
    // 默认选中后端投影的第一个适用范围（不写死 doc_type；投影缺失时才回退）
    setResolveScope(fieldBindingAllowedScopes(item)[0])
    setResolveWaiveScope('finding')
    setResolveWaiveExpiresAt(null)
    setWaiveMode('unknown')
    setResolveVerdict(undefined)
    setResolveFields('')
    setActionError(null)
  }

  /**
   * 只在**真的要提交 `waive`** 且来源是 rule_finding 时拉一次档位（Q7：`off`/`shadow`
   * 后端**不要求** `expires_at` ⇒ 前端不得越权收紧成"永久豁免也必须在页面编一个远期日期"）。
   */
  useEffect(() => {
    if (resolveAction !== 'waive' || String(resolveTarget?.source) !== WAIVE_PAYLOAD_SOURCE) {
      return
    }
    const ruleSetId = waiveRuleSetId(resolveTarget)
    if (!ruleSetId) {
      // 缺 rule_set_id ⇒ 无从判定档位 ⇒ 从严（`unknown`），文案里说明原因
      setWaiveMode('unknown')
      return
    }
    let cancelled = false
    setWaiveMode('loading')
    void rulesApi
      .getDefectSummary(ruleSetId)
      .then((data) => {
        if (cancelled) return
        const mode = String(data?.mode ?? '')
        setWaiveMode(mode === 'live' || mode === 'shadow' ? mode : mode === 'off' ? 'off' : 'unknown')
      })
      .catch(() => {
        // 取档失败**不静默**：从严并在弹窗文案里说清"读不到档位所以必填"
        if (!cancelled) setWaiveMode('unknown')
      })
    return () => {
      cancelled = true
    }
  }, [resolveAction, resolveTarget])

  /**
   * `expires_at` 是否必填——**逐条对齐后端的两处判据**（不合并、不越权收紧）：
   *
   * 1. `scope == 'rule_set'` ⇒ **任何档位**都必填（`ApplicabilitySpec` 的 D14 校验：
   *    "scope=rule_set 的宽豁免必须给出 expires_at"）；
   * 2. `rules.lifecycle_v2_mode == 'live'` ⇒ 所有 scope 必填
   *    （`rule_lifecycle_service._validate_waiver`，缺失 ⇒ 409 waiver_requires_expiry）；
   * 3. 读不到档位（unknown / loading）⇒ 从严必填，并在文案里说明"为什么从严"。
   *
   * `off`/`shadow` + `scope='finding'` ⇒ **允许不设期限**（与后端一致；旧前端能提交的路径不收紧）。
   */
  const waiveScopeNeedsExpiry = resolveWaiveScope === 'rule_set'
  const waiveExpiryRequired =
    waiveScopeNeedsExpiry || waiveMode === 'live' || waiveMode === 'unknown' || waiveMode === 'loading'
  const waiveExpiryHint = waiveScopeNeedsExpiry
    ? WAIVE_EXPIRY_RULE_SET_REASON
    : waiveMode === 'live'
      ? WAIVE_EXPIRY_REQUIRED_REASON
      : waiveMode === 'loading'
        ? WAIVE_EXPIRY_LOADING_REASON
        : waiveExpiryRequired
          ? WAIVE_EXPIRY_UNKNOWN_MODE_REASON
          : `当前 rules.lifecycle_v2_mode=${waiveMode} 且 scope=finding：后端**不要求**到期时间，可不设期限（永久豁免）；填了则必须晚于当前时间。`

  const runRevalidate = useCallback(
    async (item: ExceptionWorkItem, mode: 'deterministic' | 'projection' | 'rerun') => {
      const result = await exceptionsApi.revalidate(item.work_item_id, {
        mode,
        force: true,
        reason: '处置后自动重验',
      })
      setRevalidations((previous) => ({ ...previous, [item.work_item_id]: result }))
      return result
    },
    [],
  )

  const submitResolve = async () => {
    if (!resolveTarget) return
    const item = resolveTarget
    if (!resolveAction) {
      setActionError('请手动选择动作（可选集合 = 后端 allowed_actions）')
      return
    }
    if (!resolveRationale.trim()) {
      setActionError('请填写处置理由（人工结论必须留痕）')
      return
    }
    if (item.allowed_actions.length === 0) {
      setActionError('该来源的 allowed_actions 为空：写通道未建立，本页不提供动作')
      return
    }
    const payload: Parameters<typeof exceptionsApi.resolve>[1] = {
      action: resolveAction,
      rationale: { summary: resolveRationale.trim() },
    }
    if (resolveAction === 'provide_term') payload.canonical = resolveCanonical.trim() || null
    // ③ 无主键来源：必须回传 source_ref_digest（后端重算比对，缺 ⇒ 422 source_ref_required）；
    // 规范字段走显式 rule_field 选择器 + 适用范围（只给 doc_type）——**绝不传别名清单**。
    if (String(item.source) === 'field_binding_conflict') {
      const digest = fieldBindingDigest(item)
      if (!digest) {
        setActionError(
          '该来源没有主键：source_ref.source_ref_digest 缺失 ⇒ 后端必然 422 source_ref_required，本页不提交',
        )
        return
      }
      payload.source_ref = { source_ref_digest: digest }
      if (resolveAction === 'provide_term') {
        if (!resolveRuleField) {
          setActionError(
            '请从冲突字段清单里选一个规范字段（后端 rule_field/canonical 都缺 ⇒ 422 action_payload_invalid）',
          )
          return
        }
        payload.rule_field = resolveRuleField
        // 适用范围**只**从后端投影的 `allowed_scopes` 里选（前端不写死；投影空则回退 doc_type）。
        // 不在闭集内的值后端 422 `binding_scope_unsupported` ⇒ 本页不提供这种选项。
        payload.scope = resolveScope || fieldBindingAllowedScopes(item)[0]
        // ③ 用 rule_field 表达选择，不再传 canonical（避免两个字段同时出现歧义）
        payload.canonical = null
      }
    }
    if (resolveAction === 'manual_ast_patch' && REVIEW_SOURCES.includes(String(item.source))) {
      if (!resolveVerdict) {
        setActionError('人工改判必须给出结论（pass / fail / unverifiable）')
        return
      }
      payload.verdict = resolveVerdict as 'pass' | 'fail' | 'unverifiable'
    }
    // E6.4 / Q7：`waive` 的第 5 要素（有效期）**前端先拦**——后端 live 档缺失 ⇒ 409
    // `waiver_requires_expiry`，且过期豁免不覆盖任何 Finding（发布门按 `waiver_expired` 复核）
    // ⇒ 这里一律要求"未来的到期时间"，而不是等后端 409 再让人重填。
    // 只对**后端真的消费**这两个字段的来源（rule_finding）收集，别的来源该动作不走 waiver 通道
    // ⇒ 收了也是"写了没人读"的假数据。
    // E6.4 / Q7：`waive` 的第 5 要素**按档位**（与后端一致）：
    // - `live` ⇒ 后端 `_validate_waiver` 要求 `expires_at`（缺失 409 waiver_requires_expiry）
    //   ⇒ 前端先拦；
    // - `off`/`shadow` ⇒ 后端**不要求**（口径不变）⇒ 前端**允许不设期限**（永久豁免），
    //   **绝不**为了让页面"看起来合规"而逼用户编一个远期日期（那是反向假数据）；
    // - 读不到档位 ⇒ 从严必填，并在文案里说清"读不到档位所以从严"（不静默收紧）。
    // 只对**后端真的消费**这两个字段的来源（rule_finding）收集，别的来源该动作不走 waiver 通道。
    if (resolveAction === 'waive' && String(item.source) === WAIVE_PAYLOAD_SOURCE) {
      if (waiveExpiryRequired && !resolveWaiveExpiresAt) {
        setActionError(waiveExpiryHint)
        return
      }
      if (resolveWaiveExpiresAt && !resolveWaiveExpiresAt.isAfter(dayjs())) {
        setActionError(WAIVE_EXPIRY_PAST_REASON)
        return
      }
      payload.scope = resolveWaiveScope
      if (resolveWaiveExpiresAt) payload.expires_at = resolveWaiveExpiresAt.toISOString()
    }
    if (resolveAction === 'edit_source') {
      try {
        const parsed = JSON.parse(resolveFields || '{}')
        if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) throw new Error('shape')
        payload.fields = parsed as Record<string, unknown>
      } catch {
        setActionError('编辑原文需要一份完整的字段 JSON（对象）')
        return
      }
    }
    setSubmitting(true)
    setActionError(null)
    try {
      const response = await exceptionsApi.resolve(item.work_item_id, payload)
      setReceipts((previous) => ({ ...previous, [item.work_item_id]: { item, response } }))
      // E6.4：**blocking 项不得宣称"已关闭"**。后端 `_dispatch_rule_finding` 只保证"已提交"
      // （`status` 原文为凭）；阻塞项在验证通过 / 有效豁免之前**仍然阻塞发布**。
      message.success(
        item.blocking
          ? `已提交：${ACTION_LABELS[resolveAction] || resolveAction}（后端 status=${response.status}）；` +
              '**未验证通过前仍阻塞发布**'
          : `已处置：${ACTION_LABELS[resolveAction] || resolveAction}（status=${response.status}）`,
      )
      setResolveTarget(null)
      // 处置后**自动重验**（分档），再刷新列表（已处置的条目会从投影里消失）
      const plan = revalidatePlan(String(item.source))
      if (plan) {
        try {
          await runRevalidate(item, plan.mode)
        } catch (error) {
          if (plan.fallback && getApiErrorStatus(error) === 409) {
            try {
              await runRevalidate(item, plan.fallback)
            } catch (second) {
              message.warning('重验未执行：' + getErrorMessage(second))
            }
          } else {
            message.warning('重验未执行：' + getErrorMessage(error))
          }
        }
      }
      await reloadCurrent()
    } catch (error) {
      setActionError(getErrorMessage(error, '处置失败'))
      const detail = getErrorDetail(error)
      if (detail && typeof detail === 'object' && 'error' in detail) {
        setActionError(`${String((detail as { error?: unknown }).error)}：${getErrorMessage(error)}`)
      }
    } finally {
      setSubmitting(false)
    }
  }

  const openBulk = (cluster: ExceptionCluster) => {
    // 少数派**默认不勾选**（勾了后端会 409）
    const minority = new Set(cluster.minority_work_item_ids)
    setBulkCluster(cluster)
    setBulkSelected(cluster.work_item_ids.filter((id) => !minority.has(id)))
    setBulkAction(
      cluster.recommended_action && cluster.common_actions.includes(cluster.recommended_action)
        ? cluster.recommended_action
        : undefined,
    )
    setBulkMode('all_or_nothing')
    setBulkRationale('')
    setBulkError(null)
  }

  const submitBulk = async () => {
    if (!bulkCluster) return
    if (!bulkAction) {
      setBulkError('请手动选择动作（可选集合 = 簇内共同允许动作）')
      return
    }
    if (!bulkSelected.length) {
      setBulkError('至少勾选一条（排除个例后为空 ⇒ 不提交）')
      return
    }
    if (!bulkRationale.trim()) {
      setBulkError('请填写处置理由（人工结论必须留痕）')
      return
    }
    setSubmitting(true)
    setBulkError(null)
    try {
      const response = await exceptionsApi.bulkResolve({
        work_item_ids: bulkSelected,
        action: bulkAction,
        rationale: { summary: bulkRationale.trim() },
        bulk_mode: bulkMode,
      })
      message.success(
        `整簇处置返回 status=${response.status}（成功 ${response.dispatched.length} 条，失败 ${response.failed.length} 条）`,
      )
      setBulkCluster(null)
      await reloadCurrent()
    } catch (error) {
      setBulkError(error)
    } finally {
      setSubmitting(false)
    }
  }

  const submitRerun = async (item: ExceptionWorkItem) => {
    try {
      const result = await runRevalidate(item, 'rerun')
      if (result.httpStatus === 202) {
        message.info(
          `已受理（202）：已建新审查任务 ${String(result.data.review_task_id ?? '')}，结果不在本请求内`,
        )
      } else {
        message.info(`重跑返回 ${result.httpStatus}`)
      }
    } catch (error) {
      message.warning('重跑未受理：' + getErrorMessage(error))
    }
  }

  const undoOntology = async (record: ReceiptRecord) => {
    const candidateId =
      String(record.item.source_ref?.candidate_id ?? '') ||
      String(
        (record.response.dispatched.find((entry) => entry.candidate_id)?.candidate_id as
          | string
          | undefined) ?? '',
      )
    if (!candidateId) {
      message.warning('回执里没有 candidate_id，无法走本体端点撤销')
      return
    }
    try {
      await ontologyCandidatesApi.resolve(candidateId, {
        action: 'undo',
        reason: '撤销刚下的处置（尚未发布）',
      })
      message.success('已通过本体裁决端点撤销')
      setReceipts((previous) => {
        const next = { ...previous }
        delete next[record.item.work_item_id]
        return next
      })
      await reloadCurrent()
    } catch (error) {
      message.error('撤销失败：' + getErrorMessage(error))
    }
  }

  /** 需求 ⑦ 的撤销判据（**如实**：收件箱 `allowed_actions` 八个源一个都不含 `undo`）。 */
  const undoGate = (record: ReceiptRecord): { enabled: boolean; reason: string } => {
    if (String(record.item.source) !== 'ontology_collision') {
      return {
        enabled: false,
        reason: '后端未暴露撤销：收件箱 `allowed_actions` 不含 `undo`（八个来源都不含）',
      }
    }
    const latest = revalidations[record.item.work_item_id]?.data
    const status = latest?.validation_status
    // 计划要求 `validation_status === 'pending'` 才可撤销；但后端 HEAD 的 revalidate
    // **不会**返回 `pending`（deterministic 只返回 passed/failed/not_applicable，
    // projection/rerun 连该字段都没有）。若逐字实现，② 将永远不可用。
    // 故判据取"该处置**尚未被验证消费**"：pending / not_applicable / 未重验 ⇒ 可撤销；
    // 已经 passed/failed（= 已发布或已打回）⇒ 不走撤销，请走重验打回。
    if (status === 'passed' || status === 'failed') {
      return {
        enabled: false,
        reason: `该处置已被验证（validation_status=${status}）⇒ 撤销请走重验打回，不走本按钮`,
      }
    }
    return {
      enabled: true,
      reason:
        '走既有本体裁决端点 `/api/ontology-candidates/{id}/resolution {action:"undo"}`' +
        '（收件箱本身没有 undo 动作）',
    }
  }

  const clusterItems = useMemo(() => {
    const grouped: Record<string, ExceptionWorkItem[]> = {}
    items.forEach((item) => {
      grouped[item.cluster_key] = [...(grouped[item.cluster_key] || []), item]
    })
    return grouped
  }, [items])

  const bulkBlocked = shadow || !canManage

  const itemColumns: ColumnsType<ExceptionWorkItem> = [
    {
      title: '来源 / 原因码',
      key: 'source',
      render: (_value, item) => (
        <Space direction="vertical" size={2}>
          <Text strong style={{ fontSize: 12 }}>
            {item.source}
          </Text>
          <Text type="secondary" style={{ fontSize: 12 }}>
            {item.reason_code}
          </Text>
        </Space>
      ),
    },
    {
      title: '风险 / 阻塞',
      key: 'risk',
      width: 150,
      render: (_value, item) => (
        <Space size={4} wrap>
          {/* 三重编码：文字 + 图标 + 颜色 */}
          <Tag color={item.risk_level === 'high' ? 'red' : item.risk_level === 'medium' ? 'orange' : 'default'}>
            {item.risk_level ? `风险：${item.risk_level}` : '风险：—（取不到）'}
          </Tag>
          {item.blocking ? (
            <Tag icon={<ExclamationCircleOutlined />} color="volcano">
              阻塞发布
            </Tag>
          ) : (
            <Tag>不阻塞</Tag>
          )}
        </Space>
      ),
    },
    {
      title: '推荐动作',
      dataIndex: 'recommended_action',
      key: 'recommended_action',
      width: 160,
      render: (value: unknown, item) => {
        const action = value ? String(value) : ''
        const allowed = action ? item.allowed_actions.includes(action) : true
        if (!action) return <Text type="secondary">—（来源没有推荐）</Text>
        return (
          <Space direction="vertical" size={2}>
            <Tag color="blue">{action}</Tag>
            {!allowed && (
              <Text type="danger" style={{ fontSize: 12 }}>
                不在允许集合内
              </Text>
            )}
          </Space>
        )
      },
    },
    {
      title: '已尝试次数',
      key: 'attempt_count',
      width: 120,
      render: (_value, item) =>
        item.attempt_count === null ? (
          <Tooltip title={item.provenance?.attempt_count || '（无写者）'}>
            <Text type="secondary">—（无写者）</Text>
          </Tooltip>
        ) : (
          <Text>{item.attempt_count}</Text>
        ),
    },
    {
      title: '允许动作（后端逐字）',
      key: 'allowed_actions',
      render: (_value, item) =>
        item.allowed_actions.length ? (
          <Space size={4} wrap>
            {item.allowed_actions.map((action) => (
              <Tag key={action}>{ACTION_LABELS[action] || action}</Tag>
            ))}
          </Space>
        ) : (
          <Text type="secondary">写通道未建立（allowed_actions 为空）</Text>
        ),
    },
    {
      // **item 级**判据（后端值，只读）：簇级 bulk_ready 与 item 级判据不同，
      // 提交前必须能看见，否则用户在整簇按钮上撞 409 才知道。
      title: '批量（item 级，后端值）',
      key: 'bulk_ready',
      width: 260,
      render: (_value, item) => (
        <Space direction="vertical" size={2}>
          {item.bulk_ready ? (
            <Tag icon={<SafetyCertificateOutlined />} color="green">
              bulk_ready
            </Tag>
          ) : (
            <Tag icon={<WarningOutlined />} color="orange">
              bulk_ready=false
            </Tag>
          )}
          {item.bulk_blockers.map((blocker) => (
            <Text key={blocker} type="secondary" style={{ fontSize: 12 }}>
              {blocker} · {BULK_BLOCKER_LABELS[blocker] || '（未知阻塞码，原样展示）'}
            </Text>
          ))}
        </Space>
      ),
    },
    {
      title: '操作',
      key: 'actions',
      width: 190,
      render: (_value, item) => (
        <Space>
          <Button
            size="small"
            type="primary"
            disabled={bulkBlocked || item.allowed_actions.length === 0}
            onClick={() => openResolve(item)}
          >
            处置
          </Button>
          <Button size="small" onClick={() => openDetail(item)}>
            详情
          </Button>
        </Space>
      ),
    },
  ]

  const sourceColumns: ColumnsType<ExceptionSourceReport> = [
    {
      title: '来源',
      dataIndex: 'source',
      key: 'source',
      render: (value: unknown, report) => (
        <Space direction="vertical" size={2}>
          <Text>{String(value)}</Text>
          {/*
            ⑧ 的注记：**双向**（E7.4 订正）。
            - 本批有 `knowledge|<id>` 形状的条目 ⇒ 真生产者已产出 ⇒ **不出现**旧注记；
            - 本批没有 ⇒ 逐字出现旧注记（防回潮：别把"最近似事实"当成真生产者）。
          */}
          {report.source === 'knowledge_promotion_failure' &&
            !hasRealKnowledgeProducer(report.source, items) && (
              <Text
                type="warning"
                style={{ fontSize: 12 }}
                data-testid="knowledge-promotion-semantic-stretch"
              >
                {KNOWLEDGE_PROMOTION_SEMANTIC_STRETCH}
              </Text>
            )}
        </Space>
      ),
    },
    {
      title: '状态',
      dataIndex: 'status',
      key: 'status',
      render: (value: unknown) => {
        const status = String(value)
        if (status === 'no_producer') {
          return (
            <Tag icon={<WarningOutlined />} color="red">
              no_producer · {SOURCE_STATUS_LABELS[status]}
            </Tag>
          )
        }
        if (status === 'unavailable') {
          return (
            <Tag icon={<ExclamationCircleOutlined />} color="orange">
              unavailable · {SOURCE_STATUS_LABELS[status]}
            </Tag>
          )
        }
        if (status === 'empty') return <Tag>empty · {SOURCE_STATUS_LABELS[status]}</Tag>
        return (
          <Tag icon={<SafetyCertificateOutlined />} color="green">
            ok · {SOURCE_STATUS_LABELS.ok}
          </Tag>
        )
      },
    },
    { title: '入箱条目', dataIndex: 'items', key: 'items', width: 90 },
    { title: '扫过行数', dataIndex: 'scanned', key: 'scanned', width: 90 },
    {
      title: '截断',
      dataIndex: 'truncated',
      key: 'truncated',
      width: 80,
      render: (value: unknown) => (value ? <Tag color="orange">已截断</Tag> : <Tag>完整</Tag>),
    },
    {
      title: '读失败 / 原因码',
      key: 'error',
      render: (_value, report) => (
        <Text style={{ fontSize: 12 }} type={report.read_error ? 'danger' : undefined}>
          {report.read_error || report.reason_code || '—'}
        </Text>
      ),
    },
    {
      title: 'detail（原样）',
      dataIndex: 'detail',
      key: 'detail',
      render: (value: unknown) => (
        <Text style={{ fontSize: 12, whiteSpace: 'pre-wrap' }}>{formatDetailValue(value)}</Text>
      ),
    },
  ]

  const off = offMessage !== null
  const blockedSources = sources.filter(
    (report) => report.status === 'no_producer' || report.status === 'unavailable',
  )

  // ---- off：整页"未启用"态（**不渲染筛选器 / 表格**） ----
  if (off) {
    const offReasonText = describeOffReason(offReason)
    return (
      <div>
        <PageHeader
          title="例外收件箱"
          subtitle="把「逐条看规则」改为「同类问题一次决策」"
          icon={<WarningOutlined />}
        />
        <Card>
          <Alert
            type="warning"
            showIcon
            message="收件箱未启用（后端 503）"
            description={
              <Space direction="vertical" size={6}>
                <Text>{offMessage}</Text>
                <Text style={{ fontSize: 12 }}>
                  档位原因（后端 <Text code>reason</Text>，逐字）：<Text code>{offReasonText.raw}</Text>
                </Text>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  {offReasonText.note}
                </Text>
                <Text style={{ fontSize: 12 }}>{offReasonText.advice}</Text>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  本页只读展示后端裁决：收件箱在 off 档不读任何来源（零源读），
                  因此这里不会列出「可能有问题」的条目。
                </Text>
              </Space>
            }
            action={
              <Button size="small" icon={<ReloadOutlined />} onClick={() => void loadPage(filters, null, false)}>
                重试
              </Button>
            }
          />
        </Card>
      </div>
    )
  }

  return (
    <div>
      <PageHeader
        title="例外收件箱"
        subtitle="把「逐条看规则」改为「同类问题一次决策」；条目来自 E6.1 统一投影"
        icon={<SafetyCertificateOutlined />}
        extra={
          <Space>
            <Select
              id="inbox-source-filter"
              aria-label="按来源筛选"
              style={{ width: 210 }}
              value={filters.source ?? ''}
              onChange={(value) => changeFilters({ ...filters, source: value || undefined })}
              options={[
                { value: '', label: '全部来源' },
                ...ALL_SOURCES.map((source) => ({
                  value: source,
                  // ⑧：**只在没有真生产者条目时**逐字注明语义拉伸；value 仍是后端闭集原串
                  // （不改判据）。有真生产者时不加注记（E7.4 双向订正）。
                  label:
                    source === 'knowledge_promotion_failure' &&
                    !hasRealKnowledgeProducer(source, items)
                      ? `${source}｜${KNOWLEDGE_PROMOTION_SEMANTIC_STRETCH}`
                      : source,
                })),
              ]}
            />
            <Select
              aria-label="按阻塞筛选"
              style={{ width: 150 }}
              value={filters.blocking}
              onChange={(value) => changeFilters({ ...filters, blocking: value })}
              options={[
                { value: 'all', label: '全部（阻塞与否）' },
                { value: 'yes', label: '仅阻塞发布' },
                { value: 'no', label: '仅不阻塞' },
              ]}
            />
            <Button icon={<ReloadOutlined />} onClick={() => void reloadCurrent()} loading={loading}>
              刷新
            </Button>
          </Space>
        }
      />

      {shadow && (
        <Alert
          style={{ marginBottom: 12 }}
          type="warning"
          showIcon
          message="影子档（shadow）：只读"
          description="GET 正常、列表与详情照常渲染；**所有写操作会被后端 409 拒绝（零源写入）**。本页已禁用全部动作、批量勾选与撤销。"
        />
      )}

      {/* ===== 置顶完整性横幅：必须在任何条目可见之前出现 ===== */}
      <div data-testid="inbox-completeness-banner">
        <Card size="small" style={{ marginBottom: 12 }} title="完整性横幅（未入箱 ≠ 没问题）">
          <Space direction="vertical" size={10} style={{ width: '100%' }}>
            <Space size={8} wrap>
              {/* counts_exact=false 常驻徽标 */}
              <Badge
                count={countsExact ? '精确' : 'counts_exact=false'}
                style={{ backgroundColor: countsExact ? '#52c41a' : '#fa8c16' }}
              />
              <Text type="secondary">
                本次投影，非精确计数（每源 top-K=200）：跨源无法精确计数/分页。
              </Text>
            </Space>
            {blockedSources.map((report) => (
              <Alert
                key={report.source}
                type={report.status === 'no_producer' ? 'error' : 'warning'}
                showIcon
                message={`${report.source}：${report.status}（${SOURCE_STATUS_LABELS[report.status] || report.status}）`}
                description={
                  <Space direction="vertical" size={2}>
                    <Text style={{ fontSize: 12 }}>
                      {report.status === 'no_producer'
                        ? '生产者根本不存在 ⇒ 0 不代表没问题，也不代表已自动处理。'
                        : '该来源读取失败，只降级这一个来源；其余来源照常投影。'}
                    </Text>
                    {report.read_error && (
                      <Text type="danger" style={{ fontSize: 12 }}>
                        read_error：{report.read_error}
                      </Text>
                    )}
                    <Text style={{ fontSize: 12 }}>detail：{formatDetailValue(report.detail)}</Text>
                  </Space>
                }
              />
            ))}
            {truncatedSources.length > 0 && (
              <Alert
                type="warning"
                showIcon
                message={`被截断的来源：${truncatedSources.join('、')}`}
                description="每源 top-K=200：被截断意味着**可能还有未投影的条目**，收件箱不是「已清空」的证明。"
              />
            )}
            <div>
              <Text type="secondary" style={{ fontSize: 12 }}>
                notes[]（后端原文）
              </Text>
              <List
                size="small"
                dataSource={notes}
                renderItem={(note) => (
                  <List.Item>
                    <Text style={{ fontSize: 12 }}>{note}</Text>
                  </List.Item>
                )}
              />
            </div>
          </Space>
        </Card>
      </div>

      {/* ===== 决策头部 ===== */}
      <Card size="small" style={{ marginBottom: 12 }}>
        <Space size={24} wrap>
          <Space direction="vertical" size={2}>
            <Text type="secondary" style={{ fontSize: 12 }}>
              需人决策（后端投影总数 total_projected）
            </Text>
            <Text strong style={{ fontSize: 20 }} data-testid="inbox-decision-total">
              {totalProjected} 条
            </Text>
          </Space>
          <Space direction="vertical" size={2}>
            <Text type="secondary" style={{ fontSize: 12 }}>
              本页显示
            </Text>
            <Text strong style={{ fontSize: 20 }}>
              {items.length} 条
            </Text>
          </Space>
          <Space direction="vertical" size={2}>
            <Text type="secondary" style={{ fontSize: 12 }}>
              模式
            </Text>
            <Text strong>{mode}</Text>
          </Space>
        </Space>
        <Paragraph type="secondary" style={{ fontSize: 12, marginTop: 8, marginBottom: 0 }}>
          口径：**未入箱 ≠ 自动处理**。`sources[].items` 是各来源投影进收件箱的条目数，**不得求和**当总数；
          `scanned` 与 `items` 的差额来自：① 与联动 Finding 合并（`consumed_by_ontology`）、
          **或同槽位 / 同 need 折叠**（③ 按 `(doc_type, doc_key)` 分组、⑤ 按 `task|doc_type|need`
          折叠成一条）、以及每源 top-K 截断；没有任何字段能支撑"系统已自动处理 N 条"这种说法
          ⇒ 本页不显示该数字。
        </Paragraph>
        <Divider style={{ margin: '12px 0' }} />
        <Text type="secondary" style={{ fontSize: 12 }}>
          自动处理摘要（后端 sources[] 原样表；不改写、不折算）
        </Text>
        <Table
          size="small"
          rowKey="source"
          pagination={false}
          columns={sourceColumns}
          dataSource={sources}
          scroll={{ x: 'max-content' }}
          locale={{ emptyText: 'sources[] 为空（后端未上报来源；这不等于没有问题）' }}
        />
      </Card>

      {loadError && (
        <Alert
          style={{ marginBottom: 12 }}
          type="error"
          showIcon
          message="加载失败"
          description={loadError}
          action={
            <Button size="small" onClick={() => void reloadCurrent()}>
              重试
            </Button>
          }
        />
      )}

      {/* ===== 最近处置与重验（含需求 ⑦ 的撤销入口） ===== */}
      {Object.keys(receipts).length > 0 && (
        <Card size="small" style={{ marginBottom: 12 }} title="最近处置回执与重验">
          <Space direction="vertical" size={12} style={{ width: '100%' }}>
            {Object.values(receipts).map((record) => {
              const revalidation = revalidations[record.item.work_item_id]
              const gate = undoGate(record)
              const failed = revalidation?.data?.passed === false
              const validationText = describeValidationFailure(revalidation?.data)
              return (
                <Card key={record.item.work_item_id} size="small" type="inner">
                  <Descriptions size="small" column={1} bordered>
                    <Descriptions.Item label="条目">
                      <Text code style={{ fontSize: 12 }}>
                        {record.item.work_item_id}
                      </Text>
                    </Descriptions.Item>
                    <Descriptions.Item label="动作 / 状态">
                      <Tag color="blue">{record.response.action}</Tag>
                      <Tag>{record.response.status}</Tag>
                      {record.response.resolution_id && (
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          resolution_id={record.response.resolution_id}
                        </Text>
                      )}
                    </Descriptions.Item>
                    <Descriptions.Item label="落点（dispatched）">
                      <Text style={{ fontSize: 12 }}>{formatDetailValue(record.response.dispatched)}</Text>
                    </Descriptions.Item>
                  </Descriptions>
                  {failed && (
                    <Alert
                      style={{ marginTop: 8 }}
                      type="error"
                      showIcon
                      message={validationText.message}
                      description={
                        <Space direction="vertical" size={4}>
                          {/* "未打回"与"未降级"分开说：两者都是后端字段的取值，绝不合并成一句断言 */}
                          <Text style={{ fontSize: 12 }}>打回：{validationText.reopen}</Text>
                          <Text style={{ fontSize: 12 }}>降级：{validationText.demote}</Text>
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            validation_status={rawField(revalidation?.data?.validation_status)} ·
                            finding_status={rawField(revalidation?.data?.finding_status)} ·
                            reopened={rawBool(revalidation?.data?.reopened)} ·
                            candidate_demoted={rawBool(revalidation?.data?.candidate_demoted)}
                          </Text>
                          {revalidation?.data?.reopen_skipped && (
                            <Text type="warning" style={{ fontSize: 12 }}>
                              reopen_skipped={revalidation.data.reopen_skipped}
                            </Text>
                          )}
                          {Array.isArray(revalidation?.data?.failed_stages) &&
                            revalidation.data.failed_stages.length > 0 && (
                              <Table
                                size="small"
                                rowKey={(row) =>
                                  `${row.stage}|${row.status}|${row.candidate_id}|${row.reason_code}`
                                }
                                pagination={false}
                                dataSource={revalidation.data.failed_stages}
                                columns={[
                                  { title: '阶段', dataIndex: 'stage', key: 'stage' },
                                  { title: '状态', dataIndex: 'status', key: 'status' },
                                  { title: '候选', dataIndex: 'candidate_id', key: 'candidate_id' },
                                  { title: '原因码', dataIndex: 'reason_code', key: 'reason_code' },
                                ]}
                              />
                            )}
                        </Space>
                      }
                    />
                  )}
                  {revalidation && !failed && (
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      重验：{String(revalidation.data.mode ?? '')} · {String(revalidation.data.status ?? '')}
                      {revalidation.data.validation_status
                        ? ` · validation_status=${revalidation.data.validation_status}`
                        : ''}
                    </Text>
                  )}
                  {REVIEW_SOURCES.includes(String(record.item.source)) && (
                    <Button
                      size="small"
                      style={{ marginTop: 8 }}
                      disabled={bulkBlocked}
                      onClick={() => void submitRerun(record.item)}
                    >
                      重跑审查（异步建新任务）
                    </Button>
                  )}
                  <Tooltip title={gate.reason}>
                    <span>
                      <Button
                        size="small"
                        danger
                        style={{ marginTop: 8, marginLeft: 8 }}
                        disabled={bulkBlocked || !gate.enabled}
                        onClick={() => void undoOntology(record)}
                      >
                        撤销处置
                      </Button>
                    </span>
                  </Tooltip>
                  {!gate.enabled && (
                    <div>
                      <Text type="secondary" style={{ fontSize: 12 }}>
                        撤销不可用：{gate.reason}
                      </Text>
                    </div>
                  )}
                </Card>
              )
            })}
          </Space>
        </Card>
      )}

      {/* ===== 簇卡片：同类问题一次决策 ===== */}
      {loading && items.length === 0 && (
        <div style={{ textAlign: 'center', padding: 32 }}>
          <Spin />
        </div>
      )}

      {!loading && items.length === 0 && (
        <Card size="small" style={{ marginBottom: 12 }}>
          <Empty
            image={Empty.PRESENTED_IMAGE_SIMPLE}
            description="本次投影没有需要人决策的条目 —— 这不等于系统没问题（见上方来源表：no_producer / unavailable 都不是空集的同义词）"
          />
        </Card>
      )}

      {clusters.map((cluster) => {
        const rows = clusterItems[cluster.cluster_key] || []
        const recommendedNotAllowed =
          cluster.recommended_action !== null &&
          !cluster.common_actions.includes(String(cluster.recommended_action))
        // item 级 bulk_ready=false 的**本页可见条目**（后端值，前端不自算）：
        // 簇级 blockers（build_clusters）不含 recommended_action_not_allowed，item 级
        // （attach_bulk_readiness）含 ⇒ 簇级 bulk_ready=true 时按钮仍会出现，提交才会 409。
        const itemLevelBlocked = rows.filter((row) => !row.bulk_ready)
        return (
          <Card
            key={cluster.cluster_key}
            size="small"
            style={{ marginBottom: 12 }}
            title={
              <Space size={8} wrap>
                <Text strong>
                  {cluster.size} 条同类，只需决策一次
                </Text>
                <Tag color="geekblue">簇 {cluster.cluster_key.slice(0, 8)}</Tag>
                <Tag>来源：{cluster.sources.join('、')}</Tag>
                <Tag>原因码：{cluster.reason_codes.join('、')}</Tag>
                {cluster.doc_types.length > 0 && <Tag>文档类型：{cluster.doc_types.join('、')}</Tag>}
                <Tag color={cluster.risk_level === 'high' ? 'red' : 'default'}>
                  风险：{cluster.risk_level ?? '—（取不到）'}
                </Tag>
                <Tag color="volcano">阻塞 {cluster.blocking_count} 条</Tag>
                {cluster.source_owned && <Tag color="green">簇键来自源数据行</Tag>}
              </Space>
            }
            extra={
              cluster.bulk_ready ? (
                <Button
                  type="primary"
                  size="small"
                  disabled={bulkBlocked}
                  onClick={() => openBulk(cluster)}
                >
                  整簇处置（{cluster.work_item_ids.length} 条）
                </Button>
              ) : (
                <Text type="secondary" style={{ fontSize: 12 }}>
                  后端判定：整簇处置不可用（bulk_ready=false；前端绝不自算）
                </Text>
              )
            }
          >
            <Space direction="vertical" size={8} style={{ width: '100%' }}>
              {cluster.bulk_blockers.length > 0 && (
                <Space size={4} wrap>
                  {cluster.bulk_blockers.map((blocker) => (
                    <Tooltip key={blocker} title={BULK_BLOCKER_LABELS[blocker] || '后端闭集外的阻塞码'}>
                      <Tag icon={<WarningOutlined />} color="orange">
                        {blocker} · {BULK_BLOCKER_LABELS[blocker] || '（未知阻塞码，原样展示）'}
                      </Tag>
                    </Tooltip>
                  ))}
                </Space>
              )}
              {cluster.bulk_ready && itemLevelBlocked.length > 0 && (
                <Alert
                  type="warning"
                  showIcon
                  message={`簇级 bulk_ready=true，但本页 ${itemLevelBlocked.length} 条的 **item 级** bulk_ready=false`}
                  description={
                    <Space direction="vertical" size={4}>
                      <Text style={{ fontSize: 12 }}>
                        后端 item 级判据（attach_bulk_readiness）含 `recommended_action_not_allowed`，
                        簇级判据（build_clusters）**不含** ⇒ 整簇按钮会出现，提交会在后端
                        `bulk_ready_false` 处 **409 且零写入**。本页只展示后端值，绝不自算 bulk_ready。
                      </Text>
                      {itemLevelBlocked.map((row) => (
                        <Text key={row.work_item_id} style={{ fontSize: 12 }}>
                          · {row.work_item_id} → {row.bulk_blockers.join('、') || '（无 blockers 上报）'}
                        </Text>
                      ))}
                    </Space>
                  }
                />
              )}
              {recommendedNotAllowed && (
                <Alert
                  type="warning"
                  showIcon
                  message={`推荐动作 ${String(cluster.recommended_action)} 不在允许集合内，请手动选择`}
                  description={`后端允许的共同动作：${
                    cluster.common_actions.length ? cluster.common_actions.join('、') : '（空：没有共同动作）'
                  }。**本页绝不把它映射成别的动作**（例如 reject / manual_ast_patch）——
                  "退回重编译"在后端动作词表里没有对应项（已登记）。`}
                />
              )}
              {rows.length === 0 ? (
                <Text type="secondary" style={{ fontSize: 12 }}>
                  本页没有该簇的条目（后端投影共 {cluster.size} 条）——翻页可加载。
                </Text>
              ) : (
                <div data-testid="inbox-item-table">
                  <Table
                    size="small"
                    rowKey="work_item_id"
                    pagination={false}
                    columns={itemColumns}
                    dataSource={rows}
                    scroll={{ x: 'max-content' }}
                  />
                </div>
              )}
            </Space>
          </Card>
        )
      })}

      {nextCursor && (
        <div style={{ textAlign: 'center', marginBottom: 16 }}>
          <Button onClick={() => void loadPage(filters, nextCursor, true)} loading={loading}>
            加载下一页
          </Button>
        </div>
      )}

      {/* ===== 详情抽屉（差异 + 审计历史；仅打开时单条拉取） ===== */}
      <Drawer
        open={detailItem !== null}
        width={860}
        destroyOnClose
        onClose={() => {
          setDetailItem(null)
          setAudit(null)
        }}
        title={
          <Space>
            <span>条目详情</span>
            {detailItem && (
              <Text code style={{ fontSize: 12 }}>
                {detailItem.work_item_id}
              </Text>
            )}
          </Space>
        }
      >
        {detailItem && (
          <Spin spinning={detailLoading}>
            <RuleFindingDiff
              item={detailItem}
              revalidate={revalidations[detailItem.work_item_id]?.data ?? null}
            />
            <Divider />
            <Space direction="vertical" size={8} style={{ width: '100%' }}>
              <Space size={8} wrap>
                <Text strong>审计历史</Text>
                {/* 读后端值（当前恒 false），不再写死 */}
                <Tag color={audit?.counts_exact === false ? 'orange' : 'default'}>
                  counts_exact={audit ? String(audit.counts_exact) : '—（未加载）'}
                </Tag>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  审计历史计数口径（后端值）
                </Text>
                {audit && <Text type="secondary">unified_action_prefix：{audit.unified_action_prefix}</Text>}
              </Space>
              {auditLoading ? (
                <Spin />
              ) : (
                <Table
                  size="small"
                  rowKey={(event) =>
                    `${event.at}|${event.channel}|${event.action}|${event.target_id}`
                  }
                  pagination={false}
                  dataSource={audit?.events || []}
                  locale={{ emptyText: '没有审计事件（收件箱写入后会追加到既有 audit_logs）' }}
                  columns={[
                    { title: '时间', dataIndex: 'at', key: 'at', width: 180 },
                    { title: '通道', dataIndex: 'channel', key: 'channel', width: 120 },
                    { title: '动作', dataIndex: 'action', key: 'action' },
                    { title: '执行者', dataIndex: 'actor_user_id', key: 'actor_user_id', width: 150 },
                    { title: '结果', dataIndex: 'result', key: 'result', width: 90 },
                  ]}
                />
              )}
              {audit && (
                <Collapse
                  items={[
                    {
                      key: 'channels',
                      label: '来源侧留痕（channels，取不到即 null）',
                      children: (
                        <pre style={{ margin: 0, fontSize: 12, whiteSpace: 'pre-wrap' }}>
                          {formatDetailValue(audit.channels)}
                        </pre>
                      ),
                    },
                  ]}
                />
              )}
            </Space>
          </Spin>
        )}
      </Drawer>

      {/* ===== 单条处置弹窗：可选动作 = allowed_actions（逐字） ===== */}
      <Modal
        open={resolveTarget !== null}
        title={resolveTarget ? `处置 · ${resolveTarget.source}` : '处置'}
        onCancel={() => setResolveTarget(null)}
        onOk={() => void submitResolve()}
        okText="提交处置"
        confirmLoading={submitting}
        destroyOnClose
      >
        {resolveTarget && (
          <Space direction="vertical" size={10} style={{ width: '100%' }}>
            <Alert
              type="info"
              showIcon
              icon={<InfoCircleOutlined />}
              message="动作只能从后端 allowed_actions 里选（不在集合内 ⇒ 后端 422）"
              description={`后端允许：${
                resolveTarget.allowed_actions.length
                  ? resolveTarget.allowed_actions.join('、')
                  : '（空：写通道未建立，本页不提供动作）'
              }`}
            />
            {resolveTarget.recommended_action &&
              !resolveTarget.allowed_actions.includes(resolveTarget.recommended_action) && (
                <Alert
                  type="warning"
                  showIcon
                  message={`推荐动作 ${resolveTarget.recommended_action} 不在允许集合内，请手动选择`}
                  description={`推荐动作不在允许集合内时只有两条路：手动选一个后端允许的动作，或等后端补动作词表。
                    本页**不会**把它映射成别的动作（例如 reject / manual_ast_patch）——
                    「退回重编译」在后端 \`FINDING_ACTIONS\` 里没有对应项（已登记给 E6.3/E6.4）。`}
                />
              )}
            <div>
              <Text type="secondary" style={{ fontSize: 12 }}>
                动作
              </Text>
              <Select
                id="exception-resolve-action"
                aria-label="处置动作"
                style={{ width: '100%' }}
                placeholder="请手动选择动作"
                value={resolveAction}
                onChange={setResolveAction}
                options={resolveTarget.allowed_actions.map((action) => ({
                  value: action,
                  label: `${ACTION_LABELS[action] || action}（${action}）`,
                }))}
              />
            </div>
            <div>
              <Text type="secondary" style={{ fontSize: 12 }}>
                处置理由（人工结论留痕）
              </Text>
              <Input.TextArea
                aria-label="处置理由"
                rows={3}
                value={resolveRationale}
                onChange={(event) => setResolveRationale(event.target.value)}
              />
            </div>
            {resolveAction === 'provide_term' &&
              String(resolveTarget.source) !== 'field_binding_conflict' && (
              <div>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  规范名（留空 ⇒ 后端按观察名建新概念；本页不传别名清单）
                </Text>
                <Input
                  aria-label="规范名"
                  value={resolveCanonical}
                  onChange={(event) => setResolveCanonical(event.target.value)}
                />
              </div>
            )}
            {String(resolveTarget.source) === 'field_binding_conflict' && (
              <div data-testid="field-binding-resolve-payload">
                <Space direction="vertical" size={8} style={{ width: '100%' }}>
                  <div>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      source_ref_digest（③ 无主键 ⇒ 随请求回传，服务端重算比对）
                    </Text>
                    <div>
                      <Text code style={{ fontSize: 12 }}>
                        {fieldBindingDigest(resolveTarget) || '—（后端未投影，无法处置）'}
                      </Text>
                    </div>
                  </div>
                  {resolveAction === 'provide_term' && (
                    <>
                      <div>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          规范字段（选择器来源 = `source_ref.rule_fields` 冲突字段清单；
                          本页不传别名清单）
                        </Text>
                        <Select
                          id="field-binding-rule-field"
                          aria-label="规范字段"
                          style={{ width: '100%' }}
                          placeholder="请选择要采纳的规范字段"
                          value={resolveRuleField}
                          onChange={setResolveRuleField}
                          options={fieldBindingRuleFields(resolveTarget).map((field) => ({
                            value: field,
                            label: field,
                          }))}
                        />
                        {fieldBindingRuleFields(resolveTarget).length === 0 && (
                          <Text type="secondary" style={{ fontSize: 12 }}>
                            source_ref.rule_fields 为空 ⇒ 没有可选项（不编造字段名）
                          </Text>
                        )}
                      </div>
                      <div>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          适用范围（scope；选项**逐字来自后端** source_ref.allowed_scopes，
                          不在闭集内的值后端 422 `binding_scope_unsupported`）
                        </Text>
                        <Select
                          id="field-binding-scope"
                          aria-label="适用范围"
                          style={{ width: '100%' }}
                          value={resolveScope}
                          onChange={setResolveScope}
                          options={fieldBindingAllowedScopes(resolveTarget).map((scope) => ({
                            value: scope,
                            label: scopeOptionLabel(scope),
                          }))}
                        />
                      </div>
                    </>
                  )}
                </Space>
              </div>
            )}
            {resolveAction === 'manual_ast_patch' && REVIEW_SOURCES.includes(String(resolveTarget.source)) && (
              <div>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  人工改判结论
                </Text>
                <Select
                  aria-label="人工改判结论"
                  style={{ width: '100%' }}
                  value={resolveVerdict}
                  onChange={setResolveVerdict}
                  options={[
                    { value: 'pass', label: 'pass' },
                    { value: 'fail', label: 'fail' },
                    { value: 'unverifiable', label: 'unverifiable' },
                  ]}
                />
              </div>
            )}
            {resolveAction === 'waive' && String(resolveTarget.source) === WAIVE_PAYLOAD_SOURCE && (
              <div data-testid="waive-payload">
                <Space direction="vertical" size={8} style={{ width: '100%' }}>
                  <Alert
                    type={waiveExpiryRequired ? 'warning' : 'info'}
                    showIcon
                    data-testid="waive-mode-hint"
                    message={
                      waiveMode === 'live'
                        ? '风险豁免的四要素 + 第 5 要素（有效期）：理由 / 范围 / 操作者 / 到期时间'
                        : waiveExpiryRequired
                          ? `风险豁免四要素：理由 / 范围 / 操作者 / 到期时间（${
                              waiveMode === 'loading'
                                ? '档位读取中 ⇒ 暂按从严必填'
                                : waiveScopeNeedsExpiry
                                  ? 'scope=rule_set 在所有档位都必填'
                                  : '读不到档位 ⇒ 从严必填'
                            }）`
                          : `风险豁免四要素：理由 / 范围 / 操作者 / 有效期（档位 ${waiveMode} ⇒ 可不设期限）`
                    }
                    description={waiveExpiryHint}
                  />
                  <div>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      {waiveMode === 'loading'
                        ? '档位读取中（rules.lifecycle_v2_mode）…'
                        : `档位来源：GET /api/rules/defect-summary（rule_set_id=${waiveRuleSetId(resolveTarget) ?? '—（未带 rule_set_id）'}）→ mode=${waiveMode}`}
                    </Text>
                  </div>
                  <div>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      适用范围（scope；**只提供后端真的认的两个值**——
                      后端只对 rule_set 显式落 scope，其余一律落回 finding）
                    </Text>
                    <Select
                      id="waive-scope"
                      aria-label="豁免适用范围"
                      style={{ width: '100%' }}
                      value={resolveWaiveScope}
                      onChange={setResolveWaiveScope}
                      options={WAIVE_SCOPE_OPTIONS.map((option) => ({
                        value: option.value,
                        label: option.label,
                      }))}
                    />
                  </div>
                  <div>
                    <Text type="secondary" style={{ fontSize: 12 }}>
                      到期时间（expires_at，{waiveExpiryRequired ? '**必填**' : '可选（留空 = 不设期限）'}）
                    </Text>
                    <DatePicker
                      id="waive-expires-at"
                      aria-label="豁免到期时间"
                      showTime
                      style={{ width: '100%' }}
                      value={resolveWaiveExpiresAt}
                      onChange={(value) => setResolveWaiveExpiresAt(value)}
                      placeholder={waiveExpiryRequired ? '必须晚于当前时间' : '留空 = 永久豁免（后端不要求）'}
                    />
                  </div>
                </Space>
              </div>
            )}
            {resolveAction === 'waive' && String(resolveTarget.source) !== WAIVE_PAYLOAD_SOURCE && (
              <Alert
                type="info"
                showIcon
                data-testid="waive-not-applicable"
                message="该来源的 waive 不走 waiver 通道：后端忽略 expires_at / scope"
                description="只有 rule_finding 的 waive 会写 FindingResolution(action='waive') 与 applicability（scope/expires_at）。本页因此**不为别的来源**收集这两个字段——收了也只是「写了没人读」的假数据。"
              />
            )}
            {resolveAction === 'edit_source' && (
              <div>
                <Text type="secondary" style={{ fontSize: 12 }}>
                  完整字段 JSON（④ 的写通道是既有人工修正 OCR 字段入口）
                </Text>
                <Input.TextArea
                  aria-label="字段 JSON"
                  rows={4}
                  value={resolveFields}
                  onChange={(event) => setResolveFields(event.target.value)}
                />
              </div>
            )}
            {actionError && <Alert type="error" showIcon message={actionError} />}
          </Space>
        )}
      </Modal>

      {/* ===== 整簇处置弹窗 ===== */}
      <Modal
        open={bulkCluster !== null}
        title={bulkCluster ? `整簇处置 · ${bulkCluster.cluster_key.slice(0, 8)}` : '整簇处置'}
        onCancel={() => setBulkCluster(null)}
        onOk={() => void submitBulk()}
        okText="提交整簇处置"
        confirmLoading={submitting}
        width={720}
        destroyOnClose
      >
        {bulkCluster && (
          <Space direction="vertical" size={10} style={{ width: '100%' }}>
            <Alert
              type="info"
              showIcon
              message={`后端前置条件：同 cluster / 同推荐动作 / 同风险等级 / 动作合法 / 全部 bulk_ready；任一条不符 ⇒ 409 且零写入`}
              description="提交成功后本页只刷新投影、**不逐条自动重验**（N 条会放大成 N 次写）：需要重验请用单条的「处置」（自带重验分档）或「重跑审查」。"
            />
            <div>
              <Text type="secondary" style={{ fontSize: 12 }}>
                勾选要处置的条目（可排除个例；少数派默认不勾选）
              </Text>
              <Checkbox.Group
                style={{ display: 'block' }}
                value={bulkSelected}
                onChange={(values) => setBulkSelected(values as string[])}
              >
                <Space direction="vertical" size={4}>
                  {bulkCluster.work_item_ids.map((id) => {
                    const minority = bulkCluster.minority_work_item_ids.includes(id)
                    return (
                      <Checkbox key={id} value={id}>
                        <Text code style={{ fontSize: 12 }}>
                          {id}
                        </Text>
                        {minority && (
                          <>
                            <Tag color="orange" style={{ marginLeft: 8 }}>
                              少数派
                            </Tag>
                            <Text type="secondary" style={{ fontSize: 12 }}>
                              勾选将导致后端 409（推荐动作/风险与簇众数不一致）
                            </Text>
                          </>
                        )}
                      </Checkbox>
                    )
                  })}
                </Space>
              </Checkbox.Group>
            </div>
            <div>
              <Text type="secondary" style={{ fontSize: 12 }}>
                动作（簇内共同允许动作，逐字）
              </Text>
              <Select
                aria-label="整簇动作"
                style={{ width: '100%' }}
                placeholder="请手动选择动作"
                value={bulkAction}
                onChange={setBulkAction}
                options={bulkCluster.common_actions.map((action) => ({
                  value: action,
                  label: `${ACTION_LABELS[action] || action}（${action}）`,
                }))}
              />
            </div>
            <div>
              <Text type="secondary" style={{ fontSize: 12 }}>
                事务口径（后端 bulk_mode）
              </Text>
              <Radio.Group value={bulkMode} onChange={(event) => setBulkMode(event.target.value)}>
                <Space direction="vertical" size={4}>
                  <Radio value="all_or_nothing">
                    all_or_nothing（默认）：前置条件全过才逐条写；①② 是真·单事务，④⑤⑥⑦
                    的既有写入口内部提交 ⇒ **atomic=false**，失败时前面已提交的条目**不可回滚**
                  </Radio>
                  <Radio value="best_effort">best_effort：逐条写，失败逐条上报（不中断）</Radio>
                </Space>
              </Radio.Group>
            </div>
            <div>
              <Text type="secondary" style={{ fontSize: 12 }}>
                整簇处置理由
              </Text>
              <Input.TextArea
                aria-label="整簇处置理由"
                rows={2}
                value={bulkRationale}
                onChange={(event) => setBulkRationale(event.target.value)}
              />
            </div>
            {bulkError !== null && <BulkErrorAlert error={bulkError} />}
          </Space>
        )}
      </Modal>
    </div>
  )
}

/** 409 的 `detail.details.items[]` 逐条渲染；事务口径**按 `atomic` 分派**（绝不替后端加"不可回滚"）。 */
function BulkErrorAlert({ error }: { error: unknown }) {
  const { items, atomic, committed } = bulkFailureDetails(error)
  return (
    <Alert
      type="error"
      showIcon
      message="整簇处置被拒（后端 409，未发生新的写入）"
      description={
        <Space direction="vertical" size={4} style={{ width: '100%' }}>
          <Text style={{ fontSize: 12 }}>{getErrorMessage(error)}</Text>
          {items.map((entry, index) => (
            <Text key={index} style={{ fontSize: 12 }}>
              · {String(entry.work_item_id ?? '（簇级）')} → {String(entry.reason ?? '')}
              {Array.isArray(entry.blockers) ? `（blockers: ${entry.blockers.join(', ')}）` : ''}
            </Text>
          ))}
          {atomic !== undefined && <Text style={{ fontSize: 12 }}>atomic={String(atomic)}</Text>}
          {/* 事务口径由后端的 atomic 决定：原子源（①②）中途失败 ⇒ 后端 message 已说"已整体回滚"，
              此处**不得**再加"不可回滚"（两句话会直接打架） */}
          {committed !== undefined &&
            (atomic === true ? (
              <Text type="secondary" style={{ fontSize: 12 }}>
                atomic=true：后端已整体回滚（success 0 条）——committed_before_failure=
                {String(committed)}，与后端 message 一致
              </Text>
            ) : atomic === false ? (
              <Text type="danger" style={{ fontSize: 12 }}>
                atomic=false：此前已提交 {String(committed)} 条，不可回滚（后端原文；非原子来源的既有
                写入口内部提交）
              </Text>
            ) : (
              <Text type="warning" style={{ fontSize: 12 }}>
                committed_before_failure={String(committed)}（后端未返回 atomic ⇒ 本页不判断能否回滚）
              </Text>
            ))}
        </Space>
      }
    />
  )
}
