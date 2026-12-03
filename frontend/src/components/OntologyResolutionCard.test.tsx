import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import OntologyResolutionCard, {
  canonicalOptionsFor,
  ontologyActionLabel,
  ontologyCollisionWorkItemId,
} from './OntologyResolutionCard'
import { listSelectOptions, pickSelectOption as pickAntdSelectOption } from '../test/antdSelect'
import type {
  ExceptionInboxListResponse,
  OntologyCandidate,
  OntologyCandidateListResponse,
  OntologyResolutionRequest,
  OntologyResolutionResponse,
} from '../types'

/**
 * Task E6.3 C4：本体候选裁决卡片。
 *
 * 契约铁律（后端 `routers/ontology_candidates.py` 逐字）：
 * - 按钮集合 = `allowed_actions`（**逐字**；后端 `not in allowed_actions ⇒ 422`）；
 * - `recommended_canonical` 由服务端算，**只显示、不预选**（前端不自选 top1）；
 * - `provide_term` 的规范名只在 `recall_candidates[].canonical` + 推荐值里**单选**，
 *   没有自由文本；请求体永不出现别名/绑定字段；
 * - `request_sample` **status 不变** ⇒ 候选仍在卡片里，文案必须如实说"状态未变更、仍在待裁决"；
 * - `shadow` ⇒ 顶部横幅 + 全部按钮 disabled（点击不发请求）；`off` ⇒ 徽标但按钮可用。
 */

const auth = vi.hoisted(() => ({ canManage: true }))

const mocks = vi.hoisted(() => ({
  list: vi.fn(),
  get: vi.fn(),
  resolve: vi.fn(),
  listInbox: vi.fn(),
}))

vi.mock('../api/client', async () => {
  const actual = await vi.importActual<typeof import('../api/client')>('../api/client')
  return {
    ...actual,
    ontologyCandidatesApi: {
      ...actual.ontologyCandidatesApi,
      list: mocks.list,
      get: mocks.get,
      resolve: mocks.resolve,
    },
    exceptionsApi: {
      ...actual.exceptionsApi,
      listInbox: mocks.listInbox,
    },
  }
})

vi.mock('../auth/AuthContext', () => ({
  useAuth: () => ({
    hasPermission: (permission: string) =>
      permission === 'rules.manage' ? auth.canManage : false,
    user: null,
    memberships: [],
  }),
}))

vi.mock('../context/RuleSetContext', () => ({
  useRuleSet: () => ({ currentId: 'rs-1', current: { id: 'rs-1', name: '测试规则集' } }),
}))

function makeCandidate(overrides: Partial<OntologyCandidate> = {}): OntologyCandidate {
  return {
    id: 'cand-1',
    kind: 'doc_type',
    owner_name: '示例单据',
    observed_name: '商业发票',
    normalized_name: '商业发票',
    status: 'escalated_collision',
    matched_canonical: null,
    confidence: 0.42,
    confidence_gap: 0.11,
    basis: 'partial',
    recall_components: { name_similarity: 0.42, alias_hit: 0 },
    recall_candidates: [
      { canonical: '发票', score: 0.42, basis: 'name_similarity' },
      { canonical: '商业发票', score: 0.31, basis: 'partial' },
    ],
    evidence: [{ kind: 'observation', ref: 'r-1' }],
    observation_count: 2,
    distinct_source_count: 1,
    collision_count: 1,
    tombstone_hits: 0,
    alias_written: false,
    promoted_alias: null,
    source_kind: 'rule_import',
    source_ref: 'r-1',
    confidence_version: 'v1',
    last_run_id: null,
    resolution_id: null,
    resolution_action: null,
    resolver_type: null,
    resolver_id: null,
    rationale: {},
    observed_at: null,
    escalated_at: '2026-11-22T00:00:00',
    resolved_at: null,
    allowed_actions: ['provide_term', 'new_provisional', 'reject', 'request_sample'],
    recommended_canonical: '发票',
    mode: 'live',
    shadow: false,
    ...overrides,
  }
}

