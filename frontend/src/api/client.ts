/** API 客户端：封装所有后端调用。所有数据查询均带 rule_set_id 做隔离。 */

import axios, { AxiosError, InternalAxiosRequestConfig } from 'axios'
import type {
  AcceptInviteResponse,
  AnalyzeSampleResult,
  AuthSessionResponse,
  BuildInfo,
  CheckIntentCreate,
  CheckIntentItem,
  CheckIntentUpdate,
  ConflictDetectionResponse,
  ConstantsResponse,
  ContractBrief,
  ContractDetail,
  ContractUploadResponse,
  DetectNewTypesResponse,
  DocTypeCreate,
  DocTypeItem,
  DocTypeListResponse,
  DocTypeUpdate,
  DocumentBrief,
  ExceptionApiResult,
  ExceptionAuditHistoryResponse,
  ExceptionBulkResolveRequest,
  ExceptionBulkResolveResponse,
  ExceptionInboxDetailResponse,
  ExceptionInboxListResponse,
  ExceptionRevalidateRequest,
  ExceptionRevalidateResponse,
  ExceptionResolveRequest,
  ExceptionResolveResponse,
  ForgotPasswordResponse,
  GraphBuildTaskStatus,
  GraphData,
  GraphOntology,
  ImportTask,
  Invitation,
  InviteMemberRequest,
  KnowledgeLifecycleResponse,
  KnowledgeListResponse,
  KnowledgeMutationResponse,
  Member,
  MemberListResponse,
  MemberUpdateRequest,
  OcrProfileItem,
  OcrTask,
  OcrTaskBrief,
  OntologyCandidate,
  OntologyCandidateListResponse,
  OntologyResolutionRequest,
  OntologyResolutionResponse,
  PromptOptimizeResult,
  ProfileUpdateResponse,
  AuditLogListResponse,
  RegisterTenantRequest,
  RegisterTenantResponse,
  RegistrationListResponse,
  RevealedPhoneResponse,
  ResetPasswordResponse,
  ReviewActionResponse,
  ReviewResultByDoc,
  ReviewResultByRule,
  ReviewResultItem,
  RuleParseSkill,
  RuleParseSkillCreate,
  RuleParseSkillUpdate,
  ReviewTaskListItem,
  ReviewTaskSummary,
  Rule,
  RuleAcceptResponse,
  RuleBatchConfirmResponse,
  RuleDefectSummary,
  RuleExecutionResponse,
  RuleImportResponse,
  RuleImportRun,
  RuleFindingListResponse,
  RuleFindingBulkResolveResponse,
  RuleMutation,
  RuleScenarioOption,
  RuleSet,
  RuleSetCreate,
  RuleSetUpdate,
  RuleSnapshot,
  SettingsResponse,
  SkillConsolidateResponse,
  SkillLearnRequest,
  SkillLearnResponse,
  TenantListResponse,
  TenantStatusResponse,
  VerifyEmailResponse,
} from '../types'

const http = axios.create({
  baseURL: '/api',
  withCredentials: true,
  // 批次 5-15：默认超时收紧到 2 分钟；上传/解析类长链路按调用覆盖（见各上传函数）
  timeout: 120000,
})

export const apiHttp = http

let csrfToken = ''

export function setCsrfToken(token: string): void {
  csrfToken = token
}

export function clearCsrfToken(): void {
  csrfToken = ''
}

const PUBLIC_AUTH_PATHS = [
  '/auth/login',
  '/auth/register',
  '/auth/verify-email',
  '/auth/accept-invite',
  '/auth/password/forgot',
  '/auth/password/reset',
]

function isPublicAuthRequest(url: string | undefined): boolean {
  const path = (url ?? '').split('?', 1)[0]
  return PUBLIC_AUTH_PATHS.some((publicPath) => path.endsWith(publicPath))
}

http.interceptors.request.use((config) => {
  const method = (config.method ?? 'get').toLowerCase()
  if (csrfToken && ['post', 'put', 'patch', 'delete'].includes(method)) {
    config.headers.set('X-CSRF-Token', csrfToken)
  }
  return config
})

/** 批次 5-15：GET 请求超时/网络错误自动重试一次（幂等安全；POST 不重试防重复提交） */
const retriedGet = new WeakSet<InternalAxiosRequestConfig>()
http.interceptors.response.use(
  (resp) => resp,
  async (error: AxiosError) => {
    const cfg = error.config
    const isGet = (cfg?.method ?? '').toLowerCase() === 'get'
    if (
      cfg &&
      !retriedGet.has(cfg) &&
      isGet &&
      !error.response &&
      (error.code === 'ECONNABORTED' || error.code === 'ERR_NETWORK' || error.code === 'ETIMEDOUT')
    ) {
      retriedGet.add(cfg)
      await new Promise((r) => setTimeout(r, 600))
      return http.request(cfg)
    }
    const publicAuthFailure =
      error.response?.status === 401 && isPublicAuthRequest(cfg?.url)
    if (error.response?.status === 401 && !publicAuthFailure && typeof window !== 'undefined') {
      clearCsrfToken()
      window.dispatchEvent(new CustomEvent('docgraph:session-expired'))
    }
    return Promise.reject(error)
  },
)

