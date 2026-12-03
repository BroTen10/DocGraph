import { useState, useEffect, useCallback, useRef, useMemo } from 'react'
import { useNavigate, useSearchParams } from 'react-router-dom'
import {
  Card, Row, Col, Tabs, Table, Tag, Button, message, Typography,
  Empty, Statistic, Space, Tooltip, Collapse, Select, Alert,
  Drawer, Spin, Descriptions, Divider, Modal, Input,
} from 'antd'
import type { ColumnsType } from 'antd/es/table'
import {
  ReloadOutlined, FileSearchOutlined,
  EyeOutlined, FileTextOutlined,
} from '@ant-design/icons'
import { reviewsApi, contractsApi, getErrorMessage } from '../api/client'
import type { ReviewResultItem, ReviewResultByRule, ReviewResultByDoc, ReviewTaskListItem, DocumentBrief } from '../types'
import { ISSUE_STATUS_LABEL, RESULT_COLOR, RESULT_LABEL, SEVERITY_COLOR, SEVERITY_LABEL } from '../types'
import PageHeader from '../components/PageHeader'
import DocumentCompare from '../components/DocumentCompare'
import DocNavButtons from '../components/DocNavButtons'
import type { CompareNavDoc } from '../components/DocNavButtons'
import ReviewEscalationCard from '../components/ReviewEscalationCard'
import type { OverridePayload } from '../components/ReviewEscalationCard'
import ErrorBoundary from '../components/ErrorBoundary'
import KnowledgeLifecycle, {
  HUMAN_APPLICABILITY_LABEL,
} from '../components/KnowledgeLifecycle'
import { useRuleSet } from '../context/RuleSetContext'
import { useAuth } from '../auth/AuthContext'
import dayjs from 'dayjs'

const { Text, Paragraph } = Typography

const statusColor: Record<string, string> = {
  pending: 'default',
  running: 'processing',
  completed: 'success',
  failed: 'error',
}

const statusLabel: Record<string, string> = {
  pending: '待执行',
  running: '执行中',
  completed: '已完成',
  failed: '失败',
}

const formatDetailValue = (value: unknown): string => {
  if (typeof value === 'string') return value
  if (typeof value === 'number' || typeof value === 'boolean') return String(value)
  try {
    return JSON.stringify(value, null, 2)
  } catch {
    return String(value)
  }
}

/**
 * Task E6.5 / R7：legacy 缺件的**如实**说明（后端只给机读标记
 * `summary.escalation.ledger`；文案放在页面，因为后端 `exception_inbox_service`
 * 的零业务词表守卫禁止模块级中文消息常量）。逐字固定，**绝不**改写成"没有问题"。
 */
export const LEGACY_MISSING_LEDGER_NOTE =
  '缺口账本的机读状态：缺口账本尚无生产者，补材料/重跑要到收件箱、或按 E5.4/E8 的登记处理——本页只投影已入队项。'

/** 后端给了不认识的账本码 ⇒ **逐字显示**，不解释成"没有问题"。 */
const unknownLedgerNote = (ledger: string) =>
  `未入队原因的账本状态是「${ledger}」（本页不认识这个码，逐字显示，不做解释）。`

/** detail 字段名 → 友好中文标签 */
const detailLabelMap: Record<string, string> = {
  skipped_rule_count: '被跳过规则数',
  merged_count: '被跳过规则数',
  doc_types: '涉及文档类型',
  examples: '涉及规则分布',
}