function makeList(
  candidates: OntologyCandidate[],
  overrides: Partial<OntologyCandidateListResponse> = {},
): OntologyCandidateListResponse {
  return {
    candidates,
    total: candidates.length,
    escalated: candidates.filter((row) => row.status === 'escalated_collision').length,
    mode: 'live',
    shadow: false,
    ...overrides,
  }
}

function makeInboxPayload(items: Array<Record<string, unknown>>): ExceptionInboxListResponse {
  return {
    items: items as unknown as ExceptionInboxListResponse['items'],
    clusters: [],
    sources: [],
    counts_exact: false,
    truncated_sources: [],
    total_projected: items.length,
    next_cursor: null,
    snapshot_at: '2026-11-22T00:00:00',
    generated_at: '2026-11-22T00:00:00',
    mode: 'on',
    shadow: false,
    notes: [],
  }
}

const ALIAS_ISH = ['aliases', 'field_aliases', 'alias_list']

function renderCard(props: Partial<Parameters<typeof OntologyResolutionCard>[0]> = {}) {
  return render(<OntologyResolutionCard kinds={['doc_type']} {...props} />)
}

async function openAction(action: string) {
  const row = await screen.findByTestId('ontology-actions-cand-1')
  await userEvent.click(within(row).getByRole('button', { name: new RegExp(action) }))
  return screen.findByRole('dialog')
}

/** 选中 antd Select 的某一项（走 ARIA/键盘语义，不依赖 rc-select 内部 class）。 */
async function pickSelectOption(comboboxName: string, optionText: string) {
  await pickAntdSelectOption(screen.getByRole('combobox', { name: comboboxName }), optionText)
}

beforeEach(() => {
  vi.clearAllMocks()
  auth.canManage = true
  mocks.list.mockResolvedValue(makeList([makeCandidate()]))
  mocks.get.mockResolvedValue(makeCandidate())
  mocks.listInbox.mockResolvedValue(makeInboxPayload([]))
  mocks.resolve.mockImplementation(
    async (
      _id: string,
      payload: OntologyResolutionRequest,
    ): Promise<OntologyResolutionResponse> => ({
      candidate: makeCandidate({ status: 'merged', matched_canonical: payload.canonical ?? '商业发票' }),
      action: payload.action,
      // ④ request_sample：**status 不变**（后端只写 rationale/计数）
      status: payload.action === 'request_sample' ? 'escalated_collision' : 'merged',
      canonical: payload.canonical ?? null,
      removed: [],
      resolution_id: 'res-1',
      sample_request_count: payload.action === 'request_sample' ? 1 : null,
      mode: 'live',
      shadow: false,
    }),
  )
})

describe('① 按钮集合逐字 = allowed_actions', () => {
  it('① 后端只给 [reject] ⇒ 卡片只出现一个动作按钮，且文案含 reject 原文', async () => {
    mocks.list.mockResolvedValue(
      makeList([makeCandidate({ allowed_actions: ['reject'], recommended_canonical: null })]),
    )
    renderCard()

    const row = await screen.findByTestId('ontology-actions-cand-1')
    const buttons = within(row).getAllByRole('button')
    expect(buttons).toHaveLength(1)
    expect(buttons[0]).toHaveTextContent('reject')
    expect(buttons[0]).toHaveTextContent('拒绝并保留负知识')
    ;['provide_term', 'new_provisional', 'request_sample', 'undo', 'waive'].forEach((action) => {
      expect(buttons.some((button) => button.textContent?.includes(action))).toBe(false)
    })
  })

  it('①b 后端给四个动作 ⇒ 逐字（含顺序）渲染四个按钮', async () => {
    renderCard()
    const row = await screen.findByTestId('ontology-actions-cand-1')
    const texts = within(row)
      .getAllByRole('button')
      .map((button) => button.textContent ?? '')
    expect(texts).toHaveLength(4)
    expect(texts[0]).toContain('provide_term')
    expect(texts[1]).toContain('new_provisional')
    expect(texts[2]).toContain('reject')
    expect(texts[3]).toContain('request_sample')
    // 动作集合来自响应：没有 undo（该状态的后端闭集不含）
    expect(texts.some((text) => text.includes('undo'))).toBe(false)
  })

  it('①c 已裁决候选（后端给 [undo]）⇒ 只有撤销按钮，且请求体 action=undo', async () => {
    mocks.list.mockResolvedValue(
      makeList([makeCandidate({ status: 'merged', allowed_actions: ['undo'] })]),
    )
    renderCard()
    const dialog = await openAction('undo')
    await userEvent.type(within(dialog).getByLabelText('裁决理由'), '误判，撤销')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交裁决/ }))
    await waitFor(() => expect(mocks.resolve).toHaveBeenCalledTimes(1))
    expect(mocks.resolve.mock.calls[0][1]).toEqual({ action: 'undo', reason: '误判，撤销' })
  })
})