/** 批次 5-15：上传/解析类长链路超时（单位 ms） */
const LONG_TIMEOUT = 600000

/** 从任意异常中提取用户可读消息（后端 FastAPI 错误结构优先）。批次 5-9。 */
export function getErrorMessage(e: unknown, fallback = '操作失败'): string {
  if (e && typeof e === 'object') {
    const maybe = e as {
      response?: { data?: { detail?: unknown; code?: unknown; message?: unknown } }
      message?: unknown
      error?: unknown
    }
    const detail = maybe.response?.data?.detail
    if (typeof detail === 'string' && detail) return detail
    if (detail && typeof detail === 'object' && 'message' in detail) {
      return String((detail as { message?: unknown }).message ?? fallback)
    }
    if (typeof maybe.response?.data?.message === 'string') {
      return maybe.response.data.message
    }
    if (typeof maybe.message === 'string') return maybe.message
    if (typeof maybe.error === 'string') return maybe.error
  }
  if (typeof e === 'string') return e
  return fallback
}

/** 提取后端返回的 detail 字段（原始值），供需要按内容判断的调用方使用。 */
export function getErrorDetail(e: unknown): unknown {
  if (e && typeof e === 'object') {
    return (e as { response?: { data?: { detail?: unknown } } }).response?.data?.detail
  }
  return undefined
}

export function getApiErrorCode(e: unknown): string | undefined {
  if (!e || typeof e !== 'object') return undefined
  const data = (e as {
    response?: { data?: { code?: unknown; detail?: unknown } }
  }).response?.data
  if (typeof data?.code === 'string') return data.code
  if (data?.detail && typeof data.detail === 'object') {
    const detail = data.detail as { code?: unknown; error?: unknown }
    if (typeof detail.code === 'string') return detail.code
    // Task E6.1 的收件箱端点用 `detail.error` 作为机读码（`InboxError.as_detail()`）；
    // 这是**加性**兼容：原先只认 `code` / `detail.code`，此处多认一种既有形状。
    if (typeof detail.error === 'string') return detail.error
  }
  return undefined
}

export function getApiErrorStatus(e: unknown): number | undefined {
  if (!e || typeof e !== 'object') return undefined
  const status = (e as { response?: { status?: unknown } }).response?.status
  return typeof status === 'number' ? status : undefined
}

/** 判断是否为 antd Form 校验错误（含 errorFields）。 */
export function isFormValidationError(e: unknown): boolean {
  return !!e && typeof e === 'object' && Array.isArray((e as { errorFields?: unknown }).errorFields)
}

// ============ 认证 ============
export const authApi = {
  register: (data: RegisterTenantRequest) =>
    http.post<RegisterTenantResponse>('/auth/register', data).then((r) => r.data),
  verifyEmail: (token: string) =>
    http.post<VerifyEmailResponse>('/auth/verify-email', { token }).then((r) => r.data),
  acceptInvite: (token: string, password: string) =>
    http
      .post<AcceptInviteResponse>('/auth/accept-invite', { token, password })
      .then((r) => r.data),
  login: async (email: string, password: string) => {
    const response = await http.post<AuthSessionResponse>('/auth/login', { email, password })
    setCsrfToken(response.data.csrf_token)
    return response.data
  },
  me: async () => {
    const response = await http.get<AuthSessionResponse>('/auth/me')
    setCsrfToken(response.data.csrf_token)
    return response.data
  },
  logout: async () => {
    try {
      await http.post('/auth/logout')
    } finally {
      clearCsrfToken()
    }
  },
  logoutAll: async () => {
    try {
      await http.post('/auth/logout-all')
    } finally {
      clearCsrfToken()
    }
  },
  forgotPassword: (email: string) =>
    http.post<ForgotPasswordResponse>('/auth/password/forgot', { email }).then((r) => r.data),
  resetPassword: async (token: string, newPassword: string) => {
    try {
      const response = await http.post<ResetPasswordResponse>('/auth/password/reset', {
        token,
        new_password: newPassword,
      })
      return response.data
    } finally {
      clearCsrfToken()
    }
  },
  changePassword: async (currentPassword: string, newPassword: string) => {
    try {
      await http.put('/auth/password', {
        current_password: currentPassword,
        new_password: newPassword,
      })
    } finally {
      clearCsrfToken()
    }
  },
  updateProfile: (data: { name?: string; phone?: string }) =>
    http.put<ProfileUpdateResponse>('/auth/profile', data).then((r) => r.data),
}

