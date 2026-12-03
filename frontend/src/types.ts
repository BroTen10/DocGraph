/** 共享 TypeScript 类型定义。 */

export type TenantRole = 'tenant_admin' | 'reviewer' | 'viewer'
export type UserRole = TenantRole | 'platform_admin'

export type Permission =
  | 'profile.read'
  | 'profile.update'
  | 'review.view'
  | 'review.execute'
  | 'rules.view'
  | 'rules.manage'
  | 'doc_types.view'
  | 'doc_types.manage'
  | 'graph.view'
  | 'graph.manage'
  | 'settings.read'
  | 'settings.update'
  | 'members.read'
  | 'members.manage'
  | 'audit.read'
  | 'platform.registrations.read'
  | 'platform.registrations.manage'
  | 'platform.tenants.read'
  | 'platform.tenants.manage'

export interface AuthUser {
  id: string
  name: string
  email: string
  phone_masked: string
  role: UserRole | null
}

export interface TenantInfo {
  id: string
  name: string
}

export interface AuthSessionResponse {
  message: string
  csrf_token: string
  user: AuthUser
  tenant: TenantInfo | null
  role: UserRole | null
  permissions: Permission[]
}

export interface ProfileUpdateResponse {
  message: string
  user: AuthUser
}

export interface RegisterTenantRequest {
  organization_name: string
  admin_name: string
  email: string
  phone: string
  password: string
  accept_terms: boolean
}

export interface RegisterTenantResponse {
  message: string
  status: string
}

export interface VerifyEmailResponse {
  message: string
  status: string
}

export interface ForgotPasswordResponse {
  message: string
}

export interface ResetPasswordResponse {
  message: string
}

export interface AcceptInviteResponse {
  message: string
}

export interface Member {
  id: string
  name: string
  email: string
  phone_masked: string
  role: TenantRole
  status: 'active' | 'disabled'
  joined_at: string | null
  created_at: string
  updated_at: string
}

export interface Invitation {
  id: string
  name: string
  email: string
  phone_masked: string
  role: TenantRole
  status: 'invited' | 'resent' | 'accepted' | 'revoked'
  expires_at: string | null
  created_at: string
}

export interface MemberListResponse {
  members: Member[]
  invitations: Invitation[]
}

export interface InviteMemberRequest {
  name: string
  email: string
  phone: string
  role: TenantRole
}

export interface MemberUpdateRequest {
  role?: TenantRole
  status?: 'active' | 'disabled'
}

export interface RevealedPhoneResponse {
  phone: string
}

export interface AuditLogItem {
  id: string
  actor_user_id: string | null
  action: string
  target_type: string | null
  target_id: string | null
  result: string | null
  metadata: Record<string, unknown>
  request_id: string | null
  ip: string | null
  created_at: string
}

export interface AuditLogListResponse {
  items: AuditLogItem[]
  total: number
  offset: number
  limit: number
}

export interface RegistrationReview {
  id: string
  organization_name: string
  admin_name: string
  email: string
  phone_masked: string
  status: string
  email_verified_at: string | null
  terms_accepted_at: string | null
  review_note: string | null
  rejection_reason: string | null
  created_at: string
}

export interface RegistrationListResponse {
  registrations: RegistrationReview[]
  total: number
}

export interface ReviewActionResponse {
  message: string
  tenant_id: string | null
  tenant_status: string | null
  admin_role: TenantRole | null
  status: string
}

export interface PlatformTenant {
  id: string
  name: string
  status: string
  approved_at: string | null
  created_at: string
  member_count: number
  admin_name: string | null
  admin_email: string | null
  admin_phone_masked: string | null
  admin_role: 'tenant_admin' | null
}

export interface TenantListResponse {
  tenants: PlatformTenant[]
  total: number
}

export interface TenantStatusResponse {
  id: string
  status: string
}

/** 规则集：多套规则、合同、图谱的命名空间 */
export interface RuleSet {
  id: string
  name: string
  description: string | null
  doc_types: string[]
  check_categories: string[]
  use_default_skill: boolean
  /** 默认业务场景键（对应内置场景知识包）；null = 未声明 */
  scenario: string | null
  is_default: boolean
  created_at: string
  updated_at: string
}

export interface RuleSetCreate {
  name: string
  description?: string
  doc_types?: string[]
  use_default_skill?: boolean
  scenario?: string | null
  is_default?: boolean
}

export interface RuleSetUpdate {
  name?: string
  description?: string
  doc_types?: string[]
  use_default_skill?: boolean
  scenario?: string | null
  is_default?: boolean
}

/** 可选业务场景（内置场景知识包，新增 YAML 包后自动出现） */
export interface RuleScenarioOption {
  key: string
  name: string
  description: string
  priority: number
}

export interface ContractBrief {
  id: string
  contract_no: string
  alias_list: string[]
  upload_time: string
  status: string
  file_count: number
  rule_set_id: string
}

export interface DocumentBrief {
  id: string
  file_name: string
  file_type: string
  doc_type: string
  is_required: boolean
  ocr_status: string
  ocr_confidence: number | null
  has_stamp: boolean | null
  extracted_fields: Record<string, unknown>
  /** OCR 识别的原始文本 */
  ocr_text: string | null
  /** OCR 文本行坐标（相对页面 0-1，扫描 PDF/图片定位用） */
  ocr_layout: OcrLayout
  /** 字段提取时间 */
  extracted_at: string | null
}

export interface OcrLayoutLine {
  text: string
  /** [left, top, right, bottom]，均为相对页面宽高的 0-1 比例 */
  bbox: [number, number, number, number]
}

export interface OcrLayoutPage {
  page: number
  lines: OcrLayoutLine[]
}

export interface OcrLayout {
  version?: number
  pages?: OcrLayoutPage[]
}

export interface ContractDetail extends ContractBrief {
  documents: DocumentBrief[]
  note: string | null
}

export interface ContractUploadResponse {
  contract_id: string
  contract_no: string
  alias_list: string[]
  file_count: number
  classified: Array<{
    file_name: string
    doc_type: string
    is_required: boolean
    file_type: string
  }>
  message: string
}

export interface DefectItem {
  type: string
  severity: 'error' | 'warning' | 'info'
  description: string
  rule_index?: number | null
  rule_code?: string | null
  related_rule_ids?: string[] | null
  related_rule_codes?: string[] | null
  /** 处理状态：resolved = 用户/系统已认可（确认规则即视为认可）；缺省 = 未处理 */
  resolution?: 'open' | 'resolved' | null
  /** 处理时间（ISO8601） */
  resolved_at?: string | null
  /** 处理来源：用户确认 / 导入自动确认 / 冲突消除 / 历史迁移 */
  resolved_by?: string | null
  /** 处理说明 */
  resolution_note?: string | null
}

export interface ConflictReport {
  total_defects: number
  by_severity: Record<string, number>
  defects: DefectItem[]
}

export interface ConflictItem {
  rule_ids: string[]
  rule_codes: string[]
  type: string
  severity: string
  description: string
}

export interface ConflictDetectionResponse {
  total_conflicts: number
  affected_rules: number
  conflicts: ConflictItem[]
  /** 检测完成度：任一分组失败时为 true，此时不会清除历史冲突 */
  total_groups: number
  failed_groups: number
  detection_incomplete: boolean
  cleared_rules: number
  warnings: string[]
}

export interface Rule {
  id: string
  rule_no: number
  rule_code: string
  doc_type: string | null
  check_category: string | null
  /** 业务场景标签：导入时写入的场景知识包键；null = 未声明场景 */
  scenario?: string | null
  rule_text: string
  tolerance: Record<string, unknown>
  enabled: boolean
  priority: number
  rule_set_id: string
  confidence: number | null
  status: string
  defects: DefectItem[]
  confirmed_at: string | null
  confirmed_by: string | null
  updated_at: string
  created_at: string
  structure?: Record<string, unknown> | null
  scope?: Record<string, unknown> | null
  intents?: string[]
  provenance?: Record<string, unknown> | null
}

