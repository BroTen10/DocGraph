import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { ComponentProps } from 'react'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import RuleConfirmationAxes, { EXECUTION_REFUSAL_CODES, projectionFacts } from './RuleConfirmationAxes'
import type { DefectItem, Rule } from '../types'

/**
 * Task E6.4 / C3：规则四轴面板（`RuleConfirmationAxes`）。
 *
 * 本文件要机械钉住四件事（对应 §1 Q11 与 §3 取证 ②③④）：
 * 1. **四轴独立、不是向导**：四行同时渲染，点①只调 `acceptContent`，点②只调 `setExecution`，
 *    没有步骤条/上一步/下一步；
 * 2. **③④ 无写按钮**：两个轴各自只有一个"去收件箱"的导航按钮，点它不发任何 API；
 * 3. **轴② 的禁用原因码原文**：三个后端 409 码各自可见（预测 Tooltip + 真实 409 渲染）；
 * 4. **错误一律渲染成行内 error 态**（不抛出、不弹 toast）。
 */

const mocks = vi.hoisted(() => ({
  acceptContent: vi.fn(),
  setExecution: vi.fn(),
}))

vi.mock('../api/client', async () => {
  const actual = await vi.importActual<typeof import('../api/client')>('../api/client')
  return {
    ...actual,
    rulesApi: {
      ...actual.rulesApi,
      acceptContent: mocks.acceptContent,
      setExecution: mocks.setExecution,
    },
  }
})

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
    defects: [],
    confirmed_at: null,
    confirmed_by: null,
    updated_at: '2026-11-23T00:00:00Z',
    created_at: '2026-11-23T00:00:00Z',
    structure: null,
    scope: null,
    intents: [],
    // E2.7 投影标记（顶层 canonical 位置）
    provenance: {
      source_type: 'rule_set_version',
      source_version_id: 'version-1',
      source_version_no: 3,
    },
    ...overrides,
  }
}

const blockingDefect: DefectItem = {
  type: 'logical_contradiction',
  severity: 'info',
  description: '与 R0002 逻辑矛盾',
}

const openErrorDefect: DefectItem = {
  type: 'missing_value',
  severity: 'error',
  description: '缺少金额阈值',
}

const renderAxes = (props: Partial<ComponentProps<typeof RuleConfirmationAxes>> = {}) =>
  render(
    <RuleConfirmationAxes
      rule={makeRule()}
      mode="live"
      publishedVersionId="version-1"
      publishedVersionNo={3}
      canManage
      onOpenInbox={vi.fn()}
      onChanged={vi.fn()}
      {...props}
    />,
  )

beforeEach(() => {
  vi.clearAllMocks()
  mocks.acceptContent.mockResolvedValue({
    success: true,
    deprecated: false,
    rule_id: 'rule-1',
    rule_code: 'R0001',
    status: 'confirmed',
    confirmed_at: '2026-11-23T00:00:00',
    confirmed_by: 'u-1',
    changed: true,
    axes: { content: 'accepted', execution: 'unchanged', defects: 'unchanged' },
  })
  mocks.setExecution.mockResolvedValue({
    success: true,
    rule_id: 'rule-1',
    enabled: true,
    changed: true,
    mode: 'live',
    reason: 'execution_enabled_by_published_version',
    axes: { content: 'unchanged', execution: 'enabled', defects: 'unchanged' },
  })
})