// ============ 租户成员 ============
export const tenantMembersApi = {
  list: () => http.get<MemberListResponse>('/tenant/members').then((r) => r.data),
  invite: (data: InviteMemberRequest) =>
    http.post<Invitation>('/tenant/members/invite', data).then((r) => r.data),
  update: (membershipId: string, data: MemberUpdateRequest) =>
    http.patch<Member>(`/tenant/members/${membershipId}`, data).then((r) => r.data),
  revealPhone: (membershipId: string) =>
    http
      .post<RevealedPhoneResponse>(`/tenant/members/${membershipId}/phone`)
      .then((r) => r.data),
  resend: (invitationId: string) =>
    http
      .post<Invitation>(`/tenant/members/invitations/${invitationId}/resend`)
      .then((r) => r.data),
  revealInvitationPhone: (invitationId: string) =>
    http
      .post<RevealedPhoneResponse>(`/tenant/members/invitations/${invitationId}/phone`)
      .then((r) => r.data),
  revoke: (invitationId: string) =>
    http
      .delete<{ success: boolean }>(`/tenant/members/invitations/${invitationId}`)
      .then((r) => r.data),
}

export const tenantAuditApi = {
  list: (params?: {
    action?: string
    actor_user_id?: string
    offset?: number
    limit?: number
  }) =>
    http
      .get<AuditLogListResponse>('/tenant/audit-logs', { params })
      .then((r) => r.data),
}

// ============ 平台管理 ============
export const platformApi = {
  listRegistrations: (status?: string) =>
    http
      .get<RegistrationListResponse>('/platform/registrations', { params: { status } })
      .then((r) => r.data),
  approveRegistration: (registrationId: string, note?: string) =>
    http
      .post<ReviewActionResponse>(
        `/platform/registrations/${registrationId}/approve`,
        { note: note || null },
      )
      .then((r) => r.data),
  rejectRegistration: (registrationId: string, reason: string) =>
    http
      .post<ReviewActionResponse>(
        `/platform/registrations/${registrationId}/reject`,
        { reason },
      )
      .then((r) => r.data),
  listTenants: () =>
    http.get<TenantListResponse>('/platform/tenants').then((r) => r.data),
  setTenantStatus: (tenantId: string, status: 'active' | 'suspended' | 'archived') =>
    http
      .patch<TenantStatusResponse>(`/platform/tenants/${tenantId}/status`, { status })
      .then((r) => r.data),
}

// ============ 规则集 ============
export const ruleSetsApi = {
  list: () => http.get<RuleSet[]>('/rule-sets').then((r) => r.data),
  get: (id: string) => http.get<RuleSet>(`/rule-sets/${id}`).then((r) => r.data),
  create: (data: RuleSetCreate) => http.post<RuleSet>('/rule-sets', data).then((r) => r.data),
  /** 可选业务场景清单（内置场景知识包） */
  scenarios: () => http.get<RuleScenarioOption[]>('/rule-sets/scenarios').then((r) => r.data),
  update: (id: string, data: RuleSetUpdate) =>
    http.put<RuleSet>(`/rule-sets/${id}`, data).then((r) => r.data),
  delete: (id: string) => http.delete(`/rule-sets/${id}`).then((r) => r.data),
  setDefault: (id: string) =>
    http.post<RuleSet>(`/rule-sets/${id}/set-default`).then((r) => r.data),
}

// ============ 合同 ============
export const contractsApi = {
  upload: (ruleSetId: string, files: File[], signal?: AbortSignal) => {
    const form = new FormData()
    files.forEach((f) => form.append('files', f))
    return http
      .post<ContractUploadResponse>('/contracts/upload', form, {
        params: { rule_set_id: ruleSetId },
        headers: { 'Content-Type': 'multipart/form-data' },
        timeout: LONG_TIMEOUT,
        signal,
      })
      .then((r) => r.data)
  },
  list: (ruleSetId: string) =>
    http.get<ContractBrief[]>('/contracts', { params: { rule_set_id: ruleSetId } }).then((r) => r.data),
  get: (id: string) => http.get<ContractDetail>(`/contracts/${id}`).then((r) => r.data),
  delete: (id: string) => http.delete(`/contracts/${id}`).then((r) => r.data),
  updateAliases: (id: string, contract_no: string, alias_list: string[]) =>
    http.put<ContractBrief>(`/contracts/${id}/aliases`, { contract_no, alias_list }).then((r) => r.data),
  updateDocType: (docId: string, doc_type: string) =>
    http.put(`/contracts/documents/${docId}/doc-type`, { doc_type }).then((r) => r.data),
  /** 人工修正 OCR 结构化字段（OCR 对照界面保存） */
  updateOcrFields: (docId: string, payload: { extracted_fields: Record<string, unknown>; has_stamp?: boolean | null }) =>
    http.put<DocumentBrief>(`/contracts/documents/${docId}/ocr-fields`, payload).then((r) => r.data),
  /** 获取原始文件预览 URL（PDF/图片可直接用 iframe/img 展示） */
  fileUrl: (docId: string) => `/api/contracts/documents/${docId}/file`,
  /** 获取单个文档的 OCR 识别详情 */
  getOcr: (docId: string) =>
    http.get<DocumentBrief>(`/contracts/documents/${docId}/ocr`).then((r) => r.data),
}