// ---------------------------------------------------------------------------
// E6.4：规则四轴（内容 / 执行 / 缺陷 / waiver）的**手工镜像**
//
// 逐字镜像后端 `backend/app/schemas/rule.py` 与 `routers/rules.py`（零代码生成通道，
// 零新依赖），并由文件末的 `AssertSameKeys` 双向守卫钉住：任一侧多/少一个键 ⇒ `tsc -b` 失败。
//
// 三档位语义（后端 `rule_service.MODE_*`，逐字）：
// - `off`：逐字节旧行为（含"确认即把全部缺陷标记为 resolved"）；
// - `shadow`：写行为与 `off` 完全一致，只**加性**上报 `would_refuse[]`（只读判定）；
// - `live`：四轴生效；普通确认（`PUT` / `POST` / 批量 `/confirm`）一律不改轴字段。
//
// ⚠️ `would_refuse` **只在变更响应（`RuleMutationOut`）上**，不在 `RuleOut`（GET 列表）上
// —— 它是"本次写会被拒在哪"的**操作级**事实，不是资源表示的一部分（E6.4 复审裁决）。
// ---------------------------------------------------------------------------

/** 规则四轴档位（后端 `rules.lifecycle_v2_mode` 的解析结果；fail-closed 到 `off`）。 */
export type RuleAxesMode = 'off' | 'shadow' | 'live'

/** 409 载荷 `details.blocked[]` 的一条（只用既有字段，不含正文/思维链）。 */
export interface RuleBlockedDefect {
  rule_id: string | null
  rule_code: string | null
  type: string
  severity: string
  description: string
}

/**
 * `would_refuse[]` 的一条（**只读**上报）。
 *
 * `PUT` / `POST` 的变更响应只有 `code`/`keys`/`blocked` 三键；批量确认的上报多带
 * `rule_id`/`rule_code` 两个规则身份键（**可选**，不是所有上报都有）。
 */
export interface RuleWouldRefuse {
  code: string
  keys: string[]
  blocked: RuleBlockedDefect[]
  /** 仅批量确认的逐规则上报带这两键。 */
  rule_id?: string
  rule_code?: string
}

/** `POST` / `PUT` 的变更响应（`RuleMutationOut` = `RuleOut` + `would_refuse`）。 */
export interface RuleMutation extends Rule {
  would_refuse: RuleWouldRefuse[]
}

/** 三个轴的执行结果标签（`accept` / `execution` 响应里的 `axes`，逐字）。 */
export interface RuleAxisTags {
  content: string
  execution: string
  defects: string
}

/** `POST /api/rules/{rule_id}/accept` 的响应（轴①；幂等）。 */
export interface RuleAcceptResponse {
  success: boolean
  deprecated: boolean
  rule_id: string
  rule_code: string
  status: string
  confirmed_at: string | null
  confirmed_by: string | null
  /** `false` = 幂等命中（本次没有写任何字段）。 */
  changed: boolean
  axes: RuleAxisTags
}

/** `POST /api/rules/{rule_id}/execution` 的响应（轴②）。 */
export interface RuleExecutionResponse {
  success: boolean
  rule_id: string
  enabled: boolean
  changed: boolean
  mode: RuleAxesMode | string
  reason: string
  axes: RuleAxisTags
}

/** 旧批量确认的四个退役响应头（后端 `_deprecation_headers()` 逐字，键名大小写敏感）。 */
export interface RuleDeprecationHeaders {
  Deprecation: string
  Sunset: string
  Link: string
  Warning: string
}

/** `POST /api/rules/confirm`（**deprecated**）的响应；`live` 档该端点直接 409。 */
export interface RuleBatchConfirmResponse {
  success: boolean
  confirmed: number
  message: string
  deprecated: boolean
  deprecation: RuleDeprecationHeaders
  successors: string[]
  mode: RuleAxesMode | string
  would_refuse: RuleWouldRefuse[]
}

/**
 * `GET /api/rules/defect-summary`：各页签计数（规则条数，互斥且穷尽）+ E6.4 加性四键。
 *
 * `mode` / `shadow` / `published_version_*` 是**只读事实**：客户端据此决定
 * "缺陷计数是可操作项还是观察事实"（live 档下它是**观察事实**）。
 */
export interface RuleDefectSummary {
  total_rules: number
  healthy: number
  conflict: number
  error: number
  warning: number
  info: number
  mode: RuleAxesMode | string
  shadow: boolean
  published_version_id: string | null
  published_version_no: number | null
}

export interface RuleSnapshot {
  id: string
  snapshot_time: string
  rule_count: number
  graph_id: string | null
  node_count: number | null
  edge_count: number | null
  operator: string | null
  note: string | null
  rule_set_id: string
}

export interface RuleImportResponse {
  total: number
  imported: number
  skipped: number
  rules: Array<Record<string, unknown>>
  errors: string[]
  conflict_report: ConflictReport | null
  conflict_detected?: number
  new_doc_types?: string[]
  /** 本次导入新登记的检查项（默认待确认，需在「检查项」页处理） */
  new_check_categories?: string[]
  import_warnings?: string[]
  /** 本次解析实际使用的业务场景键；自定义场景通道（勾了 Skill）下为 null */
  scenario?: string | null
  /** 本次实际参与解析的 Skill 名称（按合并顺序，含系统预设） */
  applied_skills?: string[] | null
  source_coverage?: {
    expected_rows: number
    covered_rows: number
    missing_rows: string[]
    unexpected_rows: string[]
  } | null
}

export interface GraphNode {
  id: string | number
  name: string
  type: string
  properties: Record<string, unknown>
}

export interface GraphEdge {
  id: string | number
  source: string
  target: string
  type: string
  properties: Record<string, unknown>
}

export interface GraphData {
  graph_id: string
  nodes: GraphNode[]
  edges: GraphEdge[]
  node_count: number
  edge_count: number
  /** E3.2：版本化（V2）图谱只读——修改必须回到 Finding / Resolution / 新版本发布 */
  graph_read_only?: boolean
  /** E3.2：版本图所属的 RuleSetVersion（legacy 快照图为空） */
  version_id?: string | null
}

/** 批次 10 Phase D：图谱本体层（文档类型/检查意图/规则） */
export interface GraphOntology {
  graph_id: string
  doc_types: Array<{ name: string; props: Record<string, unknown>; fields: string[] }>
  check_intents: Array<{ name: string; props: Record<string, unknown>; rule_count: number }>
  rules: Array<{ name: string; props: Record<string, unknown> }>
}

/** 异步图谱构建任务状态 */
export interface GraphBuildTaskStatus {
  task_id: string
  status: 'running' | 'completed' | 'failed'
  progress: number
  stage: string
  operator: string
  auto_confirm_all: boolean
  started_at: string
  completed_at: string | null
  error: string | null
  messages: Array<{
    time: string
    level: 'info' | 'success' | 'warning' | 'error'
    stage: string
    message: string
  }>
  snapshot_id: string | null
  graph_id: string | null
  node_count: number
  edge_count: number
  rule_count: number
  auto_confirmed_count: number
  manual_pending_count: number
}

/** 规则文档导入响应 */
export interface RuleDocumentImportResponse {
  total: number
  imported: number
  skipped: number
  rules: Array<Record<string, unknown>>
  errors: string[]
  conflict_report: ConflictReport | null
  extracted_text_preview: string
  extracted_text_length: number
  source_filename: string
  import_warnings?: string[]
  source_coverage?: RuleImportResponse['source_coverage']
}

/** 异步导入任务状态与进度（前端轮询用） */
export interface ImportTask {
  task_id: string
  rule_set_id: string
  status: 'pending' | 'extracting' | 'parsing' | 'importing' | 'conflict' | 'done' | 'error'
  message: string
  file_name: string
  total_chunks: number
  parsed_chunks: number
  total_rules: number
  imported_rules: number
  import_errors: number
  conflict_total: number
  conflict_done: number
  conflict_found: number
  result: RuleImportResponse | null
  error: string | null
  created_at: string
  updated_at: string
}

/** 一次规则导入的持久记录（含 LLM 没解析出来的部分） */
export interface RuleImportRun {
  id: string
  rule_set_id: string
  file_name: string
  status: 'pending' | 'extracting' | 'parsing' | 'importing' | 'conflict' | 'done' | 'error'
  message: string
  total_chunks: number
  parsed_chunks: number
  total_rules: number
  imported_rules: number
  import_errors: number
  conflict_found: number
  errors: Array<{ index: number; reason: string }>
  warnings: string[]
  error: string | null
  created_at: string
  finished_at: string | null
}

