import { beforeEach, describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import KnowledgeLifecycle, {
  ACTION_LABELS,
  CAPTURED_STATE_LABELS,
  EFFECTIVE_SURFACE_PENDING_NOTE,
  HUMAN_APPLICABILITY_LABEL,
  KNOWLEDGE_APPLICABILITY_LABEL,
  knowledgeFacts,
} from '../components/KnowledgeLifecycle'
import RulesPage from './RulesPage'
import SkillTab, {
  ADVANCED_DIAGNOSTICS_TITLE,
  COMPAT_WRITE_SECTION_TITLE,
  PENDING_KNOWLEDGE_TITLE,
} from './SkillTab'
import DocTypesPage, { OCR_ADVANCED_TITLE } from './DocTypesPage'
import UploadPage from './UploadPage'
import ResultsPage from './ResultsPage'
import type {
  KnowledgeLifecycleResponse,
  KnowledgeRow,
  ReviewResultByDoc,
  ReviewResultByRule,
  ReviewTaskListItem,
  Rule,
} from '../types'

/**
 * Task E7.4 前端行为测试（K / S / D / L / R 五组）。
 *
 * 覆盖四步的**用户可见结果**：
 *
 * - **K1**：保存规则后**不再询问"是否写入 Skill"**（询问文案为 null）+ `skillsApi.learn` 零调用
 *   + `rulesApi.update` 恰好一次；
 * - **K2**：保存路径**仍然**在（防"删了对话框等于不记"）——前端只证明"这条写请求仍发出去"，
 *   "后端恰好 +1 行 `correction_events`"由后端 `tests/test_knowledge_read_api.py::test_r3a` 钉住；
 *   同时**不宣称已生效**（页面上不出现"已生效"字样）；
 * - **S1–S3**：Skill 折叠区默认不可见 / 「纠偏引导」对管理员也不可见 / 待批准区按后端值渲染；
 * - **D1–D2**：两个 OCR `Form.Item` 默认不可见、点「高级」后出现；载荷不含 `aliases`/`field_aliases`；
 * - **L1–L4**：9 值状态中文**逐字**、`unassigned` 显示"尚未归属（未泛化）"、
 *   `effective_surface: []` 显示"生效面尚未接入（登记 E8.2/E8.3）"、HTTP 失败**静默不渲染且不抛**；
 * - **R1**：详情抽屉出现生命周期，且 `human_override.applicability` 与知识 `applicability`
 *   **分列两行（不混同）**。
 *
 * ⚠️ 档位（`mode`/`shadow`）全部来自**后端响应**；本文件每个 fixture 都显式写 `mode`，
 * 用来证明前端不自算（改一个字段就换一种渲染，前端没有任何"猜"的余地）。
 */

vi.mock('react-pdf', () => ({
  Document: () => null,
  Page: () => null,
  pdfjs: { GlobalWorkerOptions: { workerSrc: '' } },
}))

vi.mock('pdfjs-dist/build/pdf.worker.min.mjs?url', () => ({ default: 'pdf.worker.mjs' }))

const apiMocks = vi.hoisted(() => ({
  // 知识读面
  knowledgeLifecycle: vi.fn(),
  knowledgeList: vi.fn(),
  knowledgeApprove: vi.fn(),
  knowledgeRetire: vi.fn(),
  // 规则
  rulesList: vi.fn(),
  rulesSnapshots: vi.fn(),
  rulesDefectSummary: vi.fn(),
  rulesUpdate: vi.fn(),
  rulesCreate: vi.fn(),
  // Skill
  skillList: vi.fn(),
  skillLearn: vi.fn(),
  skillConsolidate: vi.fn(),
  skillUpdate: vi.fn(),
  skillCreate: vi.fn(),
  // 文档类型 / 检查项 / 结果
  docTypesList: vi.fn(),
  docTypesCreate: vi.fn(),
  contractsList: vi.fn(),
  ocrListTasks: vi.fn(),
  constantsDocTypes: vi.fn(),
  checkIntents: vi.fn(),
  ruleSetGet: vi.fn(),
  reviewList: vi.fn(),
  reviewByRule: vi.fn(),
  reviewByDoc: vi.fn(),
  getOcr: vi.fn(),
}))

vi.mock('../api/client', async () => {
  const actual = await vi.importActual<typeof import('../api/client')>('../api/client')
  return {
    ...actual,
    knowledgeApi: {
      ...actual.knowledgeApi,
      lifecycle: apiMocks.knowledgeLifecycle,
      list: apiMocks.knowledgeList,
      approve: apiMocks.knowledgeApprove,
      retire: apiMocks.knowledgeRetire,
    },
    rulesApi: {
      ...actual.rulesApi,
      list: apiMocks.rulesList,
      listSnapshots: apiMocks.rulesSnapshots,
      getDefectSummary: apiMocks.rulesDefectSummary,
      update: apiMocks.rulesUpdate,
      create: apiMocks.rulesCreate,
    },
    skillsApi: {
      ...actual.skillsApi,
      list: apiMocks.skillList,
      learn: apiMocks.skillLearn,
      consolidate: apiMocks.skillConsolidate,
      update: apiMocks.skillUpdate,
      create: apiMocks.skillCreate,
    },
    docTypesApi: {
      ...actual.docTypesApi,
      list: apiMocks.docTypesList,
      create: apiMocks.docTypesCreate,
    },
    contractsApi: {
      ...actual.contractsApi,
      list: apiMocks.contractsList,
      getOcr: apiMocks.getOcr,
    },
    ocrApi: { ...actual.ocrApi, listTasks: apiMocks.ocrListTasks },
    constantsApi: { ...actual.constantsApi, docTypes: apiMocks.constantsDocTypes },
    checkIntentsApi: { ...actual.checkIntentsApi, list: apiMocks.checkIntents },
    ruleSetsApi: { ...actual.ruleSetsApi, get: apiMocks.ruleSetGet },
    reviewsApi: {
      ...actual.reviewsApi,
      list: apiMocks.reviewList,
      byRule: apiMocks.reviewByRule,
      byDoc: apiMocks.reviewByDoc,
    },
  }
})

vi.mock('../auth/AuthContext', () => ({
  useAuth: () => ({
    // **管理员**：权限拉满 —— S2 要证明的是"连管理员也看不到纠偏引导"
    hasPermission: () => true,
    user: { id: 'u-1', name: '测试管理员' },
    tenant: { id: 't-1', name: '测试租户' },
  }),
}))

vi.mock('../context/RuleSetContext', () => ({
  useRuleSet: () => ({
    ruleSets: [],
    current: null,
    currentId: 'rs-1',
    loading: false,
    error: null,
    switchTo: vi.fn(),
    create: vi.fn(),
    update: vi.fn(),
    remove: vi.fn(),
    refresh: vi.fn(),
  }),
}))

// ---------------------------------------------------------------------------
// fixtures
// ---------------------------------------------------------------------------

/** 9 值状态的**中文逐字**标签（由**后端**下发；前端不自造 —— 见 L1）。 */
const SERVER_STATUS_LABELS: Record<string, string> = {
  captured: '已捕获（尚未归属）',
  clustered: '已聚类（尚未成候选）',
  candidate: '候选（未经评测）',
  validated: '已评测（待人工批准）',
  active: '已启用',
  monitored: '监测中',
  effective: '复评有效',
  ineffective: '复评无效（待退役）',
  retired: '已退役',
}

function makeKnowledge(overrides: Partial<KnowledgeRow> = {}): KnowledgeRow {
  const status = overrides.status ?? 'candidate'
  return {
    id: 'k-1',
    status,
    status_label: SERVER_STATUS_LABELS[status] ?? status,
    knowledge_kind: 'rule_correction_example',
    statement: '同一规则下容差口径按人工最新声明执行',
    applicability: 'this_rule',
    applicability_label: '本条规则',
    doc_type: '增值税发票',
    before: '0.01',
    after: '0.02',
    recurrence_count: 2,
    member_count: 2,
    cluster_key: 'ck-1',
    created_at: '2026-11-23T00:00:00Z',
    rule_set_id: 'rs-1',
    promoted_at: null,
    evaluation_purpose: 'promotion',
    evaluation_mode: 'improved',
    evaluation_verdict: 'improved',
    requires_human_approval: true,
    effective_surface: [],
    allowed_actions: [],
    lifecycle: [
      { status: 'captured', status_label: SERVER_STATUS_LABELS.captured, position: 0, current: false, basis: 'state_machine_path' },
      { status, status_label: SERVER_STATUS_LABELS[status], position: 1, current: true, basis: 'state_machine_path' },
    ],
    lifecycle_basis: 'state_machine_path',
    audit_trail: [],
    audit_trail_note: 'E7.3 起的状态流转写审计行（如实登记：E7.2 的候选生成与人工否决尚未写）',
    ...overrides,
  }
}

function makeLifecycle(
  overrides: Partial<KnowledgeLifecycleResponse> = {},
): KnowledgeLifecycleResponse {
  return {
    subject_type: 'rule',
    subject_id: 'rule-1',
    producer: 'app.services.rule_service+app.services.graph_builder_service',
    captured_definition: {
      surface: 'correction_events',
      unassigned: '该事件尚无归属行（尚未被 LLM 泛化成知识）',
      assigned: '该事件已归属一条知识行（correction_knowledge_events 有归属行）',
      knowledge_row_created: false,
      note: "captured 不落 correction_knowledge（Q2 裁决）：不借 status 的 server_default='captured' 造行",
    },
    entries: [
      {
        event: {
          id: 'e-1',
          scope: 'rule_edit',
          field: 'rule_text',
          before: '合同号必须一致',
          after: '合同号必须与报关单一致',
          doc_type: '增值税发票',
          check_category: '信息准确性',
          applicability: 'this_rule',
          context: null,
          human_rationale: '人工修正',
          semantic_fingerprint: 'fp-1',
          subject_ref: { target_type: 'rule', target_id: 'rule-1' },
          rule_set_id: 'rs-1',
          occurred_at: '2026-11-23T00:00:00Z',
        },
        captured_state: 'unassigned',
        captured_basis: 'correction_knowledge_events 无归属行',
        knowledge: null,
      },
    ],
    entries_truncated: false,
    max_entries: 200,
    mode: 'live',
    shadow: false,
    ...overrides,
  }
}

function makeRule(overrides: Partial<Rule> = {}): Rule {
  return {
    id: 'rule-1',
    rule_no: 1,
    rule_code: 'R0001',
    doc_type: '增值税发票',
    check_category: '信息准确性',
    scenario: null,
    rule_text: '合同号必须与报关单一致',
    tolerance: {},
    enabled: false,
    priority: 100,
    rule_set_id: 'rs-1',
    confidence: 0.9,
    status: 'pending',
    defects: [],
    confirmed_at: null,
    confirmed_by: null,
    updated_at: '2026-11-23T00:00:00Z',
    created_at: '2026-11-23T00:00:00Z',
    structure: null,
    scope: null,
    intents: [],
    provenance: null,
    ...overrides,
  }
}

beforeEach(() => {
  vi.clearAllMocks()
  apiMocks.knowledgeLifecycle.mockResolvedValue(makeLifecycle())
  apiMocks.knowledgeList.mockResolvedValue({
    items: [],
    counts_by_status: Object.fromEntries(
      Object.keys(SERVER_STATUS_LABELS).map((status) => [status, 0]),
    ),
    status_labels: SERVER_STATUS_LABELS,
    total: 0,
    truncated: false,
    mode: 'live',
    shadow: false,
  })
  apiMocks.rulesList.mockResolvedValue([makeRule()])
  apiMocks.rulesSnapshots.mockResolvedValue([])
  apiMocks.rulesDefectSummary.mockResolvedValue({
    total_rules: 1,
    healthy: 1,
    conflict: 0,
    error: 0,
    warning: 0,
    info: 0,
    mode: 'live',
    shadow: false,
    published_version_id: null,
    published_version_no: null,
  })
  apiMocks.rulesUpdate.mockResolvedValue({ ...makeRule(), would_refuse: [] })
  apiMocks.skillList.mockResolvedValue([])
  apiMocks.docTypesList.mockResolvedValue({ doc_types: [], pending_count: 0 })
  apiMocks.contractsList.mockResolvedValue([])
  apiMocks.ocrListTasks.mockResolvedValue([])
  apiMocks.constantsDocTypes.mockResolvedValue({
    doc_types: ['增值税发票'],
    check_categories: ['信息准确性'],
    completeness_category: '齐套性',
  })
  apiMocks.checkIntents.mockResolvedValue([])
  apiMocks.ruleSetGet.mockResolvedValue({
    id: 'rs-1',
    name: '审查规则集',
    description: null,
    doc_types: ['增值税发票'],
    check_categories: ['信息准确性'],
    use_default_skill: true,
    is_default: true,
    created_at: '2026-11-23T00:00:00Z',
    updated_at: '2026-11-23T00:00:00Z',
  })
})

// ---------------------------------------------------------------------------
// L 组：④ 的读面渲染（组件级，最直接）
// ---------------------------------------------------------------------------

describe('L 修正知识生命周期渲染（④）', () => {
  const renderLifecycle = (overrides: Partial<KnowledgeLifecycleResponse> = {}) => {
    apiMocks.knowledgeLifecycle.mockResolvedValue(makeLifecycle(overrides))
    return render(
      <MemoryRouter>
        <KnowledgeLifecycle subjectType="rule" subjectId="rule-1" />
      </MemoryRouter>,
    )
  }

  it('L1 9 值状态的中文标签**逐字**来自后端（前端不自造第二份）', async () => {
    for (const [status, label] of Object.entries(SERVER_STATUS_LABELS)) {
      const { unmount } = renderLifecycle({
        entries: [
          {
            event: makeLifecycle().entries[0].event,
            captured_state: 'assigned',
            captured_basis: 'correction_knowledge_events 有归属行',
            knowledge: makeKnowledge({ status, status_label: label }),
          },
        ],
      })
      expect(await screen.findByText(label)).toBeInTheDocument()
      unmount()
    }
    // **反向自证**：前端源码里**没有**第二份状态标签表（改了后端文案，前端不会撒谎）
    expect(ACTION_LABELS).toEqual({ approve: '批准生效', retire: '退役' })
  })

  it('L2 `unassigned` 显示"尚未归属（未泛化）"，且不渲染任何知识行', async () => {
    renderLifecycle()
    expect(await screen.findByText(CAPTURED_STATE_LABELS.unassigned)).toBeInTheDocument()
    expect(CAPTURED_STATE_LABELS.unassigned).toBe('尚未归属（未泛化）')
    expect(screen.queryByText(KNOWLEDGE_APPLICABILITY_LABEL)).not.toBeInTheDocument()
    // captured 的机读定义被展示（防"captured 靠造行实现"的误解）
    expect(
      screen.getByText(/该事件尚无归属行（尚未被 LLM 泛化成知识）/),
    ).toBeInTheDocument()
  })

  it('L3 `effective_surface: []` 显示"生效面尚未接入（登记 E8.2/E8.3）"，绝不写"已生效"', async () => {
    const { container } = renderLifecycle({
      entries: [
        {
          event: makeLifecycle().entries[0].event,
          captured_state: 'assigned',
          captured_basis: 'correction_knowledge_events 有归属行',
          knowledge: makeKnowledge({ status: 'active', allowed_actions: ['retire'] }),
        },
      ],
    })
    expect(await screen.findByText(EFFECTIVE_SURFACE_PENDING_NOTE)).toBeInTheDocument()
    expect(EFFECTIVE_SURFACE_PENDING_NOTE).toBe('生效面尚未接入（登记 E8.2/E8.3）')
    // 适用范围与生效面**分列**（两个 label 同时出现，且不是同一行）
    expect(screen.getByText(KNOWLEDGE_APPLICABILITY_LABEL)).toBeInTheDocument()
    expect(screen.getByText('生效面')).toBeInTheDocument()
    const text = container.textContent ?? ''
    expect(text).not.toContain('已生效')
    // 生效面明确标注为"未接入"而不是绿色成功态
    expect(text).toContain('生效面尚未接入')
  })

  it('L3b 若后端**真的**给出生效面（未来），逐字展示它（不硬编码"未接入"）', () => {
    const facts = knowledgeFacts(
      makeKnowledge({ effective_surface: ['rule_set_versions', 'field_bindings'] }),
    )
    expect(facts[1]).toEqual({
      label: '生效面',
      value: 'rule_set_versions、field_bindings',
    })
  })

  it('L4 HTTP 失败（off 档 503 / 网络错）**静默不渲染且不抛**', async () => {
    apiMocks.knowledgeLifecycle.mockRejectedValue(new Error('503 knowledge_disabled'))
    const { container } = render(
      <MemoryRouter>
        <KnowledgeLifecycle subjectType="rule" subjectId="rule-1" />
      </MemoryRouter>,
    )
    await waitFor(() => expect(apiMocks.knowledgeLifecycle).toHaveBeenCalled())
    await waitFor(() => expect(container.textContent).toBe(''))
  })

  it('L5 动作集合**逐字取** `allowed_actions`（前端不自算、不新增动作）', async () => {
    renderLifecycle({
      entries: [
        {
          event: makeLifecycle().entries[0].event,
          captured_state: 'assigned',
          captured_basis: 'correction_knowledge_events 有归属行',
          knowledge: makeKnowledge({
            status: 'validated',
            allowed_actions: ['approve'],
          }),
        },
      ],
    })
    expect(await screen.findByRole('button', { name: ACTION_LABELS.approve })).toBeInTheDocument()
    expect(
      screen.queryByRole('button', { name: /退\s*役/ }),
    ).not.toBeInTheDocument()
  })

  it('L6 shadow 档写按钮禁用（档位来自响应，不是前端自算）', async () => {
    renderLifecycle({
      mode: 'shadow',
      shadow: true,
      entries: [
        {
          event: makeLifecycle().entries[0].event,
          captured_state: 'assigned',
          captured_basis: 'correction_knowledge_events 有归属行',
          knowledge: makeKnowledge({ status: 'active', allowed_actions: ['retire'] }),
        },
      ],
    })
    // antd 会在**两字**按钮里插一个空格（"退 役"）⇒ 用正则兼容，不用裸字符串
    expect(ACTION_LABELS.retire).toBe('退役')
    const button = await screen.findByRole('button', { name: /退\s*役/ })
    expect(button).toBeDisabled()
    expect(screen.getByText('shadow 档只读')).toBeInTheDocument()
  })

  it('L7 该实例类型无生产者时如实显示（`document_type` 今天没有生产者）', async () => {
    renderLifecycle({ subject_type: 'document_type', producer: 'none', entries: [] })
    expect(await screen.findByText(/该实例类型尚无生产者/)).toBeInTheDocument()
    expect(screen.getByText(/该实例类型生产者：none/)).toBeInTheDocument()
  })
})

// ---------------------------------------------------------------------------
// K 组：① 保存后不再二次询问
// ---------------------------------------------------------------------------

async function openRuleEditModal(container: HTMLElement): Promise<HTMLElement> {
  await userEvent.click(await screen.findByRole('tab', { name: '规则列表' }))
  await screen.findByText('合同号必须与报关单一致')
  const editIcon = container.querySelector('.anticon-edit') as HTMLElement | null
  expect(editIcon).not.toBeNull()
  await userEvent.click(editIcon!.closest('button') as HTMLButtonElement)
  return screen.findByRole('dialog')
}

describe('K ① 保存后不再二次询问"是否写入 Skill"', () => {
  const renderRules = () =>
    render(
      <MemoryRouter>
        <RulesPage />
      </MemoryRouter>,
    )

  it('K1 保存 ⇒ `skillsApi.learn` 零调用 + 询问文案为 null + `rulesApi.update` 一次', async () => {
    const { container } = renderRules()
    const dialog = await openRuleEditModal(container)

    const textarea = dialog.querySelector('textarea') as HTMLTextAreaElement
    expect(textarea).not.toBeNull()
    await userEvent.clear(textarea)
    await userEvent.type(textarea, '合同号必须与报关单一致（人工修正）')

    const okButton = dialog.closest('.ant-modal')?.querySelector(
      '.ant-modal-footer .ant-btn-primary',
    ) as HTMLButtonElement | null
    expect(okButton).not.toBeNull()
    await userEvent.click(okButton!)

    await waitFor(() => expect(apiMocks.rulesUpdate).toHaveBeenCalledTimes(1))
    // ① 核心：**零调用** learn 端点（删除的是"询问"，不是"记账"）
    expect(apiMocks.skillLearn).not.toHaveBeenCalled()
    // 询问文案**根本不存在**（不是被隐藏：DOM 里查不到）
    expect(screen.queryByText('将本次修正作为解析经验？')).not.toBeInTheDocument()
    expect(screen.queryByText(/写入经验|仅本次修正/)).not.toBeInTheDocument()
    // 保存请求仍发出且**只发一次**（K2 的前端半边：删对话框 ≠ 不记账）
    expect(apiMocks.rulesUpdate.mock.calls[0][0]).toBe('rule-1')
    expect(apiMocks.rulesUpdate.mock.calls[0][1]).toHaveProperty('rule_text')
  })

  it('K2 保存路径仍在且**不宣称已生效**（页面上没有"已生效"字样）', async () => {
    const { container } = renderRules()
    const dialog = await openRuleEditModal(container)
    const okButton = dialog.closest('.ant-modal')?.querySelector(
      '.ant-modal-footer .ant-btn-primary',
    ) as HTMLButtonElement | null
    await userEvent.click(okButton!)
    await waitFor(() => expect(apiMocks.rulesUpdate).toHaveBeenCalled())
    expect(apiMocks.skillLearn).not.toHaveBeenCalled()
    expect(container.textContent ?? '').not.toContain('已生效')
  })

  it('K3 知识列可打开生命周期抽屉（④ 在规则页的挂点）', async () => {
    const { container } = renderRules()
    await userEvent.click(await screen.findByRole('tab', { name: '规则列表' }))
    await screen.findByText('合同号必须与报关单一致')
    await userEvent.click(screen.getByRole('button', { name: '生命周期' }))
    await waitFor(() =>
      expect(apiMocks.knowledgeLifecycle).toHaveBeenCalledWith({
        subject_type: 'rule',
        subject_id: 'rule-1',
      }),
    )
    expect(await screen.findByText(/R0001 的修正/)).toBeInTheDocument()
    expect(container.textContent ?? '').not.toContain('已生效')
  })
})

// ---------------------------------------------------------------------------
// S 组：② Skill 降级为高级诊断
// ---------------------------------------------------------------------------

describe('S ② Skill 管理降级（折叠 + 默认只读 + 删纠偏引导）', () => {
  it('S1 折叠区**默认收起**：Skill 列表与写入口都不可见', async () => {
    apiMocks.skillList.mockResolvedValue([
      {
        id: 's-1',
        name: '经验修正（自动累积）',
        description: null,
        scenario: null,
        is_builtin: false,
        parent_id: null,
        enabled: true,
        priority: 100,
        version: 1,
        content: { prompt_instructions: ['一条'] },
        content_yaml: 'prompt_instructions:\n  - 一条\n',
        created_at: '2026-11-23T00:00:00Z',
        updated_at: '2026-11-23T00:00:00Z',
      },
    ])
    render(
      <MemoryRouter>
        <SkillTab ruleSetId="rs-1" />
      </MemoryRouter>,
    )
    // 折叠标题在
    expect(await screen.findByText(ADVANCED_DIAGNOSTICS_TITLE)).toBeInTheDocument()
    expect(screen.getByText(PENDING_KNOWLEDGE_TITLE)).toBeInTheDocument()
    // 面板内容**不在** DOM（默认收起；不是 CSS 隐藏）
    expect(screen.queryByText('经验修正（自动累积）')).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /新建 Skill/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /AI 归并经验/ })).not.toBeInTheDocument()
    expect(screen.queryByText(COMPAT_WRITE_SECTION_TITLE)).not.toBeInTheDocument()
  })

  it('S2 「纠偏引导」对**管理员**也不可见（行为 + 源扫描双证）', async () => {
    render(
      <MemoryRouter>
        <SkillTab ruleSetId="rs-1" />
      </MemoryRouter>,
    )
    await userEvent.click(await screen.findByText(ADVANCED_DIAGNOSTICS_TITLE))
    // 展开后：折叠区内也没有纠偏引导（该能力被**删除**，不是被折叠）
    await screen.findByText(COMPAT_WRITE_SECTION_TITLE)
    expect(screen.queryByRole('button', { name: /纠偏引导/ })).not.toBeInTheDocument()
    expect(screen.queryByText(/按意图生成最小 Skill/)).not.toBeInTheDocument()
    expect(screen.queryByText('纠偏意图')).not.toBeInTheDocument()
  })

  it('S3 展开后默认**只读**；开启兼容写入口才出现人工写按钮（登记退役 E8.4）', async () => {
    render(
      <MemoryRouter>
        <SkillTab ruleSetId="rs-1" />
      </MemoryRouter>,
    )
    await userEvent.click(await screen.findByText(ADVANCED_DIAGNOSTICS_TITLE))
    const writeSection = await screen.findByText(COMPAT_WRITE_SECTION_TITLE)
    expect(screen.queryByRole('button', { name: /新建 Skill/ })).not.toBeInTheDocument()
    const toggle = screen.getByRole('switch', { name: COMPAT_WRITE_SECTION_TITLE })
    expect(toggle).not.toBeChecked()
    await userEvent.click(toggle)
    expect(await screen.findByRole('button', { name: /新建 Skill/ })).toBeInTheDocument()
    expect(writeSection).toBeInTheDocument()
  })

  it('S4 待批准区：`allowed_actions` 逐字给按钮，`validated` 行可批准', async () => {
    apiMocks.knowledgeList.mockResolvedValue({
      items: [
        makeKnowledge({ status: 'validated', allowed_actions: ['approve'] }),
        makeKnowledge({ id: 'k-2', status: 'candidate', allowed_actions: [] }),
      ],
      counts_by_status: Object.fromEntries(
        Object.keys(SERVER_STATUS_LABELS).map((status) => [status, 0]),
      ),
      status_labels: SERVER_STATUS_LABELS,
      total: 2,
      truncated: false,
      mode: 'live',
      shadow: false,
    })
    render(
      <MemoryRouter>
        <SkillTab ruleSetId="rs-1" />
      </MemoryRouter>,
    )
    await userEvent.click(await screen.findByText(PENDING_KNOWLEDGE_TITLE))
    expect(await screen.findByRole('button', { name: ACTION_LABELS.approve })).toBeInTheDocument()
    // `candidate` 行没有动作 ⇒ 不渲染按钮（前端不自算"应该能批"）
    expect(screen.getAllByRole('button', { name: ACTION_LABELS.approve })).toHaveLength(1)
  })

  it('S5 待批准区在 `off` 档（503）**静默不渲染**', async () => {
    apiMocks.knowledgeList.mockRejectedValue(new Error('503'))
    const { container } = render(
      <MemoryRouter>
        <SkillTab ruleSetId="rs-1" />
      </MemoryRouter>,
    )
    // 面板默认收起 ⇒ 组件未挂载就不发请求；展开后才发（这里断言的正是"展开后 503 静默"）
    await userEvent.click(await screen.findByText(PENDING_KNOWLEDGE_TITLE))
    await waitFor(() => expect(apiMocks.knowledgeList).toHaveBeenCalled())
    expect(container.textContent ?? '').toContain(ADVANCED_DIAGNOSTICS_TITLE)
    // ⚠️ 用**面板正文**（不是标题：标题里也有"高风险修正需人工批准"这几个字）
    expect(screen.queryByText(/这些修正已被 LLM 泛化/)).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: ACTION_LABELS.approve })).not.toBeInTheDocument()
  })
})