// ============ 规则 ============
export const rulesApi = {
  list: (ruleSetId: string, params?: { doc_type?: string; check_category?: string; enabled_only?: boolean; defect_severity?: string; only_confirmed?: boolean }) =>
    http.get<Rule[]>('/rules', { params: { rule_set_id: ruleSetId, ...params } }).then((r) => r.data),
  create: (ruleSetId: string, data: Partial<Rule>) =>
    http.post<RuleMutation>('/rules', data, { params: { rule_set_id: ruleSetId } }).then((r) => r.data),
  importBatch: (ruleSetId: string, raw_text: string, skill_ids?: string[], scenario?: string) =>
    http
      .post<RuleImportResponse>(
        '/rules/import-batch',
        { raw_text, skill_ids: skill_ids || [], scenario: scenario || null },
        { params: { rule_set_id: ruleSetId } },
      )
      .then((r) => r.data),
  /** 从上传的规则描述文档（PDF/EXCEL/WORD/MD）导入规则（异步任务模式，返回 task_id） */
  importDocument: (ruleSetId: string, file: File, skill_ids?: string[], scenario?: string, signal?: AbortSignal) => {
    const form = new FormData()
    form.append('file', file)
    const params: Record<string, string> = { rule_set_id: ruleSetId }
    if (skill_ids && skill_ids.length) {
      params.skill_ids = skill_ids.join(',')
    }
    if (scenario) {
      params.scenario = scenario
    }
    return http
      .post<ImportTask>('/rules/import-document', form, {
        params,
        headers: { 'Content-Type': 'multipart/form-data' },
        timeout: LONG_TIMEOUT,
        signal,
      })
      .then((r) => r.data)
  },
  /** 轮询导入任务进度与结果 */
  getImportTask: (taskId: string) =>
    http.get<ImportTask>(`/rules/import-tasks/${taskId}`).then((r) => r.data),
  /** 规则导入记录（持久留档）：回答"上次哪些规则 LLM 没解析出来、为什么" */
  importRuns: (ruleSetId: string, limit = 20) =>
    http
      .get<RuleImportRun[]>('/rules/import-runs', {
        params: { rule_set_id: ruleSetId, limit },
      })
      .then((r) => r.data),
  /**
   * 更新规则（**普通写**）。
   *
   * E6.4：`live` 档下请求体出现 `status` / `enabled` / `defects` 之一 ⇒ 后端 **409**
   * 且整体零写入（`details.blocked[]` 给出逐条阻塞缺陷事实）。这三个轴各有独立通道：
   * ①`acceptContent`、②`setExecution`、③④只能在收件箱/检测链路里关闭。
   * `shadow` 档写行为与 `off` 相同，响应**加性**带 `would_refuse[]`（只读上报）。
   */
  update: (id: string, data: Partial<Rule>) =>
    http.put<RuleMutation>(`/rules/${id}`, data).then((r) => r.data),
  /**
   * **轴①：接受内容**（`POST /api/rules/{rule_id}/accept`）——只写 `status`/`confirmed_*`。
   *
   * 幂等：已 `confirmed` ⇒ 响应 `changed=false`，`confirmed_at`/`confirmed_by` 保持原值。
   * **不碰** `enabled`（轴②）与 `defects`（轴③/④）。
   */
  acceptContent: (ruleId: string) =>
    http.post<RuleAcceptResponse>(`/rules/${ruleId}/accept`).then((r) => r.data),
  /**
   * **轴②：启用/停用执行**（`POST /api/rules/{rule_id}/execution`）。
   *
   * `enabled=false` **恒放行**（安全方向）；`enabled=true` 要求该规则属于 published version
   * （未投影的 legacy 行一律 409）。三个 409 码（后端 `RuleAxisRefused`，逐字）：
   * `axis_write_blocked_by_open_defect` / `execution_requires_published_version` /
   * `execution_disabled_by_published_version`。
   */
  setExecution: (ruleId: string, enabled: boolean) =>
    http.post<RuleExecutionResponse>(`/rules/${ruleId}/execution`, { enabled }).then((r) => r.data),
  delete: (id: string) => http.delete(`/rules/${id}`).then((r) => r.data),
  /** 批量删除规则：传 ids 仅删指定；不传则清空该规则集全部规则 */
  batchDelete: (ruleSetId: string, ids?: string[]) =>
    http
      .delete<{ success: boolean; deleted: number }>('/rules', {
        params: {
          rule_set_id: ruleSetId,
          ...(ids && ids.length ? { ids: ids.join(',') } : {}),
        },
      })
      .then((r) => r.data),
  /**
   * 批量确认规则：传 ids 仅确认指定；不传则确认该规则集所有 pending 规则。
   *
   * @deprecated **E6.4 / Q5：一次调用同时写四轴的旧语义已退役。**
   * 替代通道 = {@link rulesApi.acceptContent}（轴① 接受内容）+ {@link rulesApi.setExecution}
   * （轴② 启用执行）**两次独立操作**（各有独立审计）。
   *
   * - `off` / `shadow`：逐字节旧行为（`shadow` 只**加性**上报 `would_refuse[]`）；
   * - `live`：**409 `batch_confirm_retired_in_live_mode`**，整体零写入。
   *
   * V2 面（规则页 live 档 / 收件箱）**不得**再调用它：`rulesConfirmSurface.test.ts` 用
   * 源扫描守卫机械钉住这一点。
   */
  confirmBatch: (ruleSetId: string, ids?: string[]) =>
    http
      .post<RuleBatchConfirmResponse>(
        '/rules/confirm',
        { ids: ids || null },
        { params: { rule_set_id: ruleSetId } },
      )
      .then((r) => r.data),
  listSnapshots: (ruleSetId: string) =>
    http.get<RuleSnapshot[]>('/rules/snapshots', { params: { rule_set_id: ruleSetId } }).then((r) => r.data),
  getSnapshot: (id: string) => http.get<RuleSnapshot>(`/rules/snapshots/${id}`).then((r) => r.data),
  /** 语义冲突检测 */
  detectConflicts: (ruleSetId: string) =>
    http.post<ConflictDetectionResponse>('/rules/detect-conflicts', null, { params: { rule_set_id: ruleSetId } }).then((r) => r.data),
  /**
   * 缺陷概览统计（E6.4 **加性**四键：`mode`/`shadow`/`published_version_id`/`published_version_no`）。
   *
   * `mode` 是渲染分档的唯一来源（`live` ⇒ 四轴面板；`shadow` ⇒ 面板只读 + 旧入口仍可用；
   * `off` ⇒ 完全旧 UI）。**前端不自算档位**：字段缺失（老后端）一律按 `off` 处理。
   */
  getDefectSummary: (ruleSetId: string) =>
    http.get<RuleDefectSummary>(
      '/rules/defect-summary', { params: { rule_set_id: ruleSetId } },
    ).then((r) => r.data),
}