export interface ReviewTaskSummary {
  id: string
  contract_id: string
  status: string
  progress: number
  stage: string | null
  start_time: string
  end_time: string | null
  error: string | null
  summary: {
    total?: number
    pass?: number
    fail?: number
    unverifiable?: number
  }
}

export interface ReviewTaskListItem {
  id: string
  contract_id: string
  contract_no: string | null
  status: string
  progress: number
  stage: string | null
  start_time: string
  end_time: string | null
  error: string | null
  summary: {
    total?: number
    pass?: number
    fail?: number
    unverifiable?: number
  }
}

export interface ReviewResultItem {
  id: string
  rule_id: string | null
  rule_text: string | null
  doc_type: string | null
  check_category: string | null
  doc_id: string | null
  doc_name: string | null
  /** 本条审查结果涉及的所有可打开原件（单文档规则 1 项，跨文件比对 2 项及以上） */
  related_docs?: Array<{
    doc_id: string
    file_name: string
    doc_type: string | null
  }>
  result: 'pass' | 'fail' | 'unverifiable'
  /** 批次 9：问题状态机（open/confirmed/fixed/closed）、严重度（high/medium/low）、偏离度、图谱实体关联 */
  status?: string
  status_history?: Array<{
    status: string
    at: string
    by?: string | null
    /** 后端自批次 9 起就写入的操作者显示名（此前前端类型缺这一项，补齐为**已存在**的事实）。 */
    by_name?: string | null
    note?: string | null
    /**
     * Task E6.5：调用方的动作串（收件箱动作名）**逐字**写入 `status_history` 末条。
     * 缺失 = 关闭路径未记录（前端**不做** action → 文案映射）。
     */
    action?: string | null
  }>
  severity?: 'high' | 'medium' | 'low' | null
  deviation?: { kind: 'percent' | 'days'; value?: number | null; abs?: number; src?: unknown; tgt?: unknown } | null
  graph_source?: string | null
  graph_target?: string | null
  /** 批次 10 Phase C：结果来源（graph/llm/legacy）与 LLM 置信度 */
  source?: string | null
  confidence?: number | null
  issue_desc: string | null
  detail: Record<string, unknown>
  suggestion: string | null
  /**
   * Task E6.5：后端给出的人工决策分类。
   * **只在 `exceptions.inbox_v2_mode != off` 时存在**（`off` ⇒ 键不存在，不是 `null`）；
   * `null` = 本条**不进人工队列**。前端**只**按它入队，绝不用 `result`/`severity` 自算。
   */
  escalation?: ReviewEscalation | null
}

/** Task E6.5：四类"需要人决策"的审查项（第五类 = 不入队，即 `null`）。 */
export type ReviewEscalationClass =
  | 'awaiting_evidence'
  | 'evidence_conflict'
  | 'judge_verification_failed'
  | 'human_override_required'

/** 一条结果行的人工决策分类（`class`/`source`/`reason_code` 均逐字来自后端）。 */
export interface ReviewEscalation {
  class: ReviewEscalationClass | string
  /** 收件箱的 8 值 source 之一（⑤⑥⑦）——两页同一身份空间。 */
  source: string
  reason_code: string
  /** 后端唯一判据：本档位下本条**是否允许**从本页改判（`false` ⇒ 只读）。 */
  writable: boolean
}

/** 队列计数与档位（后端 `summary.escalation`；前端**不自算**队列）。 */
export interface ReviewEscalationSummary {
  mode: string
  queue_size: number
  classes: Record<string, number>
  /** 适用范围可选项（值由后端下发，前端不维护第二份词表）。 */
  applicability_values: string[]
  /**
   * R7：legacy 缺件的账本**机读标记**（`absent_no_producer`）；页面据此渲染
   * "未入队 ≠ 已自动处理"的逐字说明（文案在前端：后端该模块的零业务词表守卫
   * 禁止模块级中文消息常量）。
   */
  ledger: string
  /** 未入队且 `result=unverifiable` 的行数（如实计数：未入队 ≠ 已自动处理）。 */
  unverifiable_not_queued: number
}

/** 审查结果汇总（既有四键 + Task E6.5 的队列计数，`off` 档无后者）。 */
export interface ReviewResultSummary {
  total?: number
  pass?: number
  fail?: number
  unverifiable?: number
  escalation?: ReviewEscalationSummary
}

export interface ReviewResultByRule {
  task_id: string
  results: ReviewResultItem[]
  summary: ReviewResultSummary
}

export interface ReviewResultByDoc {
  task_id: string
  docs: Array<{
    doc_id?: string
    file_name: string | null
    doc_type: string | null
    results: ReviewResultItem[]
  }>
  summary: ReviewResultSummary
}

export interface DocTypeMeta {
  name: string
  stamp_required: string | null
  key_fields: string[]
  aliases?: string[]
  business_meaning: string | null
  has_sample: boolean
}

export interface ConstantsResponse {
  doc_types: DocTypeMeta[]
  check_categories: string[]
  /** 批次 3-5：齐套性检查项名称由后端单源下发 */
  completeness_category?: string
}

/** OCR 任务:单文档或合同级批量 */
export interface OcrTask {
  id: string
  rule_set_id: string
  scope: 'single_doc' | 'contract_batch'
  doc_id: string | null
  contract_id: string | null
  status: 'pending' | 'running' | 'completed' | 'failed'
  progress: number
  stage: string | null
  total_count: number
  done_count: number
  success_count: number
  failed_count: number
  failures: Array<{ doc_id: string; file_name: string; error: string }>
  /** 一期:本次识别的生效快照(使用的增强点与提示词口径,profile=type 表示走了增强点) */
  applied_config?: {
    profile?: 'type' | 'base'
    doc_types?: Record<
      string,
      {
        base_fields?: string[]
        extra_fields?: string[]
        instructions?: string | null
        field_list?: string[]
      }
    >
  }
  start_time: string
  end_time: string | null
  error: string | null
  created_at: string
}

/** OCR 任务精简版(列表用) */
export interface OcrTaskBrief {
  id: string
  scope: 'single_doc' | 'contract_batch'
  contract_id: string | null
  status: 'pending' | 'running' | 'completed' | 'failed'
  progress: number
  stage: string | null
  total_count: number
  done_count: number
  success_count: number
  failed_count: number
  start_time: string
  end_time: string | null
}

/** 三态结果颜色映射。 */
export const RESULT_COLOR: Record<string, string> = {
  pass: 'green',
  fail: 'red',
  unverifiable: 'gold',
}

export const RESULT_LABEL: Record<string, string> = {
  pass: '通过',
  fail: '不通过',
  unverifiable: '无法核验',
}

/**
 * 批次 9：**业务问题状态**轴（存储词表 open/confirmed/fixed/closed）的中文标签。
 *
 * Task E6.5 / Q4 的裁决：**不改存储词表**、零迁移，展示层做 1:1 标签
 * （`confirmed → 已受理`、`closed → 已关闭`）。需求书的 `acknowledged` /
 * `verified_closed` **本轮不出现**——没有可如实映射的数据，硬映射就是撒谎；
 * 尤其**绝不**把 `closed` 显示成"已验证关闭"（`closed` 无法区分 pass 默认关闭与 waive）。
 */
export const ISSUE_STATUS_LABEL: Record<string, string> = {
  open: '打开',
  confirmed: '已受理',
  fixed: '已修复',
  closed: '已关闭',
}

/** 批次 9：问题严重度颜色与文案。 */
export const SEVERITY_COLOR: Record<string, string> = {
  high: 'red',
  medium: 'orange',
  low: 'blue',
}

export const SEVERITY_LABEL: Record<string, string> = {
  high: '高',
  medium: '中',
  low: '低',
}

// ============ 规则解析 Skill 类型 ============

export interface RuleParseSkillContent {
  prompt_instructions: string[]
  field_mappings: Record<string, Record<string, string>>
  defaults: Record<string, unknown>
  validations: Array<{ field: string; rule: string; severity?: string; message?: string }>
  text_preprocessing: Array<{ type: string; pattern?: string; replacement?: string; extraction?: string; description?: string }>
  term_normalization: Record<string, string[]>
  domain_context: { glossary?: Record<string, string>; common_patterns?: string[] }
}