describe('② recommended_canonical 只显示不自选', () => {
  it('② 推荐值只展示；不选 ⇒ canopy 为空（预选为空），不把 top1 当前端选择', async () => {
    renderCard()
    await screen.findByTestId('ontology-candidate-cand-1')
    expect(screen.getByText(/推荐规范名（recommended_canonical，服务端算）/)).toBeInTheDocument()
    expect(screen.getAllByText('发票').length).toBeGreaterThan(0)

    const dialog = await openAction('provide_term')
    // 弹窗里再展示一次推荐值，并**逐字**说明"只提示、不预选"
    expect(within(dialog).getByText(/服务端推荐（recommended_canonical）：/)).toBeInTheDocument()
    expect(within(dialog).getByText(/仅提示，\*\*不预选\*\*：推荐由服务端算，前端不自选 top1/)).toBeInTheDocument()
    // 预选为空：placeholder 仍在（未选任何项 ⇒ 控件上不会渲染选中值）
    expect(
      within(dialog).getByText(/留空 ⇒ 后端按观察到的叫法建新概念/),
    ).toBeInTheDocument()

    await userEvent.type(within(dialog).getByLabelText('裁决理由'), '先不选，看后端行为')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交裁决/ }))
    await waitFor(() => expect(mocks.resolve).toHaveBeenCalledTimes(1))
    const payload = mocks.resolve.mock.calls[0][1] as Record<string, unknown>
    expect(payload.canonical).toBeNull()
    expect(payload.canonical).not.toBe('发票') // 前端算的 top1 绝不会被自动带上
  })

  it('②b 人选了非 top1 的召回候选 ⇒ 请求体就是人选的那个（不是服务端 top1）', async () => {
    renderCard()
    await screen.findByTestId('ontology-candidate-cand-1')
    const dialog = await openAction('provide_term')
    await pickSelectOption('规范名（单选）', '商业发票')
    await userEvent.type(within(dialog).getByLabelText('裁决理由'), '人工确认叫法')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交裁决/ }))
    await waitFor(() => expect(mocks.resolve).toHaveBeenCalledTimes(1))
    const payload = mocks.resolve.mock.calls[0][1] as Record<string, unknown>
    expect(payload.canonical).toBe('商业发票')
    expect(payload.canonical).not.toBe('发票')
  })

  it('②c 规范名候选 = recall_candidates[].canonical + 服务端推荐（去重保序，无自由文本）', async () => {
    // 渲染出来的下拉里**真的**只有这些 value（走 ARIA/a11y listbox，不依赖内部 class）
    renderCard()
    const dialog = await openAction('provide_term')
    const rendered = await listSelectOptions(
      within(dialog).getByRole('combobox', { name: '规范名（单选）' }),
    )
    expect(rendered).toEqual(['发票', '商业发票'])

    const options = canonicalOptionsFor(makeCandidate())
    expect(options).toEqual(['发票', '商业发票'])
    // 没有召回候选且没有推荐 ⇒ 空列表（不编造）
    expect(canonicalOptionsFor(makeCandidate({ recall_candidates: [], recommended_canonical: null }))).toEqual([])
  })
})

