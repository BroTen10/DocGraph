import { beforeEach, describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import RulesPage from './RulesPage'
import type { DefectItem, Rule } from '../types'

/**
 * Task E6.4 / C3：`RulesPage` 的**三档分派**（§2 Q11）与"V2 面不再调用旧批量确认"的
 * **第①层证明（组件测试）**。
 *
 * 三层事实：
 * - `off`（含**老后端不返回 mode**）：完全旧 UI —— 旧按钮在、旧文案在、`confirmBatch` 可用；
 * - `shadow`：面板只读（展示 `would_refuse`）+ 旧入口仍可用（写仍走旧链路）；
 * - `live`：**不渲染**旧批量确认与行内"确认启用/标记已处理"，Switch 改调 `execution` 端点，
 *   且 `confirmBatch` **零调用**。
 *
 * 第②层证明（源扫描枚举）在 `src/pages/rulesConfirmSurface.test.ts`。
 */

const apiMocks = vi.hoisted(() => ({
  rulesList: vi.fn(),
  snapshots: vi.fn(),
  defectSummary: vi.fn(),
  docTypes: vi.fn(),
  ruleSetGet: vi.fn(),
  checkIntents: vi.fn(),
  skillList: vi.fn(),
  confirmBatch: vi.fn(),
  setExecution: vi.fn(),
  acceptContent: vi.fn(),
  update: vi.fn(),
}))

vi.mock('../api/client', async () => {
  const actual = await vi.importActual<typeof import('../api/client')>('../api/client')
  return {
    ...actual,
    rulesApi: {
      ...actual.rulesApi,
      list: apiMocks.rulesList,
      listSnapshots: apiMocks.snapshots,
      getDefectSummary: apiMocks.defectSummary,
      confirmBatch: apiMocks.confirmBatch,
      setExecution: apiMocks.setExecution,
      acceptContent: apiMocks.acceptContent,
      update: apiMocks.update,
    },
    constantsApi: { ...actual.constantsApi, docTypes: apiMocks.docTypes },
    ruleSetsApi: { ...actual.ruleSetsApi, get: apiMocks.ruleSetGet },
    checkIntentsApi: { ...actual.checkIntentsApi, list: apiMocks.checkIntents },
    skillsApi: { ...actual.skillsApi, list: apiMocks.skillList },
  }
})

vi.mock('../auth/AuthContext', () => ({
  useAuth: () => ({ hasPermission: () => true, user: { id: 'u-1', name: '测试' } }),
}))

/** 当前规则集 id 是**可变**的：用于复现"切规则集但组件不重挂载"的档位残留场景。 */
const ctx = vi.hoisted(() => ({ currentId: 'rs-1' }))

vi.mock('../context/RuleSetContext', () => ({
  useRuleSet: () => ({
    ruleSets: [],
    current: null,
    currentId: ctx.currentId,
    loading: false,
    error: null,
    switchTo: vi.fn(),
    create: vi.fn(),
    update: vi.fn(),
    remove: vi.fn(),
    refresh: vi.fn(),
  }),
}))

const blockingDefect: DefectItem = {
  type: 'logical_contradiction',
  severity: 'info',
  description: '与 R0002 逻辑矛盾',
}

function makeRule(overrides: Partial<Rule> = {}): Rule {
  return {
    id: 'rule-1',
    rule_no: 1,
    rule_code: 'R0001',
    doc_type: '出口报关单',
    check_category: '信息准确性',
    scenario: null,
    rule_text: '合同号必须与报关单一致',
    tolerance: {},
    enabled: false,
    priority: 100,
    rule_set_id: 'rs-1',
    confidence: 0.9,
    status: 'pending',
    defects: [blockingDefect],
    confirmed_at: null,
    confirmed_by: null,
    updated_at: '2026-11-23T00:00:00Z',
    created_at: '2026-11-23T00:00:00Z',
    structure: null,
    scope: null,
    intents: [],
    provenance: { source_type: 'rule_set_version', source_version_id: 'version-1', source_version_no: 2 },
    ...overrides,
  }
}

const summaryBase = {
  total_rules: 1,
  healthy: 0,
  conflict: 1,
  error: 0,
  warning: 0,
  info: 0,
}

const renderPage = () =>
  render(
    <MemoryRouter>
      <RulesPage />
    </MemoryRouter>,
  )

/** 展开"规则列表"页签并等到表格出现。 */
async function openRuleList() {
  await userEvent.click(await screen.findByRole('tab', { name: '规则列表' }))
  return screen.findByText('合同号必须与报关单一致')
}

beforeEach(() => {
  vi.clearAllMocks()
  ctx.currentId = 'rs-1'
  apiMocks.rulesList.mockResolvedValue([makeRule()])
  apiMocks.snapshots.mockResolvedValue([])
  apiMocks.docTypes.mockResolvedValue({ doc_types: [], check_categories: [], completeness_category: '齐套性' })
  apiMocks.ruleSetGet.mockResolvedValue({
    id: 'rs-1',
    name: '审查规则集',
    description: null,
    doc_types: ['出口报关单'],
    check_categories: ['信息准确性'],
    use_default_skill: true,
    is_default: true,
    created_at: '2026-11-23T00:00:00Z',
    updated_at: '2026-11-23T00:00:00Z',
  })
  apiMocks.checkIntents.mockResolvedValue([])
  apiMocks.skillList.mockResolvedValue([])
  apiMocks.update.mockResolvedValue({ ...makeRule(), would_refuse: [] })
  apiMocks.confirmBatch.mockResolvedValue({
    success: true,
    confirmed: 1,
    message: '已确认 1 条规则',
    deprecated: true,
    deprecation: { Deprecation: 'true', Sunset: 'Wed, 31 Dec 2026 23:59:59 GMT', Link: '', Warning: '' },
    successors: [],
    mode: 'off',
    would_refuse: [],
  })
})

describe('E off 档（含老后端缺 mode）：完全旧 UI', () => {
  beforeEach(() => {
    // 老后端没有 mode/shadow/published_version_* 四键（RoleUi.test.tsx 的既有 fixture 就是这样）
    apiMocks.defectSummary.mockResolvedValue({ ...summaryBase })
  })

  it('E1 旧批量确认按钮与行内旧入口都在，旧文案也在', async () => {
    renderPage()
    await openRuleList()

    expect(screen.getByRole('button', { name: /一键确认并启用（1）/ })).toBeInTheDocument()
    // 行内旧入口在，且它的 Popconfirm 文案仍是旧口径（点击后才进 DOM）
    await userEvent.click(screen.getByRole('button', { name: /确认启用/ }))
    expect(await screen.findByText(/确认后缺陷将标记为已处理/)).toBeInTheDocument()
    // 没有新面板入口
    expect(screen.queryByRole('button', { name: /四轴/ })).not.toBeInTheDocument()
    expect(screen.queryByTestId('rules-axes-live-banner')).not.toBeInTheDocument()
  })

  it('E2 旧链路可用：确认后调 confirmBatch（off 档逐字节旧行为）', async () => {
    renderPage()
    await openRuleList()

    await userEvent.click(screen.getByRole('button', { name: /一键确认并启用（1）/ }))
    // antd Popconfirm 的确认按钮（测试环境未挂 zh_CN ConfigProvider ⇒ 可能是 OK/确定）
    await userEvent.click(await screen.findByRole('button', { name: /^(OK|确\s*定)$/ }))

    await waitFor(() => expect(apiMocks.confirmBatch).toHaveBeenCalledTimes(1))
    expect(apiMocks.confirmBatch.mock.calls[0][0]).toBe('rs-1')
    expect(apiMocks.confirmBatch.mock.calls[0][1]).toEqual(['rule-1'])
  })

  it('E3 旧链路可用：启用 Switch 走 PUT /rules/{id}（不是 execution 端点）', async () => {
    renderPage()
    await openRuleList()

    await userEvent.click(screen.getByRole('switch'))
    await waitFor(() => expect(apiMocks.update).toHaveBeenCalledTimes(1))
    expect(apiMocks.update.mock.calls[0][0]).toBe('rule-1')
    expect(apiMocks.update.mock.calls[0][1]).toMatchObject({ enabled: true, status: 'confirmed' })
    expect(apiMocks.setExecution).not.toHaveBeenCalled()
  })
})

describe('F shadow 档：面板只读（展示 would_refuse）+ 旧入口仍可用', () => {
  beforeEach(() => {
    apiMocks.defectSummary.mockResolvedValue({
      ...summaryBase,
      mode: 'shadow',
      shadow: true,
      published_version_id: 'version-1',
      published_version_no: 2,
    })
  })

  it('F1 旧入口在（按钮可点）+ shadow 横幅说明写行为与 off 一致', async () => {
    renderPage()
    await openRuleList()

    expect(screen.getByRole('button', { name: /一键确认并启用（1）/ })).toBeEnabled()
    expect(screen.getByTestId('rules-axes-shadow-banner')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /确认启用/ })).toBeInTheDocument()
  })

  it('F2 写仍走旧链路，变更响应的 would_refuse 进"四轴"面板（只读）', async () => {
    apiMocks.update.mockResolvedValue({
      ...makeRule({ enabled: true }),
      would_refuse: [
        {
          code: 'axis_write_blocked_by_open_defect',
          keys: ['status', 'enabled'],
          blocked: [
            { rule_id: 'rule-1', rule_code: 'R0001', type: 'logical_contradiction', severity: 'info', description: '与 R0002 逻辑矛盾' },
          ],
        },
      ],
    })
    renderPage()
    await openRuleList()

    await userEvent.click(screen.getByRole('switch'))
    await waitFor(() => expect(apiMocks.update).toHaveBeenCalledTimes(1))
    expect(apiMocks.setExecution).not.toHaveBeenCalled()

    await userEvent.click(screen.getByRole('button', { name: /四轴/ }))
    const panel = await screen.findByTestId('rule-confirmation-axes')
    expect(within(panel).getByTestId('axes-shadow-readonly')).toBeInTheDocument()
    expect(within(panel).getByTestId('axes-would-refuse')).toHaveTextContent(
      'axis_write_blocked_by_open_defect',
    )
    // 只读：两个写按钮都禁用
    expect(within(panel).getByRole('button', { name: /接受内容/ })).toBeDisabled()
    expect(within(panel).getByRole('button', { name: /启用执行/ })).toBeDisabled()
  })
})