export interface RuleParseSkill {
  id: string
  rule_set_id: string | null
  parent_id: string | null
  name: string
  description: string | null
  is_builtin: boolean
  /** 场景键：null = 通用解析契约（所有场景生效）；非 null = 仅该场景生效 */
  scenario?: string | null
  enabled: boolean
  priority: number
  content: RuleParseSkillContent
  content_yaml: string
  version: number
  created_at: string
  updated_at: string
}

export interface RuleParseSkillCreate {
  name: string
  description?: string
  enabled?: boolean
  priority?: number
  content_yaml?: string
  content?: RuleParseSkillContent
}

export interface RuleParseSkillUpdate {
  name?: string
  description?: string
  enabled?: boolean
  priority?: number
  content_yaml?: string
  content?: RuleParseSkillContent
}

export interface SkillLearnRequest {
  rule_id?: string
  skill_id?: string
  before: Record<string, unknown>
  after: Record<string, unknown>
  note?: string
}

export interface SkillLearnResponse {
  success: boolean
  skill: RuleParseSkill
  added_instructions: string[]
}

export interface SkillConsolidateResponse {
  success: boolean
  skill: RuleParseSkill
  /** 归并摘要：before=归并前条数、after=归并后条数、ledger_used=用到的修正条数、note=模型说明 */
  summary: { before: number; after: number; ledger_used: number; note: string }
}

// ============ 文档类型管理 ============

export interface DocTypeItem {
  id: string
  name: string
  description: string | null
  key_fields: string[]
  aliases: string[]
  field_aliases?: Record<string, unknown>
  stamp_required: string | null
  business_meaning: string | null
  /** 一期 OCR 增强点:类型专属抽取指令(追加到该类型的 OCR 提示词) */
  ocr_extract_instructions?: string | null
  /** 一期 OCR 增强点:备注内关键字段清单(以「备注-」开头) */
  ocr_extra_fields?: string[]
  has_sample: boolean
  source: string
  status: string
  created_at: string | null
  updated_at: string | null
}

export interface DocTypeListResponse {
  doc_types: DocTypeItem[]
  total: number
  pending_count: number
}

export interface DocTypeCreate {
  name: string
  description?: string
  key_fields?: string[]
  // Task E2.6：别名是全局知识，入参契约不再接受（后端传了即 422）；
  // 只读展示见 DocTypeItem.aliases / field_aliases。
  stamp_required?: string | null
  business_meaning?: string
  ocr_extract_instructions?: string | null
  ocr_extra_fields?: string[]
  source?: string
}

export interface DocTypeUpdate {
  name?: string
  description?: string
  key_fields?: string[]
  // Task E2.6：别名入参已收口（传了即 422）
  stamp_required?: string | null
  business_meaning?: string
  ocr_extract_instructions?: string | null
  ocr_extra_fields?: string[]
}

/** 某文档类型的 OCR 增强点与最终字段清单(基础字段 + 备注类补充字段) */
export interface OcrProfileItem {
  doc_type: string
  base_fields: string[]
  extra_fields: string[]
  instructions: string | null
  field_list: string[]
}

export interface AnalyzeSampleResult {
  detected_name: string
  description: string
  key_fields: string[]
  stamp_required: string | null
  business_meaning: string
}

// ============ 系统设置 ============

/** 设置项渲染类型；前端只按 kind 做通用渲染，不对具体 key 写分支 */
export type SettingsKind = 'text' | 'number' | 'boolean' | 'mode' | 'list'

/** 四态模式（off → shadow → canary → on）的一个候选项 */
export interface SettingsOption {
  /** 提交给后端的值 */
  value: string
  /** 展示文案 */
  label: string
  /** 选中后的补充说明（例如 shadow 的副作用边界） */
  hint?: string
}

/** 后端拒收的设置项：本次值未生效，按原值保留，前端必须提示 */
export interface RejectedSetting {
  key: string
  /** 原因码，如 invalid_value / not_allowed */
  reason: string
  /** 被拒值的摘要，便于定位 */
  value_preview?: string
}

export interface SettingsItem {
  key: string
  label: string
  group: string
  description: string
  /**
   * 渲染类型。后端可能先于前端注册新的 kind，因此这里不是封闭联合：
   * 遇到本版本不认识的 kind 时降级为"只展示不可编辑 + 保存"，而不是崩溃。
   */
  kind: SettingsKind | (string & {})
  value: unknown
  is_default: boolean
  /** kind==='mode' 的候选值，顺序固定 off/shadow/canary/on（后端元数据） */
  options?: SettingsOption[]
  /** kind==='list' 的元素语义，决定 placeholder 文案 */
  item_kind?: 'tenant_id' | 'rule_set_id' | (string & {})
  /** kind==='list'：留空表示什么（如"不限制"） */
  empty_means?: string
  /** kind==='number' 的取值范围；元数据缺失时保持宽松，不阻塞旧设置项 */
  min?: number
  max?: number
  step?: number
  unit?: string
  /** 风险级别；high 表示该开关会打开实验链路 */
  risk?: 'high' | 'medium' | 'none'
  /** 该模式的租户/规则集 allowlist 设置键，便于 UI 关联展示 */
  scope_allowlist_key?: string
  /** 退役条件：达到后删除该开关与旧链路 */
  retire_condition?: string
}

export interface SettingsResponse {
  settings: SettingsItem[]
  /** 后端拒收的项；前端必须提示，不得静默丢弃 */
  rejected?: RejectedSetting[]
}

export interface PromptOptimizeResult {
  key: string
  suggested: string
  reasoning: string
  error?: string
}

export interface NewDocTypeInfo {
  name: string
  id: string | null
  is_new: boolean
}

export interface DetectNewTypesResponse {
  new_types: NewDocTypeInfo[]
  total: number
}

/**
 * 版本信息：后端 `GET /api/version` 与前端构建期 `__BUILD_INFO__` 共用同一结构，
 * 便于把"本机开发环境"与"服务器正式环境"放在一起对比。
 */
export interface BuildInfo {
  /** 来源：backend | frontend */
  kind: string
  name: string
  /** 人类版本号，来自仓库根 VERSION 文件 */
  version: string
  /** 版本号 + 提交 + dirty，如 0.3.0+4b00ac1.dirty */
  label: string
  /** git describe 输出，如 v0.2.0-36-g4b00ac1 */
  describe: string | null
  /** 最近一次发版 tag */
  tag?: string | null
  /** 短提交号（7 位） */
  commit: string | null
  /** 完整提交号（后端 runtime-git 时提供） */
  commit_full?: string | null
  /** 提交时间（ISO 8601） */
  commit_date?: string | null
  branch: string | null
  /** 工作区是否有未提交改动；无法判断时为 null */
  dirty: boolean | null
  /** dev=从 git 工作区运行；prod=deploy.sh 构建的镜像；unknown=都没有 */
  build_env: string
  /** 构建时间（ISO 8601）；本机开发时前端值等于 dev server 启动时间 */
  built_at: string | null
  /** 版本信息来源：build-args | runtime-git | version-file | unknown */
  source: string
}

/** 检查项（检查意图）注册表条目 */
export interface CheckIntentItem {
  id: string
  /** 本条状态/别名所属的规则集；规范概念本身仍为租户级共享。 */
  rule_set_id?: string | null
  name: string
  description: string | null
  aliases: string[]
  sort_order: number
  /** seed=内置 / rule_import=规则导入发现 / manual=人工创建 */
  source: string
  /** active=已确认 / pending_review=待确认 / rejected=已合并或弃用 */
  status: string
  /** 被多少条规则使用 */
  rule_count: number
  created_at?: string | null
  updated_at?: string | null
}

export interface CheckIntentCreate {
  name: string
  description?: string | null
  // Task E2.6：别名入参已收口（传了即 422）；只读展示见 CheckIntentItem.aliases
  sort_order?: number
  status?: string
}

export interface CheckIntentUpdate {
  name?: string
  description?: string | null
  sort_order?: number
  status?: string
}

// ============================================================================
// 例外收件箱（Task E6.1 后端契约的**手工镜像**；Task E6.2 前端消费）
//
// 为什么手工镜像：后端没有 OpenAPI 代码生成通道（零新依赖），且 `revalidate`
// 端点在 HEAD 上**没有 `response_model`**（`rerun` 直接 `JSONResponse(202)`）⇒
// 前端只能镜像 + 用「fixture 键集合守卫」兜住漂移（见文件末的运行时键集与
// 编译期 `AssertKeys`）。
//
// 后端事实（`backend/app/schemas/exception_inbox.py` 逐字）：
// - 九字段**取不到即 `null`**（`attempt_count` 全源为 `null`：Finding 列无写者）；
// - `counts_exact` **恒 `false`**（纯投影无法跨源精确计数，每源 top-K=200）；
// - `allowed_actions` 是**每源闭集**（后端在分派前做 `not in allowed_actions ⇒ 422`），
//   前端**不得**发明后端不认的动作（红线 1）。
// ============================================================================