describe('③ request_sample 文案如实（状态未变更、仍在待裁决）', () => {
  it('③ 提交后：回执说"状态未变更/仍在待裁决"，候选仍在卡片里，无"已处理"措辞', async () => {
    renderCard()
    const dialog = await openAction('request_sample')
    await userEvent.type(within(dialog).getByLabelText('裁决理由'), '样例不足，请补三类样例')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交裁决/ }))
    await waitFor(() => expect(mocks.resolve).toHaveBeenCalledTimes(1))

    const notice = await screen.findByTestId('ontology-notice')
    expect(notice).toHaveTextContent('状态未变更')
    expect(notice).toHaveTextContent('仍在待裁决')
    expect(notice).toHaveTextContent('仍在卡片里')
    expect(notice).not.toHaveTextContent('已处理')
    expect(notice).not.toHaveTextContent('已请求成功')

    // status 不变 ⇒ 重新拉取后候选仍在卡片里
    expect(await screen.findByTestId('ontology-candidate-cand-1')).toBeInTheDocument()
    await waitFor(() => expect(mocks.list.mock.calls.length).toBeGreaterThanOrEqual(2))
    // 请求体只有动作 + 理由（零知识资产写入）
    expect(mocks.resolve.mock.calls[0][1]).toEqual({
      action: 'request_sample',
      reason: '样例不足，请补三类样例',
    })
  })

  it('③b reject 缺理由 ⇒ 前端拦下且不发请求', async () => {
    renderCard()
    const dialog = await openAction('reject')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交裁决/ }))
    expect(await within(dialog).findByText(/拒绝必须填写理由/)).toBeInTheDocument()
    expect(mocks.resolve).not.toHaveBeenCalled()
  })
})

describe('⑤ shadow 只读 / off 徽标但可写', () => {
  it('⑤ shadow ⇒ 横幅原文 + 列表照常 + 全部按钮 disabled + 点击不发请求', async () => {
    mocks.list.mockResolvedValue(makeList([makeCandidate({ mode: 'shadow', shadow: true })], { mode: 'shadow', shadow: true }))
    renderCard()

    expect(await screen.findByTestId('ontology-shadow-banner')).toHaveTextContent(
      'shadow 档只读：写端点一律 409 且零知识资产写入',
    )
    // 列表照常渲染
    expect(screen.getByTestId('ontology-candidate-cand-1')).toBeInTheDocument()

    const buttons = within(screen.getByTestId('ontology-actions-cand-1')).getAllByRole('button')
    expect(buttons.length).toBeGreaterThan(0)
    buttons.forEach((button) => expect(button).toBeDisabled())
    fireEvent.click(buttons[0])
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(mocks.resolve).not.toHaveBeenCalled()
  })

  it('⑤b mode=off ⇒ 徽标"本体解析未启用（rules.parser_v2_mode=off）"但按钮可用', async () => {
    mocks.list.mockResolvedValue(
      makeList([makeCandidate({ mode: 'off' })], { mode: 'off', shadow: false }),
    )
    renderCard()
    expect(await screen.findByTestId('ontology-mode-badge')).toHaveTextContent(
      '本体解析未启用（rules.parser_v2_mode=off）',
    )
    const buttons = within(screen.getByTestId('ontology-actions-cand-1')).getAllByRole('button')
    expect(buttons[0]).not.toBeDisabled()
    fireEvent.click(buttons[0])
    expect(await screen.findByRole('dialog')).toBeInTheDocument()
  })
})