describe('A 四行一卡：四轴同时渲染，四个操作各自独立（**不是向导**）', () => {
  it('A1 四个轴的行**同时**存在，且没有步骤条 / 上一步 / 下一步', () => {
    const { container } = renderAxes()

    expect(screen.getByTestId('axis-content')).toBeInTheDocument()
    expect(screen.getByTestId('axis-execution')).toBeInTheDocument()
    expect(screen.getByTestId('axis-defects')).toBeInTheDocument()
    expect(screen.getByTestId('axis-waiver')).toBeInTheDocument()
    // 机械排除"向导"形态
    expect(container.querySelector('.ant-steps')).toBeNull()
    expect(screen.queryByText(/下一步|上一步/)).not.toBeInTheDocument()
  })

  it('A2 ① 只调 acceptContent（不碰 execution）；② 只调 setExecution（不碰 accept）', async () => {
    renderAxes()

    await userEvent.click(screen.getByRole('button', { name: /接受内容/ }))
    expect(mocks.acceptContent).toHaveBeenCalledTimes(1)
    expect(mocks.acceptContent).toHaveBeenCalledWith('rule-1')
    expect(mocks.setExecution).not.toHaveBeenCalled()

    mocks.acceptContent.mockClear()
    await userEvent.click(screen.getByRole('button', { name: /启用执行/ }))
    expect(mocks.setExecution).toHaveBeenCalledTimes(1)
    expect(mocks.setExecution).toHaveBeenCalledWith('rule-1', true)
    expect(mocks.acceptContent).not.toHaveBeenCalled()
  })

  it('A3 已 confirmed ⇒ ① 显示"已接受"且禁用（幂等，不再发请求）', async () => {
    renderAxes({ rule: makeRule({ status: 'confirmed' }) })

    const button = screen.getByRole('button', { name: /已接受/ })
    expect(button).toBeDisabled()
    await userEvent.click(button)
    expect(mocks.acceptContent).not.toHaveBeenCalled()
  })

  it('A4 ② 停用恒放行：已启用时给「停用执行」，调用 enabled=false', async () => {
    renderAxes({ rule: makeRule({ enabled: true }) })

    await userEvent.click(screen.getByRole('button', { name: /停用执行/ }))
    expect(mocks.setExecution).toHaveBeenCalledWith('rule-1', false)
  })

  it('A5 shadow 档只读：两个写按钮都不发请求，且展示 would_refuse 原文', async () => {
    renderAxes({
      mode: 'shadow',
      wouldRefuse: [
        {
          code: 'axis_write_blocked_by_open_defect',
          keys: ['status', 'enabled', 'defects'],
          blocked: [
            { rule_id: 'rule-1', rule_code: 'R0001', type: 'logical_contradiction', severity: 'info', description: '冲突' },
          ],
        },
      ],
    })

    expect(screen.getByTestId('axes-shadow-readonly')).toBeInTheDocument()
    expect(screen.getByTestId('axes-would-refuse')).toHaveTextContent('axis_write_blocked_by_open_defect')
    expect(screen.getByText(/keys=status,enabled,defects/)).toBeInTheDocument()

    await userEvent.click(screen.getByRole('button', { name: /接受内容/ }))
    await userEvent.click(screen.getByRole('button', { name: /启用执行/ }))
    expect(mocks.acceptContent).not.toHaveBeenCalled()
    expect(mocks.setExecution).not.toHaveBeenCalled()
  })
})