// ============ 图谱 ============
export const graphApi = {
  /** 异步构建图谱（后台线程），返回 task_id */
  buildAsync: (ruleSetId: string, auto_confirm_all = false) =>
    http
      .post<{ task_id: string; message: string }>('/rules/build-graph-async', null, {
        params: { auto_confirm_all, rule_set_id: ruleSetId },
      })
      .then((r) => r.data),
  /** 查询异步构建进度 */
  getBuildStatus: (taskId: string) =>
    http.get<GraphBuildTaskStatus>(`/rules/build-graph-status/${taskId}`).then((r) => r.data),
  /** 列出最近的构建任务 */
  listBuildTasks: (limit = 20) =>
    http.get<GraphBuildTaskStatus[]>('/rules/build-graph-tasks', { params: { limit } }).then((r) => r.data),
  getLatest: (ruleSetId: string) =>
    http.get<GraphData>('/rules/graph', { params: { rule_set_id: ruleSetId } }).then((r) => r.data),
  get: (graphId: string) => http.get<GraphData>(`/rules/graph/${graphId}`).then((r) => r.data),
  /** 批次 10 Phase D：查询图谱本体层（文档类型/检查意图/规则） */
  getOntology: (graphId: string) =>
    http.get<GraphOntology>('/rules/graph/ontology', { params: { graph_id: graphId } }).then((r) => r.data),
  confirm: (graph_id: string, edits: Array<{ op: string; node_name?: string; source?: string; target?: string; properties?: Record<string, unknown> }>) =>
    http.put<GraphData>('/rules/graph/confirm', { graph_id, edits }).then((r) => r.data),
}

// ============ 审查 ============
export const reviewsApi = {
  start: (contract_id: string, snapshot_id?: string) =>
    http.post<ReviewTaskSummary>('/reviews/start', { contract_id, snapshot_id }).then((r) => r.data),
  list: (ruleSetId: string, params?: { contract_id?: string; limit?: number }) =>
    http
      .get<ReviewTaskListItem[]>('/reviews', { params: { rule_set_id: ruleSetId, ...params } })
      .then((r) => r.data),
  getStatus: (taskId: string) => http.get<ReviewTaskSummary>(`/reviews/${taskId}`).then((r) => r.data),
  byRule: (taskId: string) => http.get<ReviewResultByRule>(`/reviews/${taskId}/by-rule`).then((r) => r.data),
  byDoc: (taskId: string) => http.get<ReviewResultByDoc>(`/reviews/${taskId}/by-doc`).then((r) => r.data),
  /**
   * 问题状态流转与**人工纠正判定结论**（批次 9 + 修正闭环）。
   * 传 result 表示人工改判：结论、理由与证据引用会进入修正账本，供后续判定改进。
   * Task E6.5：`applicability` = 人工改判的**适用范围**（闭集五值，由后端
   * `summary.escalation.applicability_values` 下发）；它逐字进纠正账本并被判定提示词读到。
   */
  updateResultStatus: (
    resultId: string,
    payload: {
      status?: string
      result?: 'pass' | 'fail' | 'unverifiable'
      note?: string
      applicability?: string
    },
  ) => http.patch<ReviewResultItem>(`/reviews/results/${resultId}/status`, payload).then((r) => r.data),
}