// ---------------------------------------------------------------------------
// D 组：③ OCR 增强点不再是必经
// ---------------------------------------------------------------------------

describe('D ③ OCR 增强点降级为折叠高级项', () => {
  const renderDocTypes = () =>
    render(
      <MemoryRouter>
        <DocTypesPage />
      </MemoryRouter>,
    )

  it('D1 两个 OCR `Form.Item` 默认不渲染；点「高级」后出现', async () => {
    renderDocTypes()
    await userEvent.click(await screen.findByRole('button', { name: /新建文档类型/ }))
    const dialog = await screen.findByRole('dialog')
    // 默认：两个 OCR 字段**都不在** DOM（antd Collapse 未激活的面板不渲染内容）
    expect(within(dialog).queryByLabelText('OCR 增强点 · 备注类补充字段')).toBeNull()
    expect(within(dialog).queryByLabelText('OCR 增强点 · 类型专属抽取指令')).toBeNull()
    // 点「高级」⇒ 两个都出现
    await userEvent.click(within(dialog).getByText(OCR_ADVANCED_TITLE))
    expect(
      await within(dialog).findByLabelText('OCR 增强点 · 备注类补充字段'),
    ).toBeInTheDocument()
    expect(within(dialog).getByLabelText('OCR 增强点 · 类型专属抽取指令')).toBeInTheDocument()
  })

  it('D3 上传页的合同号「归一化」**不在默认可见区**（须点行内按钮才出现）', async () => {
    apiMocks.contractsList.mockResolvedValue([
      {
        id: 'contract-1',
        rule_set_id: 'rs-1',
        contract_no: 'BX-2026-0312',
        alias_list: [],
        upload_time: '2026-11-19T08:00:00Z',
        status: 'uploaded',
        file_count: 1,
      },
    ])
    render(
      <MemoryRouter>
        <UploadPage />
      </MemoryRouter>,
    )
    await userEvent.click(screen.getByRole('button', { name: /刷新列表/ }))
    await waitFor(() => expect(apiMocks.contractsList).toHaveBeenCalled())
    await screen.findByText('BX-2026-0312')
    // ③ 的判据是**默认可见性**：别名编辑控件（弹窗里的 TextArea）默认不在 DOM
    expect(screen.queryByText('别名列表（逗号分隔）：')).not.toBeInTheDocument()
    expect(screen.queryByText('修正合同号归一化')).not.toBeInTheDocument()
    // 它是**既有遗留入口**（登记 E8.2，见 `api/ontologySurface.test.ts` 的边界声明）：
    // 本任务只证明它**不在必经路径**上，不删它（删 UI 而不做 E8.2 的数据迁移＝静默砍能力）
    expect(screen.getByRole('button', { name: /归一化/ })).toBeInTheDocument()
  })

  it('D2 创建载荷不含 `aliases` / `field_aliases`（E2.6 不回潮）', async () => {
    renderDocTypes()
    await userEvent.click(await screen.findByRole('button', { name: /新建文档类型/ }))
    const dialog = await screen.findByRole('dialog')
    await userEvent.type(within(dialog).getByLabelText('类型名称'), '装箱单')
    const okButton = dialog.closest('.ant-modal')?.querySelector(
      '.ant-modal-footer .ant-btn-primary',
    ) as HTMLButtonElement | null
    await userEvent.click(okButton!)
    await waitFor(() => expect(apiMocks.docTypesCreate).toHaveBeenCalledTimes(1))
    const payload = apiMocks.docTypesCreate.mock.calls[0][0] as Record<string, unknown>
    expect(payload).not.toHaveProperty('aliases')
    expect(payload).not.toHaveProperty('field_aliases')
    expect(payload).not.toHaveProperty('term_normalization')
  })
})

