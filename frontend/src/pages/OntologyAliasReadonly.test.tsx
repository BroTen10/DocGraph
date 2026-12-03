import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { checkIntentsApi, docTypesApi, ontologyCandidatesApi } from '../api/client'
import type { CheckIntentItem, DocTypeItem } from '../types'
import CheckIntentsPage from './CheckIntentsPage'
import DocTypesPage from './DocTypesPage'

/**
 * Task E2.6 / C5：前端不再提供「裸别名表编辑」。
 *
 * 约定（与后端同批）：
 * 1. 文档类型页 / 检查项页的别名一律**只读展示**（有引导文案说明人工裁决走 Resolution）；
 * 2. 新建与更新请求体**不得**再携带 ``aliases`` / ``field_aliases``
 *    （后端 4 个 DTO 已删字段，传了即 422）。
 */

vi.mock('../auth/AuthContext', () => ({
  useAuth: () => ({ hasPermission: () => true, user: null, memberships: [] }),
}))
vi.mock('../components/VersionCard', () => ({ default: () => null }))
vi.mock('../context/RuleSetContext', () => ({
  useRuleSet: () => ({ currentId: 'rs-1', current: { id: 'rs-1', name: '测试规则集' } }),
}))

const docType: DocTypeItem = {
  id: 'dt-1',
  name: '示例单据',
  description: '示例',
  key_fields: ['金额'],
  aliases: ['示例单'],
  field_aliases: { 总金额: '金额' },
  stamp_required: null,
  business_meaning: null,
  has_sample: false,
  source: 'manual',
  status: 'active',
  created_at: null,
  updated_at: null,
}

const intent: CheckIntentItem = {
  id: 'ci-1',
  name: '金额一致性',
  description: null,
  aliases: ['金额校验'],
  sort_order: 10,
  source: 'manual',
  status: 'active',
  rule_count: 0,
}

const confirmButton = () => screen.getByRole('button', { name: /确\s*定|OK/ })
const cancelButton = () => screen.getByRole('button', { name: /取\s*消|Cancel/ })

afterEach(() => {
  vi.restoreAllMocks()
})

beforeEach(() => {
  // Task E6.3 C4：两页新增「本体候选」卡片，挂载即拉候选列表。
  // 本文件只关心"别名只读"，故**显式 mock** 该请求：既不发真实网络请求，
  // 也不让卡片停留在 loading（卡片自身的 403/网络 error 态由 OntologyResolutionCard.test.tsx 钉住）。
  vi.spyOn(ontologyCandidatesApi, 'list').mockResolvedValue({
    candidates: [],
    total: 0,
    escalated: 0,
    mode: 'live',
    shadow: false,
  })
})

describe('DocTypesPage：别名只读 + 请求体不含别名字段', () => {
  it('列表把别名标为只读，新建弹窗不再有别名输入，提交不带 aliases/field_aliases', async () => {
    vi.spyOn(docTypesApi, 'list').mockResolvedValue({
      doc_types: [docType],
      total: 1,
      pending_count: 0,
    })
    const create = vi.spyOn(docTypesApi, 'create').mockResolvedValue(docType)

    render(<DocTypesPage />)
    expect(await screen.findByText('示例单据')).toBeInTheDocument()
    expect(screen.getAllByText(/别名（只读）/).length).toBeGreaterThan(0)

    await userEvent.click(screen.getByRole('button', { name: /新建文档类型/ }))
    expect((await screen.findAllByText(/不再手工编辑/)).length).toBeGreaterThan(0)
    // 旧入口的编辑标签必须消失（Form.Item name="aliases" 不再渲染）
    expect(screen.queryByText('别名（同义叫法）')).not.toBeInTheDocument()

    await userEvent.type(screen.getByLabelText('类型名称'), '新类型甲')
    await userEvent.click(confirmButton())

    await waitFor(() => expect(create).toHaveBeenCalledTimes(1))
    const payload = create.mock.calls[0][0] as unknown as Record<string, unknown>
    expect(payload.name).toBe('新类型甲')
    expect(payload).not.toHaveProperty('aliases')
    expect(payload).not.toHaveProperty('field_aliases')
    expect(payload).not.toHaveProperty('field_aliases_list')
  })

  it('编辑弹窗只读展示既有别名，提交同样不带别名字段', async () => {
    vi.spyOn(docTypesApi, 'list').mockResolvedValue({
      doc_types: [docType],
      total: 1,
      pending_count: 0,
    })
    const update = vi.spyOn(docTypesApi, 'update').mockResolvedValue(docType)

    render(<DocTypesPage />)
    await screen.findByText('示例单据')
    await userEvent.click(screen.getByRole('button', { name: /编\s*辑$/ }))

    // 只读展示：别名与字段别名都能看到，但没有可编辑输入
    expect((await screen.findAllByText('示例单')).length).toBeGreaterThan(1)
    expect(screen.queryByText('别名（同义叫法）')).not.toBeInTheDocument()

    await userEvent.click(confirmButton())
    await waitFor(() => expect(update).toHaveBeenCalledTimes(1))
    const payload = update.mock.calls[0][1] as unknown as Record<string, unknown>
    expect(payload).not.toHaveProperty('aliases')
    expect(payload).not.toHaveProperty('field_aliases')
  })
})