/** 八个 source 值（后端 `WORK_ITEM_SOURCES` 闭集，逐字对齐）。 */
export type ExceptionWorkItemSource =
  | 'rule_finding'
  | 'ontology_collision'
  | 'field_binding_conflict'
  | 'evidence_conflict'
  | 'review_evidence_gap'
  | 'review_manual_review'
  | 'review_judge_challenged'
  | 'knowledge_promotion_failure'

/** 每源读取状态（后端 `SOURCE_STATUS_*`）。`no_producer` = 生产者根本不存在，**不是"没问题"**。 */
export type ExceptionSourceStatus = 'ok' | 'empty' | 'unavailable' | 'no_producer'

/** 三档重验（后端 `REVALIDATE_MODES`）。 */
export type ExceptionRevalidateMode = 'projection' | 'deterministic' | 'rerun'

/** 一条 Work Item（镜像 `WorkItemOut`：九字段 + 身份 + provenance + 派生待办）。 */
export interface ExceptionWorkItem {
  work_item_id: string
  schema_version: string
  source: ExceptionWorkItemSource | string
  subject_token: string
  reason_code: string
  /** **全源为 `null`**（无写者）⇒ UI 渲染"—（无写者）"，绝不显示 0。 */
  attempt_count: number | null
  source_ref: Record<string, unknown>
  candidates: Array<Record<string, unknown>>
  confidence_gap: number | null
  impact_summary: Record<string, number> | null
  recommended_action: string | null
  bulkable: boolean | null
  risk_level: string | null
  /** 逐字段 provenance：`row` / `derived:<判据>` / `unavailable:<原因>`（原样字符串）。 */
  provenance: Record<string, string>
  /** 后端允许的动作集合，**逐字**（写路径 `not in allowed_actions ⇒ 422`）。 */
  allowed_actions: string[]
  cluster_key: string
  cluster_origin: string
  blocking: boolean
  /** 派生值：**前端绝不自算**，一律用后端值。 */
  bulk_ready: boolean
  bulk_blockers: string[]
  related_work_item_ids: string[]
  sort_at: string | null
}

/** 一个"一次决策"单元（镜像 `ClusterOut`；同 `cluster_key`）。 */
export interface ExceptionCluster {
  cluster_key: string
  sources: string[]
  reason_codes: string[]
  doc_types: string[]
  /** 簇内条目数（**前端文案取此值**，不自算）。 */
  size: number
  blocking_count: number
  recommended_action: string | null
  risk_level: string | null
  minority_work_item_ids: string[]
  bulk_ready: boolean
  bulk_blockers: string[]
  common_actions: string[]
  work_item_ids: string[]
  source_owned: boolean
}

/** 单源读取报告（镜像 `SourceReportOut`；读失败只降级该源并显式上报）。 */
export interface ExceptionSourceReport {
  source: ExceptionWorkItemSource | string
  status: ExceptionSourceStatus | string
  /** 该源投影进收件箱的条目数（**不得跨源求和当总数**）。 */
  items: number
  /** 该源扫过的行数。 */
  scanned: number
  truncated: boolean
  read_error: string | null
  reason_code: string | null
  detail: Record<string, unknown>
}

/** 列表响应（镜像 `InboxListResponse`）。 */
export interface ExceptionInboxListResponse {
  items: ExceptionWorkItem[]
  clusters: ExceptionCluster[]
  sources: ExceptionSourceReport[]
  /** 恒 `false`：本次是**投影**，不是精确计数。 */
  counts_exact: boolean
  truncated_sources: string[]
  /** "需人决策数"取此值（本页只渲染前 `limit` 条）。 */
  total_projected: number
  next_cursor: string | null
  snapshot_at: string
  generated_at: string
  mode: string
  shadow: boolean
  notes: string[]
}

/** 详情响应（镜像 `InboxDetailResponse`）。 */
export interface ExceptionInboxDetailResponse {
  item: ExceptionWorkItem
  cluster: ExceptionCluster | null
  cluster_size: number
  counts_exact: boolean
  mode: string
  shadow: boolean
}

/** 处置请求（镜像 `ResolveRequest`；`extra="forbid"`，只传有值的字段）。 */
export interface ExceptionResolveRequest {
  action: string
  rationale?: Record<string, unknown>
  source_ref?: Record<string, unknown> | null
  fields?: Record<string, unknown> | null
  verdict?: 'pass' | 'fail' | 'unverifiable' | null
  patch?: Record<string, unknown>
  validation?: Record<string, unknown>
  reason_code?: string | null
  canonical?: string | null
  /**
   * ③ `provide_term` 的规范字段选择器（E6.3 C2 契约；与 `canonical` 二选一）。
   *
   * 只接受 `source_ref.rule_fields` 里的冲突字段；**不是**别名字段（Q7 第四层面枚举）。
   */
  rule_field?: string | null
  scope?: string | null
  expires_at?: string | null
  has_stamp?: boolean | null
  update_has_stamp?: boolean
}

/** 处置响应（镜像 `ResolveResponse`）。 */
export interface ExceptionResolveResponse {
  work_item_id: string
  source: string
  action: string
  status: string
  reason_code: string | null
  resolution_id: string | null
  dispatched: Array<Record<string, unknown>>
  detail: Record<string, unknown>
  failed: Array<Record<string, unknown>>
  retryable: boolean
  shadow: boolean
}

/** 批量处置请求（镜像 `BulkResolveRequest`；`all_or_nothing` 是后端默认）。 */
export interface ExceptionBulkResolveRequest {
  work_item_ids: string[]
  action: string
  rationale?: Record<string, unknown>
  payload?: Record<string, unknown>
  bulk_mode?: 'all_or_nothing' | 'best_effort'
}

/** 批量处置响应：与单条同形（镜像 `ResolveResponse`）。 */
export type ExceptionBulkResolveResponse = ExceptionResolveResponse

/** 重验里的编译阶段行（`_stage_rows`）。 */
export interface ExceptionRevalidateStage {
  stage?: string
  status?: string
  candidate_id?: string | null
  reason_code?: string | null
}

/**
 * 重验响应（三档**联合**）：后端 HEAD 上**没有 `response_model`**（`rerun` 直接 202），
 * 因此**所有字段一律可选**，读取处必须做存在性判断（绝不假定字段存在）。
 */
export interface ExceptionRevalidateResponse {
  work_item_id?: string
  source?: string
  mode?: ExceptionRevalidateMode | string
  /** projection: `present` / `absent`；deterministic: `validated`；rerun: `accepted`。 */
  status?: string
  // ---- projection ----
  item?: ExceptionWorkItem | null
  cluster?: ExceptionCluster | null
  writes?: unknown[]
  llm_calls?: number
  // ---- deterministic ----
  attempt?: number
  run_status?: string
  errors?: number
  warnings?: number
  error_codes?: string[]
  candidate_id?: string | null
  stage_rows?: ExceptionRevalidateStage[]
  failed_stages?: ExceptionRevalidateStage[]
  field_validation_status?: string | null
  field_validation_carried_from?: unknown
  /** `false` ⇒ "验证失败不能进入 accepted"：Finding 回 `open`、候选降级。 */
  passed?: boolean
  resolution_id?: string | null
  /** `not_applicable` / `passed` / `failed`（HEAD 上**不会**出现 `pending`）。 */
  validation_status?: string
  finding_status?: string
  reopened?: boolean
  /** `finding_not_closed` ⇒ **未打回**（必须如实显示，不能笼统说"已打回"）。 */
  reopen_skipped?: string
  candidate_demoted?: boolean
  undo_resolution_id?: string
  // ---- rerun（202 Accepted：新任务已建，结果不在本响应内）----
  review_task_id?: string
  note?: string
}

/** 重验请求（镜像 `RevalidateRequest`；`extra="forbid"`）。 */
export interface ExceptionRevalidateRequest {
  mode?: ExceptionRevalidateMode
  force?: boolean
  reason?: string
}