describe('G live 档：旧批量确认不渲染且 confirmBatch 零调用；Switch 改调 execution', () => {
  beforeEach(() => {
    apiMocks.defectSummary.mockResolvedValue({
      ...summaryBase,
      mode: 'live',
      shadow: false,
      published_version_id: 'version-1',
      published_version_no: 2,
    })
    apiMocks.setExecution.mockResolvedValue({
      success: true,
      rule_id: 'rule-1',
      enabled: true,
      changed: true,
      mode: 'live',
      reason: 'execution_enabled_by_published_version',
      axes: { content: 'unchanged', execution: 'enabled', defects: 'unchanged' },
    })
  })

  it('G1 **不渲染**旧批量确认与行内"确认启用/标记已处理"，且 live 横幅可见', async () => {
    renderPage()
    await openRuleList()

    expect(screen.queryByRole('button', { name: /一键确认并启用/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /确认启用/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /标记已处理/ })).not.toBeInTheDocument()
    expect(screen.queryByText(/确认即视为认可其全部缺陷/)).not.toBeInTheDocument()
    expect(screen.getByTestId('rules-axes-live-banner')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /四轴/ })).toBeInTheDocument()
  })

  it('G2 **不调用** confirmBatch（live 档连入口都没有；旧 handler 也先挡一层）', async () => {
    renderPage()
    await openRuleList()

    // live 档没有旧入口可点 ⇒ 全程零调用。
    // （此处不再重复同一断言：**真正的反向证明在 E2** —— 同一个 mock 在 off 档确实被调用，
    //   证明"零调用"不是因为 mock 没接线/断言恒真。）
    expect(apiMocks.confirmBatch).toHaveBeenCalledTimes(0)
    expect(screen.queryByRole('button', { name: /一键确认并启用/ })).not.toBeInTheDocument()
  })

  it('G3 启用 Switch 改调 execution 端点（不发 PUT /rules/{id}）', async () => {
    renderPage()
    await openRuleList()

    await userEvent.click(screen.getByRole('switch'))
    await waitFor(() => expect(apiMocks.setExecution).toHaveBeenCalledTimes(1))
    expect(apiMocks.setExecution).toHaveBeenCalledWith('rule-1', true)
    expect(apiMocks.update).not.toHaveBeenCalled()
  })

  it('G4 execution 被拒 ⇒ 报错里带后端原因码原文（不静默失败）', async () => {
    apiMocks.setExecution.mockRejectedValue({
      response: {
        status: 409,
        data: {
          detail: {
            error: 'execution_requires_published_version',
            message: 'rule_service.execution_requires_published_version: 启用执行要求该规则属于规则集当前的 published version',
          },
        },
      },
    })
    renderPage()
    await openRuleList()

    await userEvent.click(screen.getByRole('switch'))
    await waitFor(() => expect(apiMocks.setExecution).toHaveBeenCalledTimes(1))
    expect(await screen.findByText(/execution_requires_published_version/)).toBeInTheDocument()
    // 规则行仍在（没有乐观改状态）
    expect(screen.getByText('合同号必须与报关单一致')).toBeInTheDocument()
  })

  it('G5 四轴抽屉在 live 档可见，四个轴同行渲染（不是向导）', async () => {
    renderPage()
    await openRuleList()

    await userEvent.click(screen.getByRole('button', { name: /四轴/ }))
    const panel = await screen.findByTestId('rule-confirmation-axes')
    expect(within(panel).getByTestId('axis-content')).toBeInTheDocument()
    expect(within(panel).getByTestId('axis-execution')).toBeInTheDocument()
    expect(within(panel).getByTestId('axis-defects')).toBeInTheDocument()
    expect(within(panel).getByTestId('axis-waiver')).toBeInTheDocument()
    expect(within(panel).queryByText(/下一步|上一步/)).not.toBeInTheDocument()
  })

  it('G6 live 档编辑弹窗不把 enabled 交给普通写（避免无谓 409）', async () => {
    apiMocks.update.mockResolvedValue({ ...makeRule(), would_refuse: [] })
    const { container } = renderPage()
    await openRuleList()

    // 操作列的编辑按钮：用 EditOutlined 图标定位（无文本按钮，按索引取很脆）
    const editIcon = container.querySelector('.anticon-edit') as HTMLElement | null
    expect(editIcon).not.toBeNull()
    await userEvent.click(editIcon!.closest('button') as HTMLButtonElement)

    const dialog = await screen.findByRole('dialog')
    const enabledSwitch = within(dialog).getAllByRole('switch').pop() as HTMLElement
    expect(enabledSwitch).toBeDisabled()

    // 弹窗 footer 的主按钮（表单校验通过 ⇒ 触发 handleSave）
    const okButton = dialog.parentElement?.querySelector('.ant-modal-footer .ant-btn-primary') as HTMLButtonElement | null
      ?? (within(dialog.closest('.ant-modal') as HTMLElement).getByRole('button', { name: /^(OK|确\s*定|保\s*存)$/ }) as HTMLButtonElement)
    await userEvent.click(okButton)

    await waitFor(() => expect(apiMocks.update).toHaveBeenCalledTimes(1))
    expect(apiMocks.update.mock.calls[0][1]).not.toHaveProperty('enabled')
  })
})