describe('⑥ 跨页身份串与 ③ 只读指针', () => {
  it('⑥ escalated_collision 显示 wi1:ontology_collision:<candidate.id>（与收件箱同一字符串）', async () => {
    mocks.list.mockResolvedValue(
      makeList([makeCandidate({ id: 'cand-1', status: 'escalated_collision' })]),
    )
    renderCard()
    const line = await screen.findByTestId('ontology-work-item-cand-1')
    expect(line).toHaveTextContent('wi1:ontology_collision:cand-1')
    expect(ontologyCollisionWorkItemId('cand-1')).toBe('wi1:ontology_collision:cand-1')
  })

  it('⑥b ③ 只读指针：条数来自收件箱投影，入口指向 /exceptions，卡片不建第二写通道', async () => {
    mocks.list.mockResolvedValue(
      makeList([makeCandidate({ kind: 'field', owner_name: '示例单据' })]),
    )
    mocks.listInbox.mockResolvedValue(
      makeInboxPayload([
        { work_item_id: 'wi1:field_binding_conflict:示例单据|合计', source_ref: { doc_type: '示例单据', doc_key: '合计' } },
        { work_item_id: 'wi1:field_binding_conflict:其它类型|合计', source_ref: { doc_type: '其它类型', doc_key: '合计' } },
      ]),
    )
    renderCard({ kinds: ['doc_type', 'field'], ownerName: '示例单据' })

    const pointer = await screen.findByTestId('field-binding-conflict-pointer')
    // 只数归属本类型的冲突（其它类型不计）
    expect(pointer).toHaveTextContent('本类型有 1 条字段绑定冲突')
    expect(pointer).toHaveTextContent('处置入口在例外收件箱 `/exceptions`')
    expect(pointer).toHaveTextContent('本卡片不新建第二写通道')
    expect(mocks.listInbox).toHaveBeenCalledWith({ source: 'field_binding_conflict', limit: 200 })
  })

  it('⑥c field 候选按 ownerName 过滤（别的类型的字段候选不进卡片）', async () => {
    mocks.list.mockImplementation(async (params: { kind?: string }) =>
      params.kind === 'field'
        ? makeList([
            makeCandidate({ id: 'f-1', kind: 'field', owner_name: '示例单据' }),
            makeCandidate({ id: 'f-2', kind: 'field', owner_name: '其它类型' }),
          ])
        : makeList([makeCandidate({ id: 'd-1', kind: 'doc_type' })]),
    )
    renderCard({ kinds: ['doc_type', 'field'], ownerName: '示例单据' })
    expect(await screen.findByTestId('ontology-candidate-f-1')).toBeInTheDocument()
    expect(screen.queryByTestId('ontology-candidate-f-2')).not.toBeInTheDocument()
    expect(screen.getByTestId('ontology-candidate-d-1')).toBeInTheDocument()
    // 每个 kind 一次列表请求
    expect(mocks.list).toHaveBeenCalledTimes(2)
  })
})