/** 客户端把 2xx 状态码一并返回（`rerun` 的 202 与 200 语义不同，不能都当"已完成"）。 */
export interface ExceptionApiResult<T> {
  httpStatus: number
  data: T
}

/** 审计事件（镜像 `AuditEventOut`）。 */
export interface ExceptionAuditEvent {
  at: string | null
  channel: string
  action: string | null
  actor_user_id: string | null
  target_type: string | null
  target_id: string | null
  result: string | null
  detail: Record<string, unknown>
}

/** 审计历史（镜像 `AuditHistoryResponse`；`counts_exact` 恒 `false`）。 */
export interface ExceptionAuditHistoryResponse {
  work_item_id: string
  source: string
  counts_exact: boolean
  unified_action_prefix: string
  events: ExceptionAuditEvent[]
  channels: Record<string, unknown>
}

// ---------------------------------------------------------------------------
// 本体候选治理面（Task E6.3 C4：逐字镜像后端 `routers/ontology_candidates.py`）
// ---------------------------------------------------------------------------

/**
 * 本体候选的人工动作闭集（E6.3：3 → 5）。
 *
 * 逐字镜像后端 `ONTOLOGY_RESOLUTION_ACTIONS`；按钮/选项集合一律来自响应里的
 * `allowed_actions`（不在集合内 ⇒ 后端 422），本类型只用于**请求体**的类型约束。
 */
export type OntologyResolutionAction =
  | 'undo'
  | 'provide_term'
  | 'new_provisional'
  | 'reject'
  | 'request_sample'

/**
 * 候选行只读视图（逐字镜像 `OntologyCandidateOut`）。
 *
 * E6.3 C3 的三个**服务端算出**字段：
 * - `allowed_actions`：该状态下合法且可达的动作闭集（前端按钮**逐字**取它）；
 * - `recommended_canonical`：召回清单里的推荐规范名（`null` = 没有可用候选，不编造）；
 * - `mode` / `shadow`：本租户编译档（`off`/`shadow`/`live`）；`shadow` ⇒ 只读。
 */
export interface OntologyCandidate {
  id: string
  kind: string
  owner_name: string
  observed_name: string
  normalized_name: string
  status: string
  matched_canonical: string | null
  confidence: number
  confidence_gap: number | null
  basis: string
  recall_components: Record<string, unknown>
  recall_candidates: Array<Record<string, unknown>>
  evidence: Array<Record<string, unknown>>
  observation_count: number
  distinct_source_count: number
  collision_count: number
  tombstone_hits: number
  alias_written: boolean
  promoted_alias: string | null
  source_kind: string
  source_ref: string | null
  confidence_version: string
  last_run_id: string | null
  resolution_id: string | null
  resolution_action: string | null
  resolver_type: string | null
  resolver_id: string | null
  rationale: Record<string, unknown>
  observed_at: string | null
  escalated_at: string | null
  resolved_at: string | null
  allowed_actions: string[]
  recommended_canonical: string | null
  mode: string
  shadow: boolean
}

/** 候选列表信封（镜像 `OntologyCandidateListResponse`；空列表也带档位）。 */
export interface OntologyCandidateListResponse {
  candidates: OntologyCandidate[]
  total: number
  escalated: number
  mode: string
  shadow: boolean
}

/**
 * 本体裁决请求（镜像 `OntologyResolutionRequest`，`extra="forbid"`）。
 *
 * **绝不接受裸别名清单**：人只给结论（动作 + 规范名/理由），数据变更由服务生成。
 */
export interface OntologyResolutionRequest {
  action: OntologyResolutionAction
  canonical?: string | null
  reason?: string
  resolver_id?: string | null
}

/** 本体裁决响应（镜像 `OntologyResolutionResponse`；② 的撤销唯一真实通道）。 */
export interface OntologyResolutionResponse {
  candidate: OntologyCandidate
  action: string
  status: string
  canonical: string | null
  removed: string[]
  resolution_id: string | null
  /** `request_sample` 的累计请求次数（零知识资产写入；`status` 不变）。 */
  sample_request_count: number | null
  mode: string
  shadow: boolean
}

// ---------------------------------------------------------------------------
// 契约守卫：运行时键集合（TS 类型擦除后仍可断言）+ 编译期双向键对齐
// ---------------------------------------------------------------------------

export const EXCEPTION_WORK_ITEM_KEYS = [
  'work_item_id',
  'schema_version',
  'source',
  'subject_token',
  'reason_code',
  'attempt_count',
  'source_ref',
  'candidates',
  'confidence_gap',
  'impact_summary',
  'recommended_action',
  'bulkable',
  'risk_level',
  'provenance',
  'allowed_actions',
  'cluster_key',
  'cluster_origin',
  'blocking',
  'bulk_ready',
  'bulk_blockers',
  'related_work_item_ids',
  'sort_at',
] as const

export const EXCEPTION_CLUSTER_KEYS = [
  'cluster_key',
  'sources',
  'reason_codes',
  'doc_types',
  'size',
  'blocking_count',
  'recommended_action',
  'risk_level',
  'minority_work_item_ids',
  'bulk_ready',
  'bulk_blockers',
  'common_actions',
  'work_item_ids',
  'source_owned',
] as const

export const EXCEPTION_SOURCE_REPORT_KEYS = [
  'source',
  'status',
  'items',
  'scanned',
  'truncated',
  'read_error',
  'reason_code',
  'detail',
] as const

export const EXCEPTION_INBOX_LIST_KEYS = [
  'items',
  'clusters',
  'sources',
  'counts_exact',
  'truncated_sources',
  'total_projected',
  'next_cursor',
  'snapshot_at',
  'generated_at',
  'mode',
  'shadow',
  'notes',
] as const

export const EXCEPTION_INBOX_DETAIL_KEYS = [
  'item',
  'cluster',
  'cluster_size',
  'counts_exact',
  'mode',
  'shadow',
] as const

export const EXCEPTION_RESOLVE_RESPONSE_KEYS = [
  'work_item_id',
  'source',
  'action',
  'status',
  'reason_code',
  'resolution_id',
  'dispatched',
  'detail',
  'failed',
  'retryable',
  'shadow',
] as const

export const EXCEPTION_AUDIT_EVENT_KEYS = [
  'at',
  'channel',
  'action',
  'actor_user_id',
  'target_type',
  'target_id',
  'result',
  'detail',
] as const

export const EXCEPTION_AUDIT_HISTORY_KEYS = [
  'work_item_id',
  'source',
  'counts_exact',
  'unified_action_prefix',
  'events',
  'channels',
] as const

/** ③ 处置请求（镜像 `ResolveRequest`）的字段名 —— 写侧面的**请求 DTO 面**（Q7 第四层）。 */
export const EXCEPTION_RESOLVE_REQUEST_KEYS = [
  'action',
  'rationale',
  'source_ref',
  'fields',
  'verdict',
  'patch',
  'validation',
  'reason_code',
  'canonical',
  'rule_field',
  'scope',
  'expires_at',
  'has_stamp',
  'update_has_stamp',
] as const

/**
 * **本体注册表**的四个写 DTO 面（Task E2.6 去字段后的现状；Q7 第四层要一起扫）。
 *
 * 这四个面是"人手写别名表"的旧入口，E2.6 已把别名字段从 DTO 删净（传了即 422）；
 * 本数组让前端侧也能机械断言"它们至今没有别名字段"。
 */
export const DOC_TYPE_CREATE_KEYS = [
  'name',
  'description',
  'key_fields',
  'stamp_required',
  'business_meaning',
  'ocr_extract_instructions',
  'ocr_extra_fields',
  'source',
] as const

export const DOC_TYPE_UPDATE_KEYS = [
  'name',
  'description',
  'key_fields',
  'stamp_required',
  'business_meaning',
  'ocr_extract_instructions',
  'ocr_extra_fields',
] as const

export const CHECK_INTENT_CREATE_KEYS = ['name', 'description', 'sort_order', 'status'] as const

export const CHECK_INTENT_UPDATE_KEYS = ['name', 'description', 'sort_order', 'status'] as const

// ---- 本体候选治理面（Task E6.3 C4）：键集合逐字对齐后端 pydantic ----