describe('B ③④ 只读事实 + 链接：零写按钮', () => {
  it('B1 ③ 缺陷轴只有一个"去收件箱"按钮，点了不发任何 API，并给出口径文案', async () => {
    const onOpenInbox = vi.fn()
    renderAxes({ rule: makeRule({ defects: [blockingDefect, openErrorDefect] }), onOpenInbox })

    const axis = screen.getByTestId('axis-defects')
    const buttons = within(axis).getAllByRole('button')
    expect(buttons.map((b) => (b.textContent || '').trim())).toEqual(['去收件箱处置缺陷'])
    expect(axis).toHaveTextContent('缺陷关闭须')
    expect(axis).toHaveTextContent('verified_resolved')
    expect(axis).toHaveTextContent('普通确认**不会**关闭缺陷')

    await userEvent.click(buttons[0])
    expect(onOpenInbox).toHaveBeenCalledTimes(1)
    expect(mocks.acceptContent).not.toHaveBeenCalled()
    expect(mocks.setExecution).not.toHaveBeenCalled()
  })

  it('B2 ③ 按 classifyDefects 的桶归位 + 未处理逐档计数（冲突类与 severity 各自独立计数）', () => {
    renderAxes({ rule: makeRule({ defects: [blockingDefect, openErrorDefect] }) })

    const axis = screen.getByTestId('axis-defects')
    // 归桶取"最严重"：冲突类优先于 error
    expect(axis).toHaveTextContent('归桶：冲突')
    // 逐档计数是 severity 计数（info 级的冲突缺陷同时计入"冲突"与"提示"，两者口径不同、都如实给）
    expect(axis).toHaveTextContent('未处理：冲突 1 / 错误 1 / 警告 0 / 提示 1')
    expect(axis).toHaveTextContent('阻塞 2')
  })

  it('B3 ④ waiver 轴只有一个"去收件箱"按钮；没有数据源时**如实说明**，不编造', async () => {
    const onOpenInbox = vi.fn()
    renderAxes({ onOpenInbox })

    const axis = screen.getByTestId('axis-waiver')
    const buttons = within(axis).getAllByRole('button')
    expect(buttons.map((b) => (b.textContent || '').trim())).toEqual(['去收件箱授予/撤销豁免'])
    expect(screen.getByTestId('axis-waiver-no-source')).toHaveTextContent('RuleOut')
    expect(screen.getByTestId('axis-waiver-no-source')).toHaveTextContent('不提供')

    await userEvent.click(buttons[0])
    expect(onOpenInbox).toHaveBeenCalledTimes(1)
    expect(mocks.setExecution).not.toHaveBeenCalled()
  })

  it('B4 ④ 有豁免事实（调用方传入）时只读列出 expires_at / scope / 操作者', () => {
    renderAxes({
      waivers: [
        { expires_at: '2026-12-31T00:00:00', scope: 'finding', operator: 'u-9' },
        { expires_at: null, scope: 'rule_set', operator: null, reverted_by: 'res-x' },
      ],
    })

    const axis = screen.getByTestId('axis-waiver')
    expect(axis).toHaveTextContent('scope=finding')
    expect(axis).toHaveTextContent('expires_at=2026-12-31T00:00:00')
    expect(axis).toHaveTextContent('操作者=u-9')
    expect(axis).toHaveTextContent('scope=rule_set')
    expect(axis).toHaveTextContent('expires_at=—（无期限）')
    expect(axis).toHaveTextContent('已被撤销')
  })
})