// ============ OCR ============
export const ocrApi = {
  /** 触发单个文档 OCR(异步,立即返回 task);profile=base 时不带类型增强点(对比重跑) */
  triggerDoc: (ruleSetId: string, docId: string, profile: 'type' | 'base' = 'type') =>
    http
      .post<OcrTask>(`/ocr/documents/${docId}`, null, {
        params: { rule_set_id: ruleSetId, profile },
      })
      .then((r) => r.data),
  /** 触发合同下批量 OCR(异步);force=true 时对全部文档重置式重新识别(含已识别) */
  triggerContract: (
    ruleSetId: string,
    contractId: string,
    force = false,
    profile: 'type' | 'base' = 'type',
  ) =>
    http
      .post<OcrTask>(`/ocr/contracts/${contractId}`, null, {
        params: { rule_set_id: ruleSetId, force, profile },
      })
      .then((r) => r.data),
  /** OCR 任务列表(按 rule_set_id 过滤,可按 contract_id 进一步过滤) */
  listTasks: (ruleSetId: string, contractId?: string) =>
    http
      .get<OcrTaskBrief[]>('/ocr/tasks', {
        params: { rule_set_id: ruleSetId, contract_id: contractId },
      })
      .then((r) => r.data),
  /** 查询单个 OCR 任务进度 */
  getTask: (taskId: string) => http.get<OcrTask>(`/ocr/tasks/${taskId}`).then((r) => r.data),
}

// ============ 常量 ============
export const constantsApi = {
  docTypes: () => http.get<ConstantsResponse>('/constants/doc-types').then((r) => r.data),
  health: () => http.get<{ status: string }>('/health').then((r) => r.data),
}

// ============ 版本 ============
export const versionApi = {
  /** 后端版本信息；对比本机开发环境与服务器正式环境时直接看这个接口 */
  get: () => http.get<BuildInfo>('/version').then((r) => r.data),
}

export const checkIntentsApi = {
  /** 当前规则集的检查项成员列表（可按状态过滤） */
  list: (ruleSetId: string, params?: { status?: string }) =>
    http
      .get<CheckIntentItem[]>('/check-intents', {
        params: { rule_set_id: ruleSetId, ...params },
      })
      .then((r) => r.data),
  /** 新建检查项 */
  create: (ruleSetId: string, data: CheckIntentCreate) =>
    http
      .post<CheckIntentItem>('/check-intents', data, { params: { rule_set_id: ruleSetId } })
      .then((r) => r.data),
  /** 更新（改名会同步改写存量规则的引用；别名用于后续导入写时归一） */
  update: (ruleSetId: string, id: string, data: CheckIntentUpdate) =>
    http
      .put<CheckIntentItem>(`/check-intents/${id}`, data, {
        params: { rule_set_id: ruleSetId },
      })
      .then((r) => r.data),
  /** 合并进目标检查项 */
  merge: (ruleSetId: string, id: string, targetId: string) =>
    http
      .post<CheckIntentItem>(
        `/check-intents/${id}/merge`,
        { target_id: targetId },
        { params: { rule_set_id: ruleSetId } },
      )
      .then((r) => r.data),
  /** 删除（仍被规则引用时会拒绝） */
  delete: (ruleSetId: string, id: string) =>
    http
      .delete(`/check-intents/${id}`, { params: { rule_set_id: ruleSetId } })
      .then((r) => r.data),
}

export const docTypesApi = {
  /** 获取文档类型列表 */
  list: (params?: { status?: string; source?: string }) =>
    http.get<DocTypeListResponse>('/doc-types', { params }).then((r) => r.data),
  /** 获取单个文档类型 */
  get: (id: string) =>
    http.get<DocTypeItem>(`/doc-types/${id}`).then((r) => r.data),
  /** 获取该类型的 OCR 增强点与最终字段清单(基础字段 + 备注类补充字段) */
  ocrProfile: (id: string) =>
    http.get<OcrProfileItem>(`/doc-types/${id}/ocr-profile`).then((r) => r.data),
  /** 创建文档类型 */
  create: (data: DocTypeCreate) =>
    http.post<DocTypeItem>('/doc-types', data).then((r) => r.data),
  /** 更新文档类型 */
  update: (id: string, data: DocTypeUpdate) =>
    http.put<DocTypeItem>(`/doc-types/${id}`, data).then((r) => r.data),
  /** 删除文档类型 */
  delete: (id: string) =>
    http.delete(`/doc-types/${id}`).then((r) => r.data),
  /** 确认新类型（pending → active） */
  confirm: (id: string) =>
    http.post<DocTypeItem>(`/doc-types/${id}/confirm`).then((r) => r.data),
  /** 丢弃新类型 */
  reject: (id: string) =>
    http.post(`/doc-types/${id}/reject`).then((r) => r.data),
  /** 上传样例文档分析 */
  analyzeSample: (file: File, docTypeHint?: string, signal?: AbortSignal) => {
    const formData = new FormData()
    formData.append('file', file)
    const params: Record<string, string> = {}
    if (docTypeHint) params.doc_type_hint = docTypeHint
    return http.post<AnalyzeSampleResult>('/doc-types/analyze-sample', formData, {
      params,
      headers: { 'Content-Type': 'multipart/form-data' },
      timeout: LONG_TIMEOUT,
      signal,
    }).then((r) => r.data)
  },
  /** 从规则中检测新文档类型 */
  detectFromRules: (docTypes: string[]) =>
    http.post<DetectNewTypesResponse>('/doc-types/detect-from-rules', { rule_doc_types: docTypes }).then((r) => r.data),
}