describe('④ 产物视图（promoted_alias）/ 只读 prop / 权限 / 错误态', () => {
  it('④ 产物视图渲染 promoted_alias（本次裁决将写入的别名），无别名时如实说"尚未写出"', async () => {
    mocks.list.mockResolvedValue(
      makeList([
        makeCandidate({
          alias_written: true,
          promoted_alias: '商业发票',
          matched_canonical: '发票',
        }),
      ]),
    )
    renderCard()
    const artifact = await screen.findByTestId('ontology-artifact-cand-1')
    expect(artifact).toHaveTextContent('将写入的别名（promoted_alias）')
    expect(artifact).toHaveTextContent('商业发票')
    expect(artifact).toHaveTextContent('true')
    expect(artifact).toHaveTextContent('发票')
  })

  it('④a0 无别名时如实显示"尚未写出别名"，不编造', async () => {
    renderCard()
    const artifact = await screen.findByTestId('ontology-artifact-cand-1')
    expect(artifact).toHaveTextContent('—（尚未写出别名）')
    expect(artifact).toHaveTextContent('false')
  })

  it('④a1 显式 readOnly prop ⇒ 只读（即使有 rules.manage，也不放行写操作）', async () => {
    renderCard({ readOnly: true })
    expect(await screen.findByTestId('ontology-permission-alert')).toHaveTextContent(
      '页面传入只读',
    )
    const buttons = within(screen.getByTestId('ontology-actions-cand-1')).getAllByRole('button')
    buttons.forEach((button) => expect(button).toBeDisabled())
    fireEvent.click(buttons[0])
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(mocks.resolve).not.toHaveBeenCalled()
  })

  it('④ rules.manage 缺失 ⇒ 只读提示 + 按钮禁用（不偷偷放宽权限）', async () => {
    auth.canManage = false
    renderCard()
    expect(await screen.findByTestId('ontology-permission-alert')).toHaveTextContent(
      '当前账号缺少 rules.manage',
    )
    const buttons = within(screen.getByTestId('ontology-actions-cand-1')).getAllByRole('button')
    buttons.forEach((button) => expect(button).toBeDisabled())
    fireEvent.click(buttons[0])
    expect(mocks.resolve).not.toHaveBeenCalled()
  })

  it('④b 列表 403 ⇒ error 态展示 getApiErrorCode 原文，页面其余部分不受影响', async () => {
    mocks.list.mockRejectedValue({
      response: { status: 403, data: { detail: { error: 'permission_denied', message: '缺少权限' } } },
    })
    renderCard()
    const alert = await screen.findByTestId('ontology-error')
    expect(alert).toHaveTextContent('permission_denied')
    expect(alert).toHaveTextContent('加载失败（GET /api/ontology-candidates）')
  })

  it('④c 网络失败（无 code）⇒ error 态用消息原文，不抛异常', async () => {
    mocks.list.mockRejectedValue(new Error('Network Error'))
    renderCard()
    expect(await screen.findByTestId('ontology-error')).toHaveTextContent('Network Error')
  })

  it('④d 空列表 ⇒ "无待裁决候选"', async () => {
    mocks.list.mockResolvedValue(makeList([]))
    renderCard()
    expect(await screen.findByText('无待裁决候选')).toBeInTheDocument()
  })

  it('④e 详情只在点击时单条拉取（GET /{id}）', async () => {
    renderCard()
    await screen.findByTestId('ontology-candidate-cand-1')
    expect(mocks.get).not.toHaveBeenCalled()
    await userEvent.click(screen.getByRole('button', { name: /详情/ }))
    await waitFor(() => expect(mocks.get).toHaveBeenCalledWith('cand-1'))
    expect(await screen.findByText(/召回分量（recall_components）/)).toBeInTheDocument()
  })
})

describe('⑦ 面枚举：卡片无别名输入控件，请求体无别名/绑定字段', () => {
  it('⑦ 弹窗内没有任何别名输入控件，真实请求体键 ∩ 别名面 = ∅', async () => {
    renderCard()
    const dialog = await openAction('provide_term')
    await userEvent.type(within(dialog).getByLabelText('裁决理由'), '人工确认')
    await userEvent.click(within(dialog).getByRole('button', { name: /提交裁决/ }))
    await waitFor(() => expect(mocks.resolve).toHaveBeenCalledTimes(1))

    const payload = mocks.resolve.mock.calls[0][1] as Record<string, unknown>
    const keys = Object.keys(payload)
    expect(keys.filter((key) => ALIAS_ISH.includes(key))).toEqual([])
    expect(keys.filter((key) => key.startsWith('alias'))).toEqual([])
    expect(keys.sort()).toEqual(['action', 'canonical', 'reason'])

    // 控件面：弹窗里所有可输入元素的 label/placeholder/name 都不含别名语义
    const controls = Array.from(
      dialog.querySelectorAll('input, textarea, select, [role="combobox"]'),
    )
    expect(controls.length).toBeGreaterThan(0)
    controls.forEach((control) => {
      const text = [
        control.getAttribute('aria-label') ?? '',
        control.getAttribute('placeholder') ?? '',
        control.getAttribute('name') ?? '',
      ]
        .join('|')
        .toLowerCase()
      expect(text).not.toMatch(/alias/)
      expect(text).not.toMatch(/别名/)
    })
    // 规范名是**单选控件**（combobox + 固定选项），不是自由文本：
    // 弹窗里不存在标签为「规范名」的文本框
    expect(within(dialog).queryByRole('textbox', { name: /规范名/ })).toBeNull()
  })

  it('⑦b 动作文案映射只按动作名（不新增判据，未知动作原样展示）', () => {
    expect(ontologyActionLabel('reject')).toBe('拒绝并保留负知识（reject）')
    expect(ontologyActionLabel('request_sample')).toBe('请求补样例（request_sample）')
    expect(ontologyActionLabel('brand_new_action')).toBe('brand_new_action')
  })
})