describe('C 轴② 的三个 409 码（原文，逐字）', () => {
  it('C1 本行有未处理阻塞缺陷 ⇒ 启用按钮禁用 + Tooltip/提示给 axis_write_blocked_by_open_defect', () => {
    renderAxes({ rule: makeRule({ defects: [openErrorDefect] }) })

    expect(screen.getByRole('button', { name: /启用执行/ })).toBeDisabled()
    expect(screen.getByTestId('axis-execution-refusal-tooltip')).toHaveTextContent(
      'axis_write_blocked_by_open_defect',
    )
  })

  it('C2 未投影的 legacy 行 ⇒ 禁用 + execution_requires_published_version', () => {
    renderAxes({ rule: makeRule({ provenance: { source_type: 'text' } }) })

    expect(screen.getByRole('button', { name: /启用执行/ })).toBeDisabled()
    expect(screen.getByTestId('axis-execution-refusal-tooltip')).toHaveTextContent(
      'execution_requires_published_version',
    )
    expect(screen.getByText(/未投影（legacy 行）/)).toBeInTheDocument()
  })

  it('C3 投影版本与 published 不一致 ⇒ 禁用 + execution_requires_published_version', () => {
    renderAxes({ publishedVersionId: 'version-9', publishedVersionNo: 9 })

    expect(screen.getByRole('button', { name: /启用执行/ })).toBeDisabled()
    expect(screen.getByTestId('axis-execution-refusal-tooltip')).toHaveTextContent(
      'execution_requires_published_version',
    )
    expect(screen.getByTestId('axis-execution-refusal-tooltip')).toHaveTextContent('不是当前 published 版本')
  })

  it('C4 无 published 版本 ⇒ 禁用 + execution_requires_published_version', () => {
    renderAxes({ publishedVersionId: null, publishedVersionNo: null })

    expect(screen.getByRole('button', { name: /启用执行/ })).toBeDisabled()
    expect(screen.getByTestId('axis-execution-refusal-tooltip')).toHaveTextContent(
      'execution_requires_published_version',
    )
  })

  it('C5 后端 409 execution_disabled_by_published_version ⇒ 行内 error 态给码与原文', async () => {
    mocks.setExecution.mockRejectedValue({
      response: {
        status: 409,
        data: {
          detail: {
            error: 'execution_disabled_by_published_version',
            message:
              'rule_service.execution_disabled_by_published_version: 该规则在 published version 里就是停用的',
            details: { rule_id: 'rule-1', published_version_id: 'version-1' },
          },
        },
      },
    })
    renderAxes()

    await userEvent.click(screen.getByRole('button', { name: /启用执行/ }))

    const alert = screen.getByTestId('axis-execution-error')
    expect(alert).toHaveTextContent('execution_disabled_by_published_version')
    expect(screen.getByTestId('axis-execution-error-message')).toHaveTextContent(
      '该规则在 published version 里就是停用的',
    )
  })

  it('C6 后端 409 axis_write_blocked_by_open_defect ⇒ blocked[] 逐条展示', async () => {
    mocks.setExecution.mockRejectedValue({
      response: {
        status: 409,
        data: {
          detail: {
            error: 'axis_write_blocked_by_open_defect',
            message: 'rule_service.axis_write_blocked_by_open_defect: live 档：该规则存在未处理的阻塞缺陷',
            details: {
              keys: ['enabled'],
              blocked: [
                {
                  rule_id: 'rule-1',
                  rule_code: 'R0001',
                  type: 'logical_contradiction',
                  severity: 'info',
                  description: '与 R0002 逻辑矛盾',
                },
              ],
            },
          },
        },
      },
    })
    // 本地可见事实预测不到的并发状态变化（例如检测链路刚写入阻塞缺陷）时，请求会真的发出去，
    // 后端 409 的 `details.blocked[]` 必须逐条展示（**如实呈现，不吞掉**）。
    renderAxes()
    await userEvent.click(screen.getByRole('button', { name: /启用执行/ }))

    const alert = screen.getByTestId('axis-execution-error')
    expect(alert).toHaveTextContent('axis_write_blocked_by_open_defect')
    expect(alert).toHaveTextContent('blocked[]：logical_contradiction/info：与 R0002 逻辑矛盾')
  })

  it('C7 失败后行内 error 态出现（不抛出、不弹 toast）：① 失败也走同一条路', async () => {
    mocks.acceptContent.mockRejectedValue({
      response: { status: 404, data: { detail: '规则不存在' } },
    })
    renderAxes({ rule: makeRule({ status: 'pending' }) })

    await userEvent.click(screen.getByRole('button', { name: /接受内容/ }))
    expect(screen.getByTestId('axis-content-error')).toHaveTextContent('规则不存在')
    // 其余三行仍在（一次失败不影响其它轴）
    expect(screen.getByTestId('axis-execution')).toBeInTheDocument()
    expect(screen.getByTestId('axis-defects')).toBeInTheDocument()
    expect(screen.getByTestId('axis-waiver')).toBeInTheDocument()
  })

  it('C8 成功提示按轴分流，执行结果带上 mode/reason（可观测事实）', async () => {
    renderAxes()
    await userEvent.click(screen.getByRole('button', { name: /启用执行/ }))

    expect(
      screen.getByText(/已启用执行（mode=live；reason=execution_enabled_by_published_version；changed=true）/),
    ).toBeInTheDocument()
  })
})

describe('D 投影身份解析（provenance，E2.7 登记契约键）', () => {
  it('D1 source_type=rule_set_version 且带 source_version_id ⇒ 判为投影并读出 v{no}', () => {
    expect(projectionFacts(makeRule())).toEqual({
      projected: true,
      versionId: 'version-1',
      versionNo: 3,
    })
  })

  it('D2 非投影 / 缺版本 ⇒ 不判投影、不猜版本号', () => {
    expect(projectionFacts(makeRule({ provenance: { source_type: 'document' } }))).toEqual({
      projected: false,
      versionId: null,
      versionNo: null,
    })
    expect(projectionFacts(makeRule({ provenance: null }))).toEqual({
      projected: false,
      versionId: null,
      versionNo: null,
    })
  })

  it('D3 前端登记的 409 码清单与后端三个码逐字一致（新增码必须显式改这里）', () => {
    expect([...EXECUTION_REFUSAL_CODES]).toEqual([
      'axis_write_blocked_by_open_defect',
      'execution_requires_published_version',
      'execution_disabled_by_published_version',
    ])
  })
})