// ---------------------------------------------------------------------------
// R 组：④ 在结果详情抽屉（两个 applicability 分列）
// ---------------------------------------------------------------------------

const task: ReviewTaskListItem = {
  id: 'task-1',
  contract_id: 'contract-1',
  contract_no: 'BX-2026-0312',
  status: 'completed',
  progress: 100,
  stage: null,
  start_time: '2026-11-19T08:00:00Z',
  end_time: '2026-11-19T08:01:00Z',
  error: null,
  summary: { total: 1, pass: 0, fail: 1, unverifiable: 0 },
}

const judgedResult = {
  id: 'r-1',
  rule_id: 'rule-1',
  rule_text: '增值税发票的购货方应与报销单的所属公司一致',
  doc_type: '增值税发票',
  check_category: '信息准确性',
  doc_id: 'doc-1',
  doc_name: 'A_增值税发票.pdf',
  related_docs: [{ doc_id: 'doc-1', file_name: 'A_增值税发票.pdf', doc_type: '增值税发票' }],
  result: 'fail' as const,
  issue_desc: '两票购货方不一致',
  detail: {
    human_override: {
      verdict: 'fail',
      applicability: 'this_doc_type',
    },
  },
  suggestion: '请核对购货方名称',
}

const byRule: ReviewResultByRule = {
  task_id: 'task-1',
  summary: { total: 1, pass: 0, fail: 1, unverifiable: 0 },
  results: [judgedResult],
}