describe('CheckIntentsPage：别名只读 + 请求体不含 aliases', () => {
  // 多次打开/关闭 antd 弹窗 + userEvent 逐键输入，全量并发时接近 30s 默认上限；
  // 单跑约 16s。这里只放宽本用例的时间预算，断言与路径不变。
  it('新建与编辑都不再提交别名；别名以只读形式展示', async () => {
    vi.spyOn(checkIntentsApi, 'list').mockResolvedValue([intent])
    const create = vi.spyOn(checkIntentsApi, 'create').mockResolvedValue(intent)
    const update = vi.spyOn(checkIntentsApi, 'update').mockResolvedValue(intent)

    render(<CheckIntentsPage />)
    expect(await screen.findByText('金额一致性')).toBeInTheDocument()

    // 先打开一次编辑（写入只读别名），再新建：新建弹窗**不得**残留上一行的别名
    await userEvent.click(screen.getAllByRole('button', { name: /编\s*辑$/ })[0])
    expect((await screen.findAllByText('金额校验')).length).toBeGreaterThan(1)
    await userEvent.click(screen.getByRole('button', { name: /取\s*消|Cancel/ }))

    await userEvent.click(screen.getByRole('button', { name: /新建检查项/ }))
    const createDialog = await screen.findByRole('dialog')
    expect(within(createDialog).getByText('别名（只读）')).toBeInTheDocument()
    // 新建弹窗内的只读别名必须为空（列表里那一条不影响本断言）
    expect(within(createDialog).queryByText('金额校验')).not.toBeInTheDocument()
    await userEvent.type(screen.getByLabelText('检查项名称'), '形式合规')
    await userEvent.click(confirmButton())
    await waitFor(() => expect(create).toHaveBeenCalledTimes(1))
    expect(create.mock.calls[0][0]).toBe('rs-1')
    expect(create.mock.calls[0][1]).not.toHaveProperty('aliases')

    await userEvent.click(screen.getAllByRole('button', { name: /编\s*辑$/ })[0])
    expect((await screen.findAllByText('金额校验')).length).toBeGreaterThan(1)
    await userEvent.click(confirmButton())
    await waitFor(() => expect(update).toHaveBeenCalledTimes(1))
    expect(update.mock.calls[0][0]).toBe('rs-1')
    expect(update.mock.calls[0][2]).not.toHaveProperty('aliases')

    // 改名/状态更新仍照常提交（只读别名不影响其它字段）
    await userEvent.click(screen.getAllByRole('button', { name: /编\s*辑$/ })[0])
    await userEvent.clear(screen.getByLabelText('检查项名称'))
    await userEvent.type(screen.getByLabelText('检查项名称'), '金额核对')
    await userEvent.click(confirmButton())
    await waitFor(() => expect(update).toHaveBeenCalledTimes(2))
    const payload = update.mock.calls[1][2] as unknown as Record<string, unknown>
    expect(payload.name).toBe('金额核对')
    expect(payload).not.toHaveProperty('aliases')
  }, 60_000)
})