// ============ 系统设置 ============
export const settingsApi = {
  /** 全部设置（提示词 + 运行参数） */
  list: () => http.get<SettingsResponse>('/settings').then((r) => r.data),
  /** 批量更新；value 传 null 表示重置回默认 */
  update: (items: Array<{ key: string; value: unknown }>) =>
    http.put<SettingsResponse>('/settings', { items }).then((r) => r.data),
  /** LLM 生成提示词优化建议（不直接应用） */
  optimizePrompt: (key: string, current: string, instruction: string) =>
    http
      .post<PromptOptimizeResult>('/settings/optimize-prompt', { key, current, instruction })
      .then((r) => r.data),
}

// ============ 规则解析 Skill ============
export const skillsApi = {
  list: (ruleSetId: string) =>
    http.get<RuleParseSkill[]>(`/rule-sets/${ruleSetId}/skills`).then((r) => r.data),
  create: (ruleSetId: string, data: RuleParseSkillCreate) =>
    http.post<RuleParseSkill>(`/rule-sets/${ruleSetId}/skills`, data).then((r) => r.data),
  get: (ruleSetId: string, skillId: string) =>
    http.get<RuleParseSkill>(`/rule-sets/${ruleSetId}/skills/${skillId}`).then((r) => r.data),
  update: (ruleSetId: string, skillId: string, data: RuleParseSkillUpdate) =>
    http.put<RuleParseSkill>(`/rule-sets/${ruleSetId}/skills/${skillId}`, data).then((r) => r.data),
  delete: (ruleSetId: string, skillId: string) =>
    http.delete(`/rule-sets/${ruleSetId}/skills/${skillId}`).then((r) => r.data),
  /**
   * 将人工修正规则的经验写回 Skill。
   *
   * ⚠️ **Task E7.4 起零前端调用**（登记退役 E8.4）：规则保存后**不再二次询问**
   * "是否写入 Skill" —— 同一次修正**已由后端自动记账**（`rule_service` 无条件调
   * `correction_ledger.record_field_changes`）且**已在回灌**（`rule_import_service`
   * 直接读 `corrections_digest`）。**端点保留、不删**（兼容旧客户端 / 可回滚）。
   */
  learn: (ruleSetId: string, data: SkillLearnRequest) =>
    http.post<SkillLearnResponse>(`/rule-sets/${ruleSetId}/skills/learn`, data).then((r) => r.data),
  /** 由 LLM 把累积的经验指令与人工修正账本归并成一份稳定清单（指令由模型维护） */
  consolidate: (
    ruleSetId: string,
    data?: { skill_id?: string; max_instructions?: number; max_instruction_chars?: number },
  ) =>
    http
      .post<SkillConsolidateResponse>(`/rule-sets/${ruleSetId}/skills/consolidate`, data ?? {})
      .then((r) => r.data),
}

// ============ 修正知识生命周期（Task E7.4；步骤④ 的唯一服务端读面） ============

/**
 * 修正知识读/写面（读 `rules.view`，写 `rules.manage`）。
 *
 * - **档位从响应读**（`mode` / `shadow`）：`off` ⇒ 503 `knowledge_disabled`；
 *   `shadow` ⇒ GET 正常但 `shadow: true`、写端点 409。前端**绝不**自算档位；
 * - `allowed_actions` 由**服务端**算（`validated ∧ requires_human_approval ⇒ approve`；
 *   `active|monitored|effective|ineffective ⇒ retire`；其余 `[]`）⇒ 前端**逐字取**；
 * - `effective_surface` 恒 `[]`（生效面尚未接入）：UI 只显示"生效面尚未接入（登记 E8.2/E8.3）"，
 *   **绝不**宣称已生效。
 */
export const knowledgeApi = {
  list: (params?: { status?: string; limit?: number }) =>
    http.get<KnowledgeListResponse>('/knowledge', { params }).then((r) => r.data),
  lifecycle: (params: { subject_type: string; subject_id: string; limit?: number }) =>
    http.get<KnowledgeLifecycleResponse>('/knowledge/lifecycle', { params }).then((r) => r.data),
  approve: (knowledgeId: string, rationale: string) =>
    http
      .post<KnowledgeMutationResponse>(
        `/knowledge/${encodeURIComponent(knowledgeId)}/approve`,
        { rationale },
      )
      .then((r) => r.data),
  retire: (knowledgeId: string, rationale: string) =>
    http
      .post<KnowledgeMutationResponse>(
        `/knowledge/${encodeURIComponent(knowledgeId)}/retire`,
        { rationale },
      )
      .then((r) => r.data),
}

// ============ 例外收件箱（Task E6.1 七端点；Task E6.2 前端消费） ============