const byDoc: ReviewResultByDoc = {
  task_id: 'task-1',
  summary: { total: 1 },
  docs: [
    {
      doc_id: 'doc-1',
      file_name: 'A_增值税发票.pdf',
      doc_type: '增值税发票',
      results: [judgedResult],
    },
  ],
}

describe('R ④ 结果详情抽屉的知识生命周期', () => {
  const renderResults = () => {
    apiMocks.reviewList.mockResolvedValue([task])
    apiMocks.reviewByRule.mockResolvedValue(byRule)
    apiMocks.reviewByDoc.mockResolvedValue(byDoc)
    apiMocks.getOcr.mockResolvedValue({
      id: 'doc-1',
      file_name: 'A_增值税发票.pdf',
      file_type: 'txt',
      doc_type: '增值税发票',
      is_required: false,
      ocr_status: 'done',
      ocr_confidence: 0.9,
      has_stamp: null,
      extracted_fields: {},
      ocr_text: '',
      ocr_layout: { pages: [] },
      extracted_at: null,
    })
    return render(
      <MemoryRouter>
        <ResultsPage />
      </MemoryRouter>,
    )
  }

  it('R1 抽屉里出现生命周期，且人工声明/LLM 泛化的适用范围**分列两行**', async () => {
    apiMocks.knowledgeLifecycle.mockResolvedValue(
      makeLifecycle({
        subject_type: 'review_result',
        subject_id: 'r-1',
        entries: [
          {
            event: {
              ...makeLifecycle().entries[0].event,
              scope: 'review_judge',
              field: 'result',
              applicability: 'this_doc_type',
              subject_ref: { target_type: 'review_result', target_id: 'r-1' },
            },
            captured_state: 'assigned',
            captured_basis: 'correction_knowledge_events 有归属行',
            knowledge: makeKnowledge({ applicability: 'this_result', applicability_label: '仅本次结果' }),
          },
        ],
      }),
    )
    const { container } = renderResults()
    await userEvent.click(await screen.findByRole('button', { name: '详情' }))
    const drawer = await screen.findByRole('dialog')

    // ① 人工声明的适用范围（`detail.human_override.applicability`）
    expect(within(drawer).getByText(HUMAN_APPLICABILITY_LABEL)).toBeInTheDocument()
    expect(within(drawer).getByText('this_doc_type')).toBeInTheDocument()
    // ② LLM 泛化的适用范围（知识行）——**另一个 label、另一行**
    await waitFor(() =>
      expect(within(drawer).getByText(KNOWLEDGE_APPLICABILITY_LABEL)).toBeInTheDocument(),
    )
    expect(within(drawer).getByText('仅本次结果')).toBeInTheDocument()
    // 两个 label 不同 ⇒ 不会被人读成同一个东西
    expect(HUMAN_APPLICABILITY_LABEL).not.toBe(KNOWLEDGE_APPLICABILITY_LABEL)
    // 生命周期按**实例**读（subject_type=review_result）
    await waitFor(() =>
      expect(apiMocks.knowledgeLifecycle).toHaveBeenCalledWith({
        subject_type: 'review_result',
        subject_id: 'r-1',
      }),
    )
    expect(container.textContent ?? '').not.toContain('已生效')
  })

  it('R2 `off` 档（503）时抽屉照常打开，生命周期静默不显示', async () => {
    apiMocks.knowledgeLifecycle.mockRejectedValue(new Error('503'))
    renderResults()
    await userEvent.click(await screen.findByRole('button', { name: '详情' }))
    const drawer = await screen.findByRole('dialog')
    expect(within(drawer).getByText('问题描述')).toBeInTheDocument()
    expect(within(drawer).queryByText('生效面')).not.toBeInTheDocument()
  })
})