describe('H 切规则集时的档位收敛（复审 bug：不残留上一集的 live / would_refuse）', () => {
  it('H1 rs-1=live → 切 rs-2 且**取档失败** ⇒ 回旧 UI（live 横幅消失、旧入口回来、Switch 回 PUT）', async () => {
    apiMocks.defectSummary.mockResolvedValue({
      ...summaryBase,
      mode: 'live',
      shadow: false,
      published_version_id: 'version-1',
      published_version_no: 2,
    })
    const { rerender } = renderPage()
    await openRuleList()
    expect(screen.getByTestId('rules-axes-live-banner')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /一键确认并启用/ })).not.toBeInTheDocument()

    // 切到 rs-2：取档失败（接口异常 / 无权限 / 老后端没这个键）
    ctx.currentId = 'rs-2'
    apiMocks.defectSummary.mockRejectedValue({ response: { status: 500, data: { detail: 'boom' } } })
    // 只重渲染、**不重挂载**（复现真实的"同一组件换规则集"）
    rerender(
      <MemoryRouter>
        <RulesPage />
      </MemoryRouter>,
    )

    // 先等切集后的加载**真正结束**：`Card loading` 期间内容被换成骨架，
    // 直接断言"横幅为 null"会被这段瞬时状态骗过（waitFor 会提前满足）。
    expect(await screen.findByRole('button', { name: /一键确认并启用/ })).toBeInTheDocument()
    await waitFor(() => expect(apiMocks.defectSummary).toHaveBeenCalledWith('rs-2'))
    // 收敛后的**最终状态**：live 事实必须消失（旧 UI 全回来）
    expect(screen.queryByTestId('rules-axes-live-banner')).toBeNull()
    expect(screen.queryByTestId('rules-axes-shadow-banner')).toBeNull()
    expect(screen.queryByRole('button', { name: /四轴/ })).toBeNull()

    // 危害点：off 档下 Switch 必须回到旧链路（execution 端点对未投影 legacy 行一律 409）
    await userEvent.click(screen.getByRole('switch'))
    await waitFor(() => expect(apiMocks.update).toHaveBeenCalledTimes(1))
    expect(apiMocks.setExecution).not.toHaveBeenCalled()
  })

  it('H2 切规则集清空 would_refuse 上报（shadow 面板不再显示上一集的拒绝记录）', async () => {
    apiMocks.defectSummary.mockResolvedValue({
      ...summaryBase,
      mode: 'shadow',
      shadow: true,
      published_version_id: 'version-1',
      published_version_no: 2,
    })
    apiMocks.update.mockResolvedValue({
      ...makeRule({ enabled: true }),
      would_refuse: [
        {
          code: 'axis_write_blocked_by_open_defect',
          keys: ['status', 'enabled'],
          blocked: [
            { rule_id: 'rule-1', rule_code: 'R0001', type: 'logical_contradiction', severity: 'info', description: '与 R0002 逻辑矛盾' },
          ],
        },
      ],
    })
    const { rerender } = renderPage()
    await openRuleList()

    // rs-1 上做一次旧链路写 ⇒ 面板拿到上报
    await userEvent.click(screen.getByRole('switch'))
    await waitFor(() => expect(apiMocks.update).toHaveBeenCalledTimes(1))
    await userEvent.click(screen.getByRole('button', { name: /四轴/ }))
    expect(await screen.findByTestId('axes-would-refuse')).toHaveTextContent(
      'axis_write_blocked_by_open_defect',
    )
    await userEvent.click(screen.getByRole('button', { name: /Close|关\s*闭/ }))

    // 切 rs-2（同档 shadow）⇒ 上一集的上报必须被清空
    ctx.currentId = 'rs-2'
    rerender(
      <MemoryRouter>
        <RulesPage />
      </MemoryRouter>,
    )
    await waitFor(() => expect(screen.queryByTestId('axes-would-refuse')).toBeNull())
    await userEvent.click(await screen.findByRole('button', { name: /四轴/ }))
    const panel = await screen.findByTestId('rule-confirmation-axes')
    expect(within(panel).getByTestId('axes-shadow-readonly')).toBeInTheDocument()
    expect(within(panel).queryByTestId('axes-would-refuse')).toBeNull()
    expect(within(panel).getByText(/would_refuse 为空/)).toBeInTheDocument()
  })
})