export const ONTOLOGY_CANDIDATE_KEYS = [
  'id',
  'kind',
  'owner_name',
  'observed_name',
  'normalized_name',
  'status',
  'matched_canonical',
  'confidence',
  'confidence_gap',
  'basis',
  'recall_components',
  'recall_candidates',
  'evidence',
  'observation_count',
  'distinct_source_count',
  'collision_count',
  'tombstone_hits',
  'alias_written',
  'promoted_alias',
  'source_kind',
  'source_ref',
  'confidence_version',
  'last_run_id',
  'resolution_id',
  'resolution_action',
  'resolver_type',
  'resolver_id',
  'rationale',
  'observed_at',
  'escalated_at',
  'resolved_at',
  'allowed_actions',
  'recommended_canonical',
  'mode',
  'shadow',
] as const

export const ONTOLOGY_CANDIDATE_LIST_KEYS = [
  'candidates',
  'total',
  'escalated',
  'mode',
  'shadow',
] as const

export const ONTOLOGY_RESOLUTION_REQUEST_KEYS = [
  'action',
  'canonical',
  'reason',
  'resolver_id',
] as const

export const ONTOLOGY_RESOLUTION_RESPONSE_KEYS = [
  'candidate',
  'action',
  'status',
  'canonical',
  'removed',
  'resolution_id',
  'sample_request_count',
  'mode',
  'shadow',
] as const

/** 双向键对齐断言：任一侧多/少一个键 ⇒ 该类型退化为 `never` ⇒ `tsc -b` 失败。 */
type AssertSameKeys<T, K extends readonly string[]> = [keyof T] extends [K[number]]
  ? [K[number]] extends [keyof T]
    ? true
    : never
  : never

// ---- E6.4 规则四轴面（逐字镜像后端 schemas/rule.py + routers/rules.py） ----

/** `RuleOut` 的字段名（GET 列表 / 创建 / 更新的资源表示）。 */
export const RULE_KEYS = [
  'id',
  'rule_no',
  'rule_code',
  'doc_type',
  'check_category',
  'scenario',
  'rule_text',
  'tolerance',
  'enabled',
  'priority',
  'rule_set_id',
  'confidence',
  'status',
  'defects',
  'confirmed_at',
  'confirmed_by',
  'updated_at',
  'created_at',
  'structure',
  'scope',
  'intents',
  'provenance',
] as const

/** `RuleMutationOut` = `RuleOut` + `would_refuse`（**只在变更响应上**）。 */
export const RULE_MUTATION_KEYS = [...RULE_KEYS, 'would_refuse'] as const

export const RULE_WOULD_REFUSE_KEYS = [
  'code',
  'keys',
  'blocked',
  'rule_id',
  'rule_code',
] as const

export const RULE_BLOCKED_DEFECT_KEYS = [
  'rule_id',
  'rule_code',
  'type',
  'severity',
  'description',
] as const

export const RULE_AXIS_TAGS_KEYS = ['content', 'execution', 'defects'] as const

export const RULE_ACCEPT_RESPONSE_KEYS = [
  'success',
  'deprecated',
  'rule_id',
  'rule_code',
  'status',
  'confirmed_at',
  'confirmed_by',
  'changed',
  'axes',
] as const

export const RULE_EXECUTION_REQUEST_KEYS = ['enabled'] as const

export const RULE_EXECUTION_RESPONSE_KEYS = [
  'success',
  'rule_id',
  'enabled',
  'changed',
  'mode',
  'reason',
  'axes',
] as const

export const RULE_DEPRECATION_HEADER_KEYS = [
  'Deprecation',
  'Sunset',
  'Link',
  'Warning',
] as const

export const RULE_BATCH_CONFIRM_RESPONSE_KEYS = [
  'success',
  'confirmed',
  'message',
  'deprecated',
  'deprecation',
  'successors',
  'mode',
  'would_refuse',
] as const

export const RULE_DEFECT_SUMMARY_KEYS = [
  'total_rules',
  'healthy',
  'conflict',
  'error',
  'warning',
  'info',
  'mode',
  'shadow',
  'published_version_id',
  'published_version_no',
] as const

export const RULE_TYPE_KEY_GUARDS: [
  AssertSameKeys<Rule, typeof RULE_KEYS>,
  AssertSameKeys<RuleMutation, typeof RULE_MUTATION_KEYS>,
  AssertSameKeys<RuleWouldRefuse, typeof RULE_WOULD_REFUSE_KEYS>,
  AssertSameKeys<RuleBlockedDefect, typeof RULE_BLOCKED_DEFECT_KEYS>,
  AssertSameKeys<RuleAxisTags, typeof RULE_AXIS_TAGS_KEYS>,
  AssertSameKeys<RuleAcceptResponse, typeof RULE_ACCEPT_RESPONSE_KEYS>,
  AssertSameKeys<{ enabled: boolean }, typeof RULE_EXECUTION_REQUEST_KEYS>,
  AssertSameKeys<RuleExecutionResponse, typeof RULE_EXECUTION_RESPONSE_KEYS>,
  AssertSameKeys<RuleDeprecationHeaders, typeof RULE_DEPRECATION_HEADER_KEYS>,
  AssertSameKeys<RuleBatchConfirmResponse, typeof RULE_BATCH_CONFIRM_RESPONSE_KEYS>,
  AssertSameKeys<RuleDefectSummary, typeof RULE_DEFECT_SUMMARY_KEYS>,
] = [true, true, true, true, true, true, true, true, true, true, true]

export const EXCEPTION_TYPE_KEY_GUARDS: [
  AssertSameKeys<ExceptionWorkItem, typeof EXCEPTION_WORK_ITEM_KEYS>,
  AssertSameKeys<ExceptionCluster, typeof EXCEPTION_CLUSTER_KEYS>,
  AssertSameKeys<ExceptionSourceReport, typeof EXCEPTION_SOURCE_REPORT_KEYS>,
  AssertSameKeys<ExceptionInboxListResponse, typeof EXCEPTION_INBOX_LIST_KEYS>,
  AssertSameKeys<ExceptionInboxDetailResponse, typeof EXCEPTION_INBOX_DETAIL_KEYS>,
  AssertSameKeys<ExceptionResolveResponse, typeof EXCEPTION_RESOLVE_RESPONSE_KEYS>,
  AssertSameKeys<ExceptionAuditEvent, typeof EXCEPTION_AUDIT_EVENT_KEYS>,
  AssertSameKeys<ExceptionAuditHistoryResponse, typeof EXCEPTION_AUDIT_HISTORY_KEYS>,
  AssertSameKeys<ExceptionResolveRequest, typeof EXCEPTION_RESOLVE_REQUEST_KEYS>,
] = [true, true, true, true, true, true, true, true, true]

export const ONTOLOGY_TYPE_KEY_GUARDS: [
  AssertSameKeys<OntologyCandidate, typeof ONTOLOGY_CANDIDATE_KEYS>,
  AssertSameKeys<OntologyCandidateListResponse, typeof ONTOLOGY_CANDIDATE_LIST_KEYS>,
  AssertSameKeys<OntologyResolutionRequest, typeof ONTOLOGY_RESOLUTION_REQUEST_KEYS>,
  AssertSameKeys<OntologyResolutionResponse, typeof ONTOLOGY_RESOLUTION_RESPONSE_KEYS>,
] = [true, true, true, true]

/** 本体**注册表**四个写 DTO 面的键对齐（Q7 第四层；别名字段一旦回来就 `tsc -b` 失败）。 */
export const ONTOLOGY_REGISTRY_TYPE_KEY_GUARDS: [
  AssertSameKeys<DocTypeCreate, typeof DOC_TYPE_CREATE_KEYS>,
  AssertSameKeys<DocTypeUpdate, typeof DOC_TYPE_UPDATE_KEYS>,
  AssertSameKeys<CheckIntentCreate, typeof CHECK_INTENT_CREATE_KEYS>,
  AssertSameKeys<CheckIntentUpdate, typeof CHECK_INTENT_UPDATE_KEYS>,
] = [true, true, true, true]

// ---------------------------------------------------------------------------
// Task E7.4：修正知识生命周期读面（逐字镜像 backend/app/schemas/knowledge.py）
//
// ⚠️ **档位（`mode` / `shadow`）一律从后端响应读**（照 E6.4 `defect-summary.mode` 先例）：
// 前端**绝不**自算档位 —— 自算就是新增第二条真源。
//
// ⚠️ `effective_surface` 是"**是否已生效**"的机械表达：**今天恒为 `[]`**
// （生效面接入登记 E8.2/E8.3，尚未做）。它与 `applicability`（适用**范围**，五值闭集）
// **是两个字段**，UI 必须**分列两行**，不得混同。
// ---------------------------------------------------------------------------