// ============================================================================
// 两页嵌入（C4）：DocTypesPage 走可展开行 + ownerName；CheckIntentsPage 页面级
// ============================================================================

describe('两页嵌入（C4）', () => {
  it('DocTypesPage：展开某类型 ⇒ 卡片按 ownerName 只显示归属它的 field 候选（kinds=doc_type+field）', async () => {
    const { docTypesApi } = await import('../api/client')
    vi.spyOn(docTypesApi, 'list').mockResolvedValue({
      doc_types: [
        {
          id: 'dt-1',
          name: '示例单据',
          description: null,
          key_fields: [],
          aliases: [],
          field_aliases: {},
          stamp_required: null,
          business_meaning: null,
          has_sample: false,
          source: 'manual',
          status: 'active',
          created_at: null,
          updated_at: null,
        },
      ],
      total: 1,
      pending_count: 0,
    })
    mocks.list.mockResolvedValue(makeList([makeCandidate({ kind: 'field', owner_name: '示例单据' })]))
    const { default: DocTypesPage } = await import('../pages/DocTypesPage')

    render(<DocTypesPage />)
    await screen.findByText('示例单据')
    // 未展开 ⇒ 不发候选请求（卡片是懒挂载的）
    expect(mocks.list).not.toHaveBeenCalled()

    // 展开按钮的可读名由 antd locale 决定（Expand row / 展开行）⇒ 不按名字取；
    // 该按钮带 `aria-expanded` 状态 ⇒ 按「行 + ARIA 状态」定位（不依赖内部 class）。
    const row = screen.getByRole('row', { name: /示例单据/ })
    const expandButton = within(row)
      .getAllByRole('button')
      .find((button) => button.getAttribute('aria-expanded') === 'false')
    expect(expandButton).toBeDefined()
    await userEvent.click(expandButton as HTMLElement)
    expect(await screen.findByTestId('ontology-resolution-card')).toBeInTheDocument()
    expect(screen.getByText('「示例单据」的本体候选（文档类型 / 字段）')).toBeInTheDocument()
    await waitFor(() => expect(mocks.list).toHaveBeenCalledTimes(2))
    expect(mocks.list.mock.calls.map((call) => call[0])).toEqual([
      { kind: 'doc_type', limit: 200 },
      { kind: 'field', limit: 200 },
    ])
    // ③ 的只读指针只在带 ownerName 的这一页出现
    await waitFor(() => expect(mocks.listInbox).toHaveBeenCalledTimes(1))
  })

  it('CheckIntentsPage：只加载当前规则集，且不暴露租户全局候选裁决入口', async () => {
    const { checkIntentsApi } = await import('../api/client')
    vi.spyOn(checkIntentsApi, 'list').mockResolvedValue([])
    const { default: CheckIntentsPage } = await import('../pages/CheckIntentsPage')

    render(<CheckIntentsPage />)
    await waitFor(() => expect(checkIntentsApi.list).toHaveBeenCalledWith('rs-1'))
    expect(screen.queryByTestId('ontology-resolution-card')).not.toBeInTheDocument()
    expect(mocks.list).not.toHaveBeenCalled()
  })
})