/**
 * 统一例外收件箱读侧（`rules.view`）。
 *
 * - 列表 / 详情 / 簇 / 审计历史：**只读聚合**，响应自带 `mode` / `shadow` / `sources[]`
 *   （`off` ⇒ 503 `inbox_disabled`；`shadow` ⇒ GET 正常但 `shadow: true`）；
 * - 条目 id 形如 `wi1:<source>:<subject_token>`（含冒号）⇒ 路径段一律 `encodeURIComponent`；
 * - **不做任何本地过滤/排序/计数**：`counts_exact` 恒 false，前端只用后端值。
 */
export const exceptionsApi = {
  listInbox: (params?: {
    source?: string
    reason_code?: string
    cluster_key?: string
    blocking?: boolean
    limit?: number
    /** 翻页游标（**只存组件 state**，绝不落 localStorage/sessionStorage/URL）。 */
    cursor?: string
  }) =>
    http
      .get<ExceptionInboxListResponse>('/exceptions/inbox', { params })
      .then((r) => r.data),
  get: (workItemId: string) =>
    http
      .get<ExceptionInboxDetailResponse>(
        `/exceptions/inbox/${encodeURIComponent(workItemId)}`,
      )
      .then((r) => r.data),
  /** 单条处置（`rules.manage`）。动作**必须**取自 `item.allowed_actions`（否则后端 422）。 */
  resolve: (workItemId: string, payload: ExceptionResolveRequest) =>
    http
      .post<ExceptionResolveResponse>(
        `/exceptions/inbox/${encodeURIComponent(workItemId)}/resolve`,
        payload,
      )
      .then((r) => r.data),
  /** 整簇一次决策（`rules.manage`）：前置校验先于任何写入，任一不符 ⇒ 409 且零写入。 */
  bulkResolve: (payload: ExceptionBulkResolveRequest) =>
    http
      .post<ExceptionBulkResolveResponse>('/exceptions/inbox/bulk-resolve', payload)
      .then((r) => r.data),
  /**
   * 三档重验（`rules.manage`）：后端 HEAD **没有 `response_model`**，`rerun` 直接 202
   * ⇒ 客户端把状态码一并返回，调用方据 `httpStatus` 区分"已完成"（200）与"已受理"（202）。
   */
  revalidate: async (
    workItemId: string,
    payload: ExceptionRevalidateRequest,
  ): Promise<ExceptionApiResult<ExceptionRevalidateResponse>> => {
    const response = await http.post<ExceptionRevalidateResponse>(
      `/exceptions/inbox/${encodeURIComponent(workItemId)}/revalidate`,
      payload,
    )
    return { httpStatus: response.status, data: response.data }
  },
  auditHistory: (workItemId: string, limit = 100) =>
    http
      .get<ExceptionAuditHistoryResponse>(
        `/exceptions/inbox/${encodeURIComponent(workItemId)}/audit-history`,
        { params: { limit } },
      )
      .then((r) => r.data),
}

// ============ 规则现场问题（M5/M6；替代收件箱产品入口） ============
export const ruleFindingsApi = {
  list: (
    ruleSetId: string,
    params?: { status?: string; type?: string; reason_code?: string; limit?: number },
  ) =>
    http
      .get<RuleFindingListResponse>(`/rule-sets/${ruleSetId}/findings`, { params })
      .then((r) => r.data),
  bulkResolve: (
    ruleSetId: string,
    payload: {
      finding_ids: string[]
      action: 'accept_auto_fix' | 'reject'
      filters: Record<string, string>
    },
  ) =>
    http
      .post<RuleFindingBulkResolveResponse>(
        `/rule-sets/${ruleSetId}/findings/bulk-resolve`,
        payload,
      )
      .then((r) => r.data),
}

/**
 * 本体候选治理（Task E6.3 C4：列表 / 详情 / 裁决三端点）。
 *
 * - 列表与详情是**只读**（`rules.view` 起；本页沿用 `rules.manage`），响应自带 `mode`/`shadow`
 *   与**服务端算出的** `allowed_actions` / `recommended_canonical`（前端不自算、不自选 top1）；
 * - 裁决（`rules.manage`）：`shadow` 档 ⇒ 后端 409 `ontology_write_disabled`（零知识资产写入）；
 * - 请求体只有动作 + 规范名 + 理由：**永不**出现别名清单（Q7：请求面枚举见
 *   `types.ts` 的 `ONTOLOGY_RESOLUTION_REQUEST_KEYS`）。
 */
export const ontologyCandidatesApi = {
  list: (params?: {
    kind?: string
    status?: string
    escalated_only?: boolean
    limit?: number
  }) =>
    http
      .get<OntologyCandidateListResponse>('/ontology-candidates', { params })
      .then((r) => r.data),
  get: (candidateId: string) =>
    http
      .get<OntologyCandidate>(`/ontology-candidates/${encodeURIComponent(candidateId)}`)
      .then((r) => r.data),
  /** 人工裁决：动作**必须**取自该候选的 `allowed_actions`（否则后端 422）。 */
  resolve: (candidateId: string, payload: OntologyResolutionRequest) =>
    http
      .post<OntologyResolutionResponse>(
        `/ontology-candidates/${encodeURIComponent(candidateId)}/resolution`,
        payload,
      )
      .then((r) => r.data),
}