/** 五值适用**范围**（后端 `CORRECTION_APPLICABILITY_VALUES`，逐字）。 */
export type CorrectionApplicability =
  | 'this_result'
  | 'this_rule'
  | 'this_doc_type'
  | 'this_semantic_cluster'
  | 'tenant'

/** `captured_state` 二值：`unassigned` = 尚无归属行（未泛化）；`assigned` = 已归属知识。 */
export type KnowledgeCapturedState = 'unassigned' | 'assigned'

/** 一条知识行（只读视图；`effective_surface` 恒 `[]`）。 */
export interface KnowledgeRow {
  id: string
  status: string
  /** 9 值状态的**中文逐字**标签（后端给，前端不自造）。 */
  status_label: string
  knowledge_kind: string | null
  statement: string | null
  /** 适用**范围**（五值闭集；`null` = LLM 未给出）。 */
  applicability: string | null
  applicability_label: string | null
  doc_type: string | null
  before: string | null
  after: string | null
  recurrence_count: number
  member_count: number
  cluster_key: string | null
  created_at: string | null
  rule_set_id: string | null
  promoted_at: string | null
  evaluation_purpose: string | null
  evaluation_mode: string | null
  evaluation_verdict: string | null
  requires_human_approval: boolean
  /** **是否已生效**：今天恒 `[]`（生效面尚未接入）。 */
  effective_surface: string[]
  /** 服务端算出的动作闭集 —— 前端**逐字取**，不自算。 */
  allowed_actions: string[]
  lifecycle: Array<Record<string, unknown>>
  lifecycle_basis: string
  audit_trail: Array<Record<string, unknown>>
  audit_trail_note: string | null
}

/** 一条修正事件（不可变事实；`captured` 的载体）。 */
export interface KnowledgeEventView {
  id: string
  scope: string
  field: string
  before: string
  after: string
  doc_type: string | null
  check_category: string | null
  applicability: string | null
  context: string | null
  human_rationale: string | null
  semantic_fingerprint: string
  subject_ref: Record<string, unknown>
  rule_set_id: string | null
  occurred_at: string | null
}

/** `captured` 的机读定义（`knowledge_row_created: false` = 不造知识行）。 */
export interface KnowledgeCapturedDefinition {
  surface: string
  unassigned: string
  assigned: string
  knowledge_row_created: boolean
  note: string
}

/** 一个实例的一行：事件 + 捕获态 + （可选）归属知识。 */
export interface KnowledgeLifecycleEntry {
  event: KnowledgeEventView
  captured_state: KnowledgeCapturedState | string
  captured_basis: string
  knowledge: KnowledgeRow | null
}

/** `GET /api/knowledge/lifecycle` 的响应。 */
export interface KnowledgeLifecycleResponse {
  subject_type: string
  subject_id: string
  /** 该 `subject_type` 今天**有没有真实生产者**（`document_type` 今天没有）。 */
  producer: string
  captured_definition: KnowledgeCapturedDefinition
  entries: KnowledgeLifecycleEntry[]
  entries_truncated: boolean
  max_entries: number
  mode: string
  shadow: boolean
}

/** `GET /api/knowledge` 的响应。 */
export interface KnowledgeListResponse {
  items: KnowledgeRow[]
  /** 9 个状态**逐字**出现（计数 0 也出现）。 */
  counts_by_status: Record<string, number>
  status_labels: Record<string, string>
  total: number
  truncated: boolean
  mode: string
  shadow: boolean
}

/** 写端点响应（返回**变更后**的行视图）。 */
export interface KnowledgeMutationResponse {
  knowledge: KnowledgeRow
  mode: string
  shadow: boolean
}

// ---------------------------------------------------------------------------
// v0.6.1 M5/M6：规则现场 Finding（当前 rule_set 最新编译，禁止跨集聚合）
// ---------------------------------------------------------------------------

export interface RuleFindingItem {
  id: string
  type: string
  severity: string
  blocking: boolean
  status: string
  reason_code: string
  target_kind: string
  target_ref: string
  candidate_id: string | null
  cluster_key: string | null
  impact: Record<string, unknown>
  reopen_count: number
  attempt_count: number
  created_at: string | null
  updated_at: string | null
  resolved_at: string | null
}

export interface RuleFindingListResponse {
  items: RuleFindingItem[]
  next_cursor: string | null
  total: number
  truncated: boolean
  run_id: string | null
  rule_set_id: string | null
  facets: Record<'status' | 'type' | 'reason_code', Record<string, number>>
}

export interface RuleFindingBulkResolveResponse {
  rule_set_id: string
  run_id: string
  action: string
  resolved: number
  finding_ids: string[]
}

// ---------------------------------------------------------------------------
// Task E7.4 契约守卫（**独立于 `RULE_TYPE_KEY_GUARDS` 的 11**：不动既有的）
// ---------------------------------------------------------------------------

export const KNOWLEDGE_ROW_KEYS = [
  'id',
  'status',
  'status_label',
  'knowledge_kind',
  'statement',
  'applicability',
  'applicability_label',
  'doc_type',
  'before',
  'after',
  'recurrence_count',
  'member_count',
  'cluster_key',
  'created_at',
  'rule_set_id',
  'promoted_at',
  'evaluation_purpose',
  'evaluation_mode',
  'evaluation_verdict',
  'requires_human_approval',
  'effective_surface',
  'allowed_actions',
  'lifecycle',
  'lifecycle_basis',
  'audit_trail',
  'audit_trail_note',
] as const

export const KNOWLEDGE_EVENT_KEYS = [
  'id',
  'scope',
  'field',
  'before',
  'after',
  'doc_type',
  'check_category',
  'applicability',
  'context',
  'human_rationale',
  'semantic_fingerprint',
  'subject_ref',
  'rule_set_id',
  'occurred_at',
] as const

export const KNOWLEDGE_CAPTURED_DEFINITION_KEYS = [
  'surface',
  'unassigned',
  'assigned',
  'knowledge_row_created',
  'note',
] as const

export const KNOWLEDGE_LIFECYCLE_ENTRY_KEYS = [
  'event',
  'captured_state',
  'captured_basis',
  'knowledge',
] as const

export const KNOWLEDGE_LIFECYCLE_RESPONSE_KEYS = [
  'subject_type',
  'subject_id',
  'producer',
  'captured_definition',
  'entries',
  'entries_truncated',
  'max_entries',
  'mode',
  'shadow',
] as const

export const KNOWLEDGE_LIST_RESPONSE_KEYS = [
  'items',
  'counts_by_status',
  'status_labels',
  'total',
  'truncated',
  'mode',
  'shadow',
] as const

export const KNOWLEDGE_MUTATION_RESPONSE_KEYS = ['knowledge', 'mode', 'shadow'] as const

/**
 * Task E7.4 的键对齐守卫（**独立数组**，与 `RULE_TYPE_KEY_GUARDS` 的 11 项互不影响）：
 * 任一侧多/少一个键 ⇒ 该类型塌成 `never` ⇒ `tsc -b` 失败。
 */
export const KNOWLEDGE_TYPE_KEY_GUARDS: [
  AssertSameKeys<KnowledgeRow, typeof KNOWLEDGE_ROW_KEYS>,
  AssertSameKeys<KnowledgeEventView, typeof KNOWLEDGE_EVENT_KEYS>,
  AssertSameKeys<KnowledgeCapturedDefinition, typeof KNOWLEDGE_CAPTURED_DEFINITION_KEYS>,
  AssertSameKeys<KnowledgeLifecycleEntry, typeof KNOWLEDGE_LIFECYCLE_ENTRY_KEYS>,
  AssertSameKeys<KnowledgeLifecycleResponse, typeof KNOWLEDGE_LIFECYCLE_RESPONSE_KEYS>,
  AssertSameKeys<KnowledgeListResponse, typeof KNOWLEDGE_LIST_RESPONSE_KEYS>,
  AssertSameKeys<KnowledgeMutationResponse, typeof KNOWLEDGE_MUTATION_RESPONSE_KEYS>,
] = [true, true, true, true, true, true, true]