export default function ResultsPage() {
  const { currentId } = useRuleSet()
  const { hasPermission } = useAuth()
  const canEditResults = hasPermission('review.execute')
  const [searchParams, setSearchParams] = useSearchParams()
  const navigate = useNavigate()
  const [tasks, setTasks] = useState<ReviewTaskListItem[]>([])
  const [tasksLoading, setTasksLoading] = useState(false)
  const [selectedId, setSelectedId] = useState<string | undefined>(undefined)
  const [byRule, setByRule] = useState<ReviewResultByRule | null>(null)
  const [byDoc, setByDoc] = useState<ReviewResultByDoc | null>(null)
  const [loading, setLoading] = useState(false)

  // 问题详情抽屉
  const [detailItem, setDetailItem] = useState<ReviewResultItem | null>(null)
  const [detailVisible, setDetailVisible] = useState(false)

  // 人工改判（修正闭环）：模型判错时人工改结论，改判会回灌判定提示词
  const [verdictModal, setVerdictModal] = useState<{
    open: boolean
    record?: ReviewResultItem
    result: 'pass' | 'fail' | 'unverifiable'
    note: string
  }>({ open: false, result: 'pass', note: '' })
  const [verdictSaving, setVerdictSaving] = useState(false)

  // 原件/OCR 对照抽屉
  const [ocrDocId, setOcrDocId] = useState<string | null>(null)
  const [ocrDocName, setOcrDocName] = useState<string | null>(null)
  const [ocrDoc, setOcrDoc] = useState<DocumentBrief | null>(null)
  const [ocrVisible, setOcrVisible] = useState(false)
  const [ocrLoading, setOcrLoading] = useState(false)
  /**
   * 本次对照可切换的文档清单（上一张 / 下一张的范围）。
   * 边界＝打开对照时那条判定涉及的原件，绝不把其它判定的文档也塞进来。
   */
  const [ocrScope, setOcrScope] = useState<CompareNavDoc[]>([])
  /** 范围说明（tooltip 文案），随入口不同而不同 */
  const [ocrScopeLabel, setOcrScopeLabel] = useState<string | undefined>(undefined)

  const ocrRequestRef = useRef(0)
  /** 抽屉当前是否已打开（用于区分首次打开与组内切换，避免切换时内容闪烁） */
  const ocrVisibleRef = useRef(false)

  // ============ 抽屉控制 ============

  const openDetailDrawer = useCallback((item: ReviewResultItem) => {
    setDetailItem(item)
    setDetailVisible(true)
  }, [])

  const closeDetailDrawer = useCallback(() => {
    // 保留 detailItem，直到下一次打开，避免关闭动画期间抽屉内容被卸载
    setDetailVisible(false)
  }, [])

  const openOcrDrawer = useCallback(async (
    docId: string,
    fileName?: string | null,
    scopeDocs?: CompareNavDoc[],
    scopeLabel?: string,
  ) => {
    const requestId = ++ocrRequestRef.current
    const firstOpen = !ocrVisibleRef.current
    ocrVisibleRef.current = true
    setOcrDocId(docId)
    setOcrDocName(fileName || null)
    if (scopeDocs) {
      setOcrScope(scopeDocs)
      setOcrScopeLabel(scopeLabel)
    }
    setOcrVisible(true)
    setOcrLoading(true)
    // 首次打开清空旧内容；组内「上一张/下一张」保留旧内容＋加载遮罩，避免整块闪白
    if (firstOpen) setOcrDoc(null)
    try {
      const doc = await contractsApi.getOcr(docId)
      // 不用 mountedRef：StrictMode 假 unmount 会误置为 false，导致内容永不渲染
      if (requestId === ocrRequestRef.current) {
        setOcrDoc(doc)
        setOcrDocName(doc.file_name)
      }
    } catch (e) {
      if (requestId === ocrRequestRef.current) {
        message.error('加载 OCR 详情失败: ' + getErrorMessage(e))
      }
    } finally {
      if (requestId === ocrRequestRef.current) {
        setOcrLoading(false)
      }
    }
  }, [])

  /** 组内切换（上一张 / 下一张）：沿用打开对照时确定的范围，不改变边界 */
  const navigateOcrDoc = useCallback((docId: string) => {
    const target = ocrScope.find((d) => d.id === docId)
    void openOcrDrawer(docId, target?.file_name ?? null)
  }, [ocrScope, openOcrDrawer])

  const closeOcrDrawer = useCallback(() => {
    ++ocrRequestRef.current
    ocrVisibleRef.current = false
    setOcrVisible(false)
  }, [])

  // ============ 加载任务 ============

  // 注意：React.StrictMode 在开发模式下会双调用 effect 模拟 unmount/remount，
  // 这会把 mountedRef.current 误置为 false，导致 setTasks/setTasksLoading 被跳过。
  // 因此 loadTasks/loadResult 不再用 mountedRef 判空，依赖 React 18 自身对已卸载组件的静默忽略。

  const loadTasks = async (preserveSelection = true) => {
    if (!currentId) return
    setTasksLoading(true)
    try {
      const list = await reviewsApi.list(currentId, { limit: 100 })
      setTasks(list)
      // 决定选中项
      const fromUrl = searchParams.get('task_id')
      let target: string | undefined
      if (fromUrl && list.some((t) => t.id === fromUrl)) {
        target = fromUrl
      } else if (preserveSelection && selectedId && list.some((t) => t.id === selectedId)) {
        target = selectedId
      } else if (list.length > 0) {
        // 默认选中第一个已完成的，否则第一个
        const firstDone = list.find((t) => t.status === 'completed')
        target = (firstDone || list[0]).id
      }
      if (target && target !== selectedId) {
        setSelectedId(target)
        loadResult(target)
      } else if (!target) {
        setSelectedId(undefined)
        setByRule(null)
        setByDoc(null)
      }
    } catch (e) {
      message.error('加载任务列表失败: ' + getErrorMessage(e))
    } finally {
      setTasksLoading(false)
    }
  }

  const loadResult = async (id: string) => {
    setLoading(true)
    try {
      const [r, d] = await Promise.all([
        reviewsApi.byRule(id),
        reviewsApi.byDoc(id),
      ])
      setByRule(r)
      setByDoc(d)
    } catch (e) {
      message.error('加载结果失败: ' + getErrorMessage(e))
      setByRule(null)
      setByDoc(null)
    } finally {
      setLoading(false)
    }
  }

  // 初始加载：从 URL ?task_id= 读取，或加载列表
  useEffect(() => {
    loadTasks(false)
    // 切换规则集时重新加载(App.tsx 已通过 key 强制重挂载,这里加依赖更稳妥)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [currentId])

  const onSelect = (id: string) => {
    setSelectedId(id)
    setSearchParams({ task_id: id })
    loadResult(id)
  }

  /**
   * Task E6.5：默认轴。
   *
   * 默认轴：`on` 且队列非空 ⇒ 「待人工决策」；**队列为空但仍有"未入队的 unverifiable 行"时
   * 同样落在该轴**（`queue_size=0` 的旧任务恰恰最需要看到"未入队 ≠ 已自动处理"这句，
   * 否则它只看到"没有需要决策的项" ⇒ 乐观化）；两者都为 0 的干净任务落在「按规则视图」。
   * 用户点过别的轴就尊重用户的选择（**跨任务保留**，与 HEAD 的 `defaultActiveKey` 一致）。
   * 实现刻意**不用** `defaultActiveKey`、也不用"在 effect 里读一次数据再 setState"：
   * 后者会在 `selectedId` 变化与 `byRule` 到达之间赛跑（effect 先跑就把默认轴钉成
   * 「按规则视图」）。这里让默认轴**由当前数据推导**。
   */
  const [userTab, setUserTab] = useState<string | null>(null)

  const resultTag = (r: string) => (
    <Tag color={RESULT_COLOR[r]}>{RESULT_LABEL[r] || r}</Tag>
  )

  /** 是否已人工改判（detail.human_override 由后端写入） */
  const isHumanOverridden = (record: ReviewResultItem) =>
    Boolean((record.detail as Record<string, unknown> | undefined)?.human_override)

  const openVerdictModal = useCallback((record: ReviewResultItem) => {
    setVerdictModal({ open: true, record, result: record.result, note: '' })
  }, [])

  const submitVerdict = async () => {
    const record = verdictModal.record
    if (!record) return
    setVerdictSaving(true)
    try {
      await reviewsApi.updateResultStatus(record.id, {
        result: verdictModal.result,
        note: verdictModal.note.trim() || undefined,
      })
      message.success('已改判：结论、理由和证据引用已记录，将用于后续判定改进')
      setVerdictModal((s) => ({ ...s, open: false }))
      if (selectedId) await loadResult(selectedId)
    } catch (e) {
      message.error('改判失败: ' + getErrorMessage(e))
    } finally {
      setVerdictSaving(false)
    }
  }

  /**
   * Task E6.5：④ 的人工改判 —— 复用**本页既有** PATCH（`review.execute`），
   * 只多带一个必填的 `applicability`（适用范围）。
   */
  const submitEscalationOverride = async (record: ReviewResultItem, payload: OverridePayload) => {
    try {
      await reviewsApi.updateResultStatus(record.id, {
        result: payload.result,
        note: payload.note,
        applicability: payload.applicability,
      })
      message.success('已改判：适用范围随修正一起回灌给模型')
      if (selectedId) await loadResult(selectedId)
    } catch (e) {
      message.error('改判失败: ' + getErrorMessage(e))
      throw e
    }
  }

  // 批次 9：严重度标签（high/medium/low）
  const severityTag = (s?: string | null) =>
    s && SEVERITY_COLOR[s] ? <Tag color={SEVERITY_COLOR[s]}>{SEVERITY_LABEL[s]}</Tag> : null

  // 批次 10 Phase C：结果来源标签（图谱确定性引擎 / LLM 语义审查 / 旧逻辑）
  const sourceTag = (s?: string | null, confidence?: number | null) => {
    if (!s) return null
    const label: Record<string, string> = { graph: '图谱', llm: 'LLM', legacy: '旧逻辑', human: '人工' }
    const color: Record<string, string> = { graph: 'blue', llm: 'purple', legacy: 'default', human: 'gold' }
    const tip = confidence != null ? `置信度 ${Math.round(confidence * 100)}%` : label[s] || s
    return (
      <Tooltip title={tip}>
        <Tag color={color[s] || 'default'} style={{ fontSize: 10 }}>
          {label[s] || s}
        </Tag>
      </Tooltip>
    )
  }

  // 批次 9：问题状态标签（open/confirmed/fixed/closed）
  //
  // R10（Task E6.5）：这里原来是**局部** `const statusLabel`，它**遮蔽**了模块级的
  // 任务状态标签（pending/running/completed/failed），于是第 882/897 行的**任务状态**
  // 渲染恒回落成英文原文（"completed" 而不是"已完成"）。改名后模块级 statusLabel 复原；
  // 问题状态词表统一到 `types.ISSUE_STATUS_LABEL`（与卡片共用一份，Q4 的 1:1 标签）。
  const issueStatusLabel = ISSUE_STATUS_LABEL

  // 一条审查结果可能涉及多个文档。优先使用后端解析好的 related_docs，
  // 兼容旧数据只有单一 doc_id 的情况。
  const getRelatedDocs = useCallback((record: ReviewResultItem) => {
    const docs = Array.isArray(record.related_docs) ? record.related_docs : []
    if (docs.length > 0) return docs
    if (record.doc_id) {
      return [{
        doc_id: record.doc_id,
        file_name: record.doc_name || '原件',
        doc_type: record.doc_type,
      }]
    }
    return []
  }, [])

  /**
   * 判定涉及的原件 → 对照抽屉里的可切换清单。
   * 边界严格等于「这一条判定涉及的文件」，不会把同任务里的其它文档带进来。
   */
  const toNavDocs = useCallback(
    (docs: Array<{ doc_id: string; file_name: string }>): CompareNavDoc[] =>
      docs.filter((d) => d.doc_id).map((d) => ({ id: d.doc_id, file_name: d.file_name })),
    [],
  )

  /** 按文档视图里展示的文档分组 → 从分组入口打开时的可切换清单（范围＝当前视图列表） */
  const taskNavDocs = useMemo<CompareNavDoc[]>(
    () =>
      (byDoc?.docs || [])
        .filter((d) => d.doc_id)
        .map((d) => ({ id: d.doc_id as string, file_name: d.file_name || '（未命名文件）' })),
    [byDoc],
  )

  const renderDocButtons = useCallback((record: ReviewResultItem) => {
    const docs = getRelatedDocs(record)
    const navDocs = toNavDocs(docs)
    if (docs.length === 0) {
      return (
        <Tooltip title="当前检查项未绑定具体文件，无法查看原件">
          <Text type="secondary" style={{ fontSize: 12 }}>无原件</Text>
        </Tooltip>
      )
    }
    return (
      <Space size={[2, 2]} direction="vertical" style={{ width: '100%', alignItems: 'flex-start' }}>
        {docs.map((d) => (
          <Button
            key={d.doc_id}
            type="link"
            size="small"
            title={d.file_name}
            onClick={() => openOcrDrawer(d.doc_id, d.file_name, navDocs, '本检查项涉及文件')}
            style={{
              padding: 0,
              fontSize: 12,
              maxWidth: 150,
              overflow: 'hidden',
              textOverflow: 'ellipsis',
              whiteSpace: 'nowrap',
              display: 'block',
              textAlign: 'left',
            }}
          >
            {d.file_name}
          </Button>
        ))}
      </Space>
    )
  }, [getRelatedDocs, toNavDocs, openOcrDrawer])

  // ============ 按规则视图列 ============
  // 列宽设计目标:1280px 视口下左 5/24 + 右 19/24,表格不需横向滚动即可看全主要列
  // 文件类型 字段已移至详情抽屉,避免挤压其它信息列

  const ruleColumns = useMemo<ColumnsType<ReviewResultItem>>(() => [
    {
      title: '结果', dataIndex: 'result', key: 'result', width: 80,
      render: (_: unknown, record: ReviewResultItem) => (
        <Space size={4} wrap>
          {resultTag(record.result)}
          {isHumanOverridden(record) && (
            <Tooltip title="人工改判过：结论、理由和证据引用已记录，将用于后续判定改进">
              <Tag color="gold" style={{ fontSize: 10 }}>已改判</Tag>
            </Tooltip>
          )}
          {severityTag(record.severity)}
          {sourceTag(record.source, record.confidence)}
        </Space>
      ),
      filters: [
        { text: '不通过', value: 'fail' as const },
        { text: '无法核验', value: 'unverifiable' as const },
        { text: '通过', value: 'pass' as const },
      ],
      onFilter: (val: React.Key | boolean, row: ReviewResultItem) => row.result === val,
    },
    { title: '检查项', dataIndex: 'check_category', key: 'check_category', width: 90 },
    {
      title: '规则', dataIndex: 'rule_text', key: 'rule_text', width: 150, ellipsis: true,
      render: (v: string | null) =>
        v ? <Tooltip title={v}><Text>{v}</Text></Tooltip> : <Text type="secondary">-</Text>,
    },
    {
      title: '问题描述', dataIndex: 'issue_desc', key: 'issue_desc', width: 220,
      render: (v: string | null, record: ReviewResultItem) => {
        if (!v) return <Text type="secondary">通过</Text>
        const isDanger = ['缺失', '大于', '不一致', '违反', '异常'].some((kw) => v.includes(kw))
        return (
          <Space align="start" size={2}>
            <Paragraph
              ellipsis={{ rows: 2, expandable: true, symbol: '展开' }}
              style={{
                marginBottom: 0,
                flex: '1 1 auto',
                minWidth: 0,
                maxWidth: 170,
                whiteSpace: 'pre-wrap',
                fontSize: 12,
                color: isDanger ? '#ff4d4f' : undefined,
              }}
            >
              {v}
            </Paragraph>
            <Button
              type="link"
              size="small"
              icon={<EyeOutlined />}
              aria-label="查看完整问题详情"
              onClick={() => openDetailDrawer(record)}
              style={{ flexShrink: 0, paddingInline: 2 }}
            >
              详情
            </Button>
          </Space>
        )
      },
    },
    {
      title: '修正建议', dataIndex: 'suggestion', key: 'suggestion', width: 180,
      render: (v: string | null, record: ReviewResultItem) => {
        if (!v) return <Text type="secondary">-</Text>
        return (
          <Space align="start" size={2}>
            <Paragraph
              ellipsis={{ rows: 2, expandable: true, symbol: '展开' }}
              style={{ marginBottom: 0, flex: '1 1 auto', minWidth: 0, maxWidth: 130, fontSize: 12 }}
              type="warning"
            >
              {v}
            </Paragraph>
            <Button
              type="link"
              size="small"
              icon={<EyeOutlined />}
              aria-label="查看完整修正建议"
              onClick={() => openDetailDrawer(record)}
              style={{ flexShrink: 0, paddingInline: 2 }}
            >
              详情
            </Button>
          </Space>
        )
      },
    },
    {
      title: '操作', key: 'action', width: 180, fixed: 'right',
      render: (_: unknown, record: ReviewResultItem) => (
        <Space size={[2, 2]} direction="vertical" style={{ alignItems: 'flex-start' }}>
          <Button
            type="link"
            size="small"
            style={{ padding: 0, fontSize: 12 }}
            onClick={() => openDetailDrawer(record)}
          >
            详情
          </Button>
          {canEditResults && (
            <Button
              type="link"
              size="small"
              style={{ padding: 0, fontSize: 12 }}
              onClick={() => openVerdictModal(record)}
            >
              改判
            </Button>
          )}
          {renderDocButtons(record)}
        </Space>
      ),
    },
  ], [canEditResults, openDetailDrawer, openVerdictModal, renderDocButtons])

  // 批次 5-12：按文档维度表格列定义 memo（避免 render 内重建）
  const docColumns = useMemo<ColumnsType<ReviewResultItem>>(
    () => [
      {
        title: '结果', dataIndex: 'result', key: 'result', width: 120,
        render: (v: string, record: ReviewResultItem) => (
          <Space size={4} wrap>
            {resultTag(v)}
            {isHumanOverridden(record) && (
              <Tooltip title="人工改判过：结论、理由和证据引用已记录，将用于后续判定改进">
                <Tag color="gold" style={{ fontSize: 10 }}>已改判</Tag>
              </Tooltip>
            )}
            {sourceTag(record.source, record.confidence)}
          </Space>
        ),
      },
      { title: '检查项', dataIndex: 'check_category', key: 'check_category', width: 90 },
      {
        title: '问题描述', dataIndex: 'issue_desc', key: 'issue_desc', width: 220,
        render: (v: string | null) => {
          if (!v) return <Text type="secondary">通过</Text>
          return (
            <Paragraph
              ellipsis={{ rows: 2, expandable: true, symbol: '展开' }}
              style={{ marginBottom: 0, whiteSpace: 'pre-wrap', fontSize: 12 }}
            >
              {v}
            </Paragraph>
          )
        },
      },
      {
        title: '修正建议', dataIndex: 'suggestion', key: 'suggestion', width: 180,
        render: (v: string | null) => {
          if (!v) return <Text type="secondary">-</Text>
          return (
            <Paragraph
              ellipsis={{ rows: 2, expandable: true, symbol: '展开' }}
              style={{ marginBottom: 0, whiteSpace: 'pre-wrap', fontSize: 12 }}
              type="warning"
            >
              {v}
            </Paragraph>
          )
        },
      },
      {
        title: '操作', key: 'action', width: 180, fixed: 'right',
        render: (_: unknown, record: ReviewResultItem) => (
          <Space size={[2, 2]} direction="vertical" style={{ alignItems: 'flex-start' }}>
            <Button
              type="link"
              size="small"
              style={{ padding: 0, fontSize: 12 }}
              onClick={() => openDetailDrawer(record)}
            >
              详情
            </Button>
            {canEditResults && (
              <Button
                type="link"
                size="small"
                style={{ padding: 0, fontSize: 12 }}
                onClick={() => openVerdictModal(record)}
              >
                改判
              </Button>
            )}
            {renderDocButtons(record)}
          </Space>
        ),
      },
    ],
    [canEditResults, openDetailDrawer, openVerdictModal, renderDocButtons],
  )

  // ============ 问题详情抽屉 ============

  const renderDetailDrawer = () => {
    const item = detailItem
    if (!item) return null
    const relatedDocs = getRelatedDocs(item)

    const detailEntries = item.detail && typeof item.detail === 'object'
      ? Object.entries(item.detail).filter(([, v]) => v != null && v !== '')
      : []

    // 人工声明的适用范围（E6.5 落 `detail.human_override.applicability`）；
    // **逐字取后端值**，前端不翻译、不推断。
    const override = (item.detail as Record<string, unknown> | undefined)?.human_override
    const humanApplicability =
      override && typeof override === 'object'
        ? ((override as Record<string, unknown>).applicability as string | undefined) ?? null
        : null

    return (
      <Drawer
        title={
          <Space>
            {resultTag(item.result)}
            {severityTag(item.severity)}
            {sourceTag(item.source, item.confidence)}
            {item.status && issueStatusLabel[item.status] ? (
              <Tag>{issueStatusLabel[item.status]}</Tag>
            ) : null}
            <span style={{ fontWeight: 600 }}>{item.check_category || '检查项'}</span>
          </Space>
        }
        placement="right"
        width={560}
        open={detailVisible}
        onClose={closeDetailDrawer}
        footer={
          relatedDocs.length > 0 ? (
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 8, justifyContent: 'flex-end' }}>
              {relatedDocs.map((d) => (
                <Button
                  key={d.doc_id}
                  type="primary"
                  icon={<FileTextOutlined />}
                  onClick={() => {
                    closeDetailDrawer()
                    openOcrDrawer(d.doc_id, d.file_name, toNavDocs(relatedDocs), '本检查项涉及文件')
                  }}
                >
                  {d.file_name}
                </Button>
              ))}
            </div>
          ) : undefined
        }
      >
        {/* 基本信息 */}
        <Descriptions column={1} size="small" bordered style={{ marginBottom: 16 }}>
          {item.check_category && (
            <Descriptions.Item label="检查项">{item.check_category}</Descriptions.Item>
          )}
          {item.doc_type && (
            <Descriptions.Item label="文件类型">{item.doc_type}</Descriptions.Item>
          )}
          {relatedDocs.length > 0 && (
            <Descriptions.Item label="涉及文件">
              <Space size={[4, 4]} wrap>
                {relatedDocs.map((d) => (
                  <Button
                    key={d.doc_id}
                    type="link"
                    size="small"
                    onClick={() => { closeDetailDrawer(); openOcrDrawer(d.doc_id, d.file_name, toNavDocs(relatedDocs), '本检查项涉及文件') }}
                  >
                    {d.file_name}
                  </Button>
                ))}
              </Space>
            </Descriptions.Item>
          )}
        </Descriptions>

        {/* 规则原文 */}
        <Divider orientation="left" plain>规则</Divider>
        <div style={{
          background: '#f5f5f5',
          padding: 12,
          borderRadius: 6,
          whiteSpace: 'pre-wrap',
          fontSize: 13,
          lineHeight: 1.6,
        }}>
          {item.rule_text || '-'}
        </div>

        {/* 问题描述 */}
        <Divider orientation="left" plain>问题描述</Divider>
        <Paragraph style={{ whiteSpace: 'pre-wrap', lineHeight: 1.6 }}>
          {item.issue_desc || '无'}
        </Paragraph>

        {/* 修正建议 */}
        <Divider orientation="left" plain>修正建议</Divider>
        <div style={{
          background: '#fffbe6',
          padding: 12,
          borderRadius: 6,
          whiteSpace: 'pre-wrap',
          fontSize: 13,
          lineHeight: 1.6,
          color: '#ad6800',
        }}>
          {item.suggestion || '无'}
        </div>

        {/*
          Task E7.4 ④ + R1：**两个"适用范围"分列两行，不混同**。
          - 「适用范围（人工声明）」= `detail.human_override.applicability`
            （人工改判时人声明的范围，E6.5 起落库，**不可变**）；
          - 「适用范围（LLM 泛化）」在下面的知识生命周期块里（`KnowledgeLifecycle`，
            随知识行变化）。
          两者语义不同（人声明的 vs LLM 泛化的），因此**不合并成一行**。
        */}
        {humanApplicability && (
          <>
            <Divider orientation="left" plain>适用范围</Divider>
            <Descriptions column={1} size="small" bordered>
              <Descriptions.Item label={HUMAN_APPLICABILITY_LABEL}>
                {humanApplicability}
              </Descriptions.Item>
            </Descriptions>
          </>
        )}

        {/* Task E7.4 ④：本结果实例上的修正知识生命周期与生效范围 */}
        <Divider orientation="left" plain>修正知识</Divider>
        <KnowledgeLifecycle
          subjectType="review_result"
          subjectId={item.id}
          title="本结果的修正知识"
          compact
        />

        {/* 证据字段 */}
        {detailEntries.length > 0 && (
          <>
            <Divider orientation="left" plain>证据字段</Divider>
            <Descriptions column={1} size="small" bordered>
              {detailEntries.map(([k, v]) => (
                <Descriptions.Item label={detailLabelMap[k] || k} key={k}>
                  {formatDetailValue(v)}
                </Descriptions.Item>
              ))}
            </Descriptions>
          </>
        )}

        {relatedDocs.length === 0 && (
          <Paragraph type="secondary" style={{ marginTop: 16, textAlign: 'center', fontSize: 13 }}>
            {item.detail?.skipped_rule_count
              ? `本条为 ${item.detail.skipped_rule_count} 条规则核验项汇总，关联 ${(Array.isArray(item.detail?.doc_types) ? item.detail.doc_types.length : 0)} 类文档`
              : '当前检查项未绑定文件，无法查看原件对照'
            }
          </Paragraph>
        )}
      </Drawer>
    )
  }

  // ============ 原件/OCR 对照抽屉 ============

  const renderOcrDrawer = () => (
    <Drawer
      title={
        <Space>
          <FileSearchOutlined />
          <span>原件 / OCR 对照</span>
          {(ocrDocName || ocrDoc?.file_name || ocrDocId) && (
            <Text strong style={{ fontSize: 13, maxWidth: 360 }} ellipsis>
              {ocrDocName || ocrDoc?.file_name || `文档 ${ocrDocId?.slice(0, 8)}`}
            </Text>
          )}
          {ocrLoading && <Spin size="small" />}
        </Space>
      }
      extra={
        <DocNavButtons
          docs={ocrScope}
          currentId={ocrDocId}
          onNavigate={navigateOcrDoc}
          scopeLabel={ocrScopeLabel}
        />
      }
      placement="right"
      width="88%"
      open={ocrVisible}
      onClose={closeOcrDrawer}
      afterOpenChange={(open) => {
        // 批次 5-2：关闭动画结束后再清空内容，避免关闭动画期间内容闪烁
        // 若动画期间又打开了新文档（ocrVisibleRef 已置回 true），则不要清空
        if (!open && !ocrVisibleRef.current) {
          setOcrDocId(null)
          setOcrDocName(null)
          setOcrDoc(null)
          setOcrLoading(false)
          setOcrScope([])
          setOcrScopeLabel(undefined)
        }
      }}
      destroyOnClose
      styles={{ body: { padding: 16 } }}
    >
      {ocrDoc ? (
        <div style={{ position: 'relative' }}>
          {/* 组内切换时保留旧内容，仅加一层加载遮罩，避免整块闪白 */}
          {ocrLoading && (
            <div
              style={{
                position: 'absolute',
                inset: 0,
                zIndex: 10,
                display: 'flex',
                alignItems: 'center',
                justifyContent: 'center',
                background: 'rgba(255, 255, 255, 0.65)',
              }}
            >
              <Spin size="large" tip="加载 OCR 识别结果中..."><div style={{ padding: 40 }} /></Spin>
            </div>
          )}
          <ErrorBoundary
            title="文档对照视图加载失败"
            description="原始文档预览或 OCR 结果渲染时出错，可点「重试」；若始终失败，请先关闭抽屉再重新打开该文档。"
            resetKey={ocrDoc.id}
          >
            <DocumentCompare
              doc={ocrDoc}
              fileUrl={contractsApi.fileUrl(ocrDoc.id)}
              height="calc(100vh - 160px)"
              editable={canEditResults}
              onSaved={async () => {
                try {
                  const fresh = await contractsApi.getOcr(ocrDoc.id)
                  setOcrDoc(fresh)
                } catch (e) {
                  message.error('刷新 OCR 详情失败: ' + getErrorMessage(e))
                }
              }}
            />
          </ErrorBoundary>
        </div>
      ) : ocrLoading ? (
        <div style={{ textAlign: 'center', padding: 80 }}>
          <Spin size="large" tip="加载 OCR 识别结果中..."><div style={{ padding: 40 }} /></Spin>
        </div>
      ) : (
        <Empty description="无法加载文档信息" />
      )}
    </Drawer>
  )

  // ============ 按文档视图 ============

  const renderDocView = () => {
    if (!byDoc || byDoc.docs.length === 0) return <Empty description="暂无结果" />
    return (
      <div>
        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            gap: 16,
            flexWrap: 'wrap',
            marginBottom: 12,
            padding: '8px 12px',
            background: '#f8fafc',
            border: '1px solid #e2e8f0',
            borderRadius: 6,
            fontSize: 12,
          }}
        >
          <Text type="secondary"><EyeOutlined /> 点击“详情”或“展开”查看完整问题描述</Text>
          <Text type="secondary"><FileTextOutlined /> 点击文档分组右侧“原件对照”查看原件与 OCR</Text>
        </div>
        <Collapse>
        {byDoc.docs.map((d, i) => {
          const failCount = d.results.filter((r) => r.result === 'fail').length
          const unvCount = d.results.filter((r) => r.result === 'unverifiable').length
          const passCount = d.results.filter((r) => r.result === 'pass').length
          return (
            <Collapse.Panel
              key={i}
              header={
                <Space>
                  <Text strong>{d.file_name || '（未绑定文件）'}</Text>
                  {d.doc_type && <Tag>{d.doc_type}</Tag>}
                  {failCount > 0 && <Tag color="red">不通过 {failCount}</Tag>}
                  {unvCount > 0 && <Tag color="gold">无法核验 {unvCount}</Tag>}
                  {passCount > 0 && <Tag color="green">通过 {passCount}</Tag>}
                </Space>
              }
              extra={
                d.doc_id ? (
                  <Button
                    type="link"
                    size="small"
                    icon={<FileTextOutlined />}
                    onClick={(e) => { e.stopPropagation(); openOcrDrawer(d.doc_id!, d.file_name, taskNavDocs, '本次审查的文档') }}
                  >
                    原件对照
                  </Button>
                ) : (
                  <Tooltip title="未绑定文件，无法查看原件">
                    <Text type="secondary" style={{ fontSize: 12 }}>无原件</Text>
                  </Tooltip>
                )
              }
            >
              <Table
                dataSource={d.results}
                columns={docColumns}
                rowKey="id"
                size="small"
                pagination={false}
                scroll={{ x: 760 }}
              />
            </Collapse.Panel>
          )
        })}
        </Collapse>
      </div>
    )
  }

  // ============ Task E6.5：待人工决策轴（同一投影的第二视图） ============

  /**
   * 队列成员**只**由后端分类决定（`item.escalation != null`）；条数用后端
   * `summary.escalation.queue_size` 逐字，前端**绝不用 result/severity 自算**。
   * `summary.escalation` 不存在（`inbox_v2_mode=off`）⇒ 本轴整块不渲染。
   */
  const escalationSummary = byRule?.summary?.escalation
  const queueItems = useMemo(
    () => (escalationSummary ? (byRule?.results || []).filter((r) => r.escalation != null) : []),
    [byRule, escalationSummary],
  )

  const renderEscalationView = () => {
    if (!escalationSummary) return null
    return (
      <div>
        {/* R7 / R2：未入队 ≠ 自动处理；口径写死，绝不写成"没有问题"。
            **本横幅先于任何早返回**：`queue_size=0` 的旧任务恰恰最需要这句话
            （早返回会让 legacy 缺件任务只看到"没有需要决策的项" ⇒ 乐观化）。 */}
        <Alert
          type="warning"
          showIcon
          style={{ marginBottom: 12 }}
          message={`未入队 ≠ 已自动处理（本页队列 ${escalationSummary.queue_size} 条）`}
          description={
            <Space direction="vertical" size={2}>
              <Text style={{ fontSize: 12 }} data-testid="escalation-ledger-note">
                {escalationSummary.ledger === 'absent_no_producer'
                  ? LEGACY_MISSING_LEDGER_NOTE
                  : unknownLedgerNote(escalationSummary.ledger)}
              </Text>
              <Text type="secondary" style={{ fontSize: 12 }}>
                账本状态（后端逐字）：{escalationSummary.ledger}
              </Text>
              <Text type="secondary" style={{ fontSize: 12 }} data-testid="escalation-not-queued-count">
                本任务未入队的 unverifiable 行：{escalationSummary.unverifiable_not_queued}
                （含已受理/已关闭/已改判，或没有任何升级信号的行）。
              </Text>
              <Text type="secondary" style={{ fontSize: 12 }}>
                口径：本页 = 本任务全部结果行；收件箱为每源 top-K 投影，条数不可比。
              </Text>
            </Space>
          }
        />
        {escalationSummary.mode === 'shadow' && (
          <Alert
            type="warning"
            showIcon
            style={{ marginBottom: 12 }}
            message="exceptions.inbox_v2_mode=shadow：本轴只读"
            description={
              <Text style={{ fontSize: 12 }}>
                影子档只投影分类、不允许从卡片写入（与 off 档的写行为一致）；表格内的「改判」旧链路不变。
              </Text>
            }
          />
        )}
        {queueItems.length === 0 && (
          <Empty description="本任务没有需要人决策的审查项 —— 未入队 ≠ 已自动处理，见上方说明" />
        )}
        {queueItems.map((record) => (
          <ReviewEscalationCard
            key={record.id}
            item={record}
            escalation={record.escalation!}
            mode={escalationSummary.mode}
            applicabilityValues={escalationSummary.applicability_values || []}
            canEdit={canEditResults}
            onSubmitOverride={(payload) => submitEscalationOverride(record, payload)}
            onOpenInbox={() => navigate('/exceptions')}
            onOpenDetail={() => openDetailDrawer(record)}
          />
        ))}
      </div>
    )
  }

  // ============ 渲染 ============

  const summary = byRule?.summary || {}
  const selectedTask = tasks.find((t) => t.id === selectedId)

  return (
    <div>
      <PageHeader
        title="审查结果展示"
        subtitle="按规则维度与文档维度查看审查明细，支持任务历史切换"
        icon={<FileSearchOutlined />}
        extra={
          <Button icon={<ReloadOutlined />} onClick={() => loadTasks()} loading={tasksLoading}>
            刷新任务列表
          </Button>
        }
      />

      <Card size="small" style={{ marginTop: 16, marginBottom: 16 }} loading={tasksLoading}>
        <Row gutter={[16, 8]} align="middle">
          <Col flex="auto">
            <Space size={8} wrap>
              <FileSearchOutlined />
              <Text strong>审查任务</Text>
              {selectedTask && (
                <Tag color={statusColor[selectedTask.status]}>
                  {statusLabel[selectedTask.status] || selectedTask.status}
                </Tag>
              )}
            </Space>
          </Col>
          <Col xs={24} sm={14} md={10} lg={8} xl={6}>
            <Select
              value={selectedId}
              placeholder={tasks.length > 0 ? '选择审查任务' : '暂无审查任务'}
              onChange={(id: string) => onSelect(id)}
              style={{ width: '100%' }}
              showSearch
              optionFilterProp="label"
              options={tasks.map((t) => ({
                value: t.id,
                label: `${t.contract_no || t.contract_id.slice(0, 8)} · ${statusLabel[t.status] || t.status} · ${dayjs(t.start_time).format('MM-DD HH:mm')}`,
              }))}
            />
          </Col>
        </Row>
      </Card>

      {!selectedId || !byRule ? (
        <Card><Empty description={selectedId ? '加载中...' : '请选择审查任务查看结果'} /></Card>
      ) : (
        <>
          {/* 任务摘要 + 统计合并到一行,降低纵向信息密度 */}
          <Card size="small" style={{ marginBottom: 16 }} styles={{ body: { padding: '12px 16px' } }}>
            <Row gutter={[24, 8]} align="middle">
              <Col flex="auto">
                <Space size={8} wrap>
                  <Text strong style={{ fontSize: 14 }}>{selectedTask?.contract_no || '合同'}</Text>
                  <Text type="secondary" style={{ fontSize: 12 }}>
                    {dayjs(selectedTask?.start_time).format('YYYY-MM-DD HH:mm:ss')}
                  </Text>
                </Space>
              </Col>
              <Col>
                <Space size={20} wrap>
                  <Statistic title="总检查项" value={summary.total || 0} valueStyle={{ fontSize: 20 }} />
                  <Statistic title="通过" value={summary.pass || 0} valueStyle={{ color: '#52c41a', fontSize: 20 }} />
                  <Statistic title="不通过" value={summary.fail || 0} valueStyle={{ color: '#ff4d4f', fontSize: 20 }} />
                  <Statistic title="无法核验" value={summary.unverifiable || 0} valueStyle={{ color: '#faad14', fontSize: 20 }} />
                </Space>
              </Col>
            </Row>
          </Card>

          {/* 结果 Tabs：`off` 档仍是**恰好 2 个**（既有的按规则 / 按文档），零新 Tag */}
          <Card>
                <Tabs
                  activeKey={(() => {
                    const keys = [...(escalationSummary ? ['escalation'] : []), 'rule', 'doc']
                    const needsAttention = Boolean(
                      escalationSummary &&
                        (escalationSummary.queue_size > 0 ||
                          escalationSummary.unverifiable_not_queued > 0),
                    )
                    const preferred = userTab ?? (needsAttention ? 'escalation' : 'rule')
                    return keys.includes(preferred) ? preferred : 'rule'
                  })()}
                  onChange={setUserTab}
                  items={[
                    ...(escalationSummary
                      ? [
                          {
                            key: 'escalation',
                            // N **逐字**取后端 `summary.escalation.queue_size`（前端不自算）
                            label: `待人工决策 (${escalationSummary.queue_size})`,
                            children: renderEscalationView(),
                          },
                        ]
                      : []),
                    {
                      key: 'rule',
                      label: `按规则视图 (${byRule.results.length})`,
                      children: (
                        <div>
                          <div
                            style={{
                              display: 'flex',
                              alignItems: 'center',
                              gap: 16,
                              flexWrap: 'wrap',
                              marginBottom: 12,
                              padding: '8px 12px',
                              background: '#f8fafc',
                              border: '1px solid #e2e8f0',
                              borderRadius: 6,
                              fontSize: 12,
                            }}
                          >
                            <Text type="secondary">
                              <EyeOutlined /> 点击“详情”或“展开”查看完整问题描述和修正建议
                            </Text>
                            <Text type="secondary">
                              <FileTextOutlined /> 点击操作栏文件名按钮查看原件与 OCR 识别内容
                            </Text>
                          </div>
                          <Table
                            dataSource={byRule.results}
                            columns={ruleColumns}
                            rowKey="id"
                            size="small"
                            loading={loading}
                            pagination={{
                              pageSize: 10,
                              showSizeChanger: true,
                              pageSizeOptions: [10, 20, 50],
                            }}
                            scroll={{ x: 900 }}
                            rowClassName={(row: ReviewResultItem) =>
                              row.result === 'fail'
                                ? 'row-fail'
                                : row.result === 'unverifiable'
                                  ? 'row-unverifiable'
                                  : ''
                            }
                          />
                        </div>
                      ),
                    },
                    {
                      key: 'doc',
                      label: `按文档视图 (${byDoc?.docs.length || 0})`,
                      children: renderDocView(),
                    },
                  ]}
                />
          </Card>
        </>
      )}

      {/* Drawers */}
      {renderDetailDrawer()}
      {renderOcrDrawer()}

      {/* 人工改判：模型判错时人工给结论，修正回灌判定提示词 */}
      <Modal
        title="人工改判"
        open={verdictModal.open}
        onCancel={() => setVerdictModal((s) => ({ ...s, open: false }))}
        onOk={submitVerdict}
        okText="确认改判"
        confirmLoading={verdictSaving}
        destroyOnHidden
      >
        <Space direction="vertical" size={12} style={{ width: '100%' }}>
          <Alert
            type="info"
            showIcon
            message="改判会作为本租户的人工裁定回灌给模型"
            description="同一类判定下次由模型直接按人工结论给出，不需要再改一次；请填写改判依据，便于复核与回灌。"
          />
          {verdictModal.record && (
            <Text type="secondary" style={{ fontSize: 12 }}>
              规则：{verdictModal.record.rule_text || '-'}
              {verdictModal.record.issue_desc ? `；模型原判：${verdictModal.record.issue_desc}` : ''}
            </Text>
          )}
          <div>
            <Text strong>判定结论</Text>
            <Select
              style={{ width: '100%', marginTop: 4 }}
              value={verdictModal.result}
              onChange={(v) => setVerdictModal((s) => ({ ...s, result: v }))}
              options={[
                { value: 'pass', label: '通过' },
                { value: 'fail', label: '不通过' },
                { value: 'unverifiable', label: '无法核验' },
              ]}
            />
          </div>
          <div>
            <Text strong>改判依据（建议填写）</Text>
            <Input.TextArea
              rows={3}
              style={{ marginTop: 4 }}
              maxLength={500}
              showCount
              value={verdictModal.note}
              onChange={(e) => setVerdictModal((s) => ({ ...s, note: e.target.value }))}
              placeholder="例如：两值差异在合同约定容差内，应为通过；或签字栏已由部门负责人签署。"
            />
          </div>
        </Space>
      </Modal>
    </div>
  )
}
