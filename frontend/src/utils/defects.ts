/**
 * 规则缺陷语义（与后端 backend/app/services/rule_defects.py 保持同一口径）。
 *
 * **E6.4 口径更正**：旧口径把"用户确认规则"当作**对全部缺陷的认可**——未处理缺陷随即被
 * 写成 `resolution: 'resolved'`，规则被算进「正常规则」页签。**这套说法在 `live` 档是假话**，
 * 已删除：`live` 档下普通确认（`PUT` / `POST` / 批量 `POST /api/rules/confirm`）**一律不写**
 * `defects[].resolution`（"确认顺手把缺陷标成已处理"正是 E6.4 要删的风险语义）。
 *
 * 现在的三档事实（后端 `rules.lifecycle_v2_mode`，逐字）：
 * - `off`：旧行为（确认/启用会把未处理缺陷标记为 `resolved`）；
 * - `shadow`：写行为与 `off` 完全相同，只**加性**上报 `would_refuse[]`（只读判定）；
 * - `live`：四轴独立——①内容接受 `POST /api/rules/{id}/accept`；②执行启停
 *   `POST /api/rules/{id}/execution`；③缺陷关闭**须验证通过**（`verified_resolved` +
 *   `FindingResolution.validation_status='passed'`），**普通确认一律不写**；
 *   ④豁免唯一写入口是收件箱 `action='waive'`（`live` 档必须带 `expires_at`）。
 * ⇒ 本模块的"已处理"只是**展示事实**（`resolution === 'resolved'` 由后端写），
 *   **绝不是**本页可以替用户宣布的结论。
 *
 * 规则按"最严重的未处理缺陷"归入唯一页签（互斥且穷尽）：
 * 冲突 > 错误 > 警告 > 提示 > 正常规则
 * 因此 全部 = 正常 + 冲突 + 错误 + 警告 + 提示，各页签计数都是规则条数。
 */

import type { DefectItem, Rule } from '../types'

export type DefectBucket = 'conflict' | 'error' | 'warning' | 'info' | 'healthy'
export type RuleFilterKey = 'all' | DefectBucket

/** 冲突类缺陷类型（规则间矛盾 / 边界重叠 / 冗余） */
export const CONFLICT_DEFECT_TYPES = ['logical_contradiction', 'boundary_overlap', 'redundant'] as const

/** 实质缺陷：影响规则参与图谱构建与文档审查 */
export const BLOCKING_SEVERITIES = ['error', 'warning'] as const

export const DEFECT_BUCKET_LABEL: Record<DefectBucket, string> = {
  conflict: '冲突',
  error: '错误',
  warning: '警告',
  info: '提示',
  healthy: '正常规则',
}

export const isResolvedDefect = (d: DefectItem): boolean => d.resolution === 'resolved'

export const isOpenDefect = (d: DefectItem): boolean => !isResolvedDefect(d)

export const isConflictDefect = (d: DefectItem): boolean =>
  (CONFLICT_DEFECT_TYPES as readonly string[]).includes(d.type)

/** 未处理缺陷 */
export const openDefects = (defects?: DefectItem[] | null): DefectItem[] =>
  (defects || []).filter(isOpenDefect)

/** 已处理缺陷 */
export const resolvedDefects = (defects?: DefectItem[] | null): DefectItem[] =>
  (defects || []).filter(isResolvedDefect)

/**
 * 未处理的**阻塞**缺陷（E6.4 镜像后端 `rule_defects.open_blocking_defects`）。
 *
 * 判据（后端唯一口径）：**冲突类缺陷 OR `severity ∈ ('error','warning')`**，
 * 且未处理（`resolution !== 'resolved'`）。它在 `live` 档决定：
 * - 轴② 启用执行 ⇒ 409 `axis_write_blocked_by_open_defect`；
 * - 普通写（`PUT` 带 `status`/`enabled`/`defects`）⇒ 409（同码 + `details.blocked[]`）。
 *
 * 前端只把它当**只读预测**用（决定按钮是否可点 + Tooltip 里给后端原因码原文），
 * **绝不用它代替后端判定**：真正的拒绝一律以后端 409 为准。
 */
export const blockingDefects = (defects?: DefectItem[] | null): DefectItem[] =>
  openDefects(defects).filter((d) => isConflictDefect(d) || d.severity === 'error' || d.severity === 'warning')

/** 该规则是否有未处理的阻塞缺陷（= 后端 `has_open_blocking_defect`） */
export const hasOpenBlockingDefect = (rule: Pick<Rule, 'defects'>): boolean =>
  blockingDefects(rule.defects).length > 0

/** 把规则归入唯一页签 */
export const classifyDefects = (defects?: DefectItem[] | null): DefectBucket => {
  const pending = openDefects(defects)
  if (pending.some(isConflictDefect)) return 'conflict'
  if (pending.some((d) => d.severity === 'error')) return 'error'
  if (pending.some((d) => d.severity === 'warning')) return 'warning'
  if (pending.length > 0) return 'info'
  return 'healthy'
}

/** 规则是否仍有未处理缺陷（需要用户确认/处理） */
export const hasOpenDefect = (rule: Rule): boolean => openDefects(rule.defects).length > 0

/** 规则是否仍需用户操作：未确认，或仍有未处理缺陷 */
export const needsUserAction = (rule: Rule): boolean =>
  rule.status !== 'confirmed' || hasOpenDefect(rule)

/** 未处理缺陷按严重度计数 */
export const openSeverityCounts = (defects?: DefectItem[] | null): Record<'error' | 'warning' | 'info', number> => {
  const counts = { error: 0, warning: 0, info: 0 }
  openDefects(defects).forEach((d) => {
    if (d.severity === 'error' || d.severity === 'warning' || d.severity === 'info') {
      counts[d.severity] += 1
    }
  })
  return counts
}
