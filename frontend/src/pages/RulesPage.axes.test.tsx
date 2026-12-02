import { beforeEach, describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter } from 'react-router-dom'
import RulesPage from './RulesPage'
import type { Rule } from '../types'

/** M6：失败版本遗留的 off/shadow/live 响应字段不得再改变产品界面。 */
const apiMocks = vi.hoisted(() => ({
  rulesList: vi.fn(), snapshots: vi.fn(), defectSummary: vi.fn(), docTypes: vi.fn(),
  ruleSetGet: vi.fn(), checkIntents: vi.fn(), skillList: vi.fn(), update: vi.fn(),
  setExecution: vi.fn(),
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
      update: apiMocks.update,
      setExecution: apiMocks.setExecution,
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

vi.mock('../context/RuleSetContext', () => ({
  useRuleSet: () => ({
    ruleSets: [], current: null, currentId: 'rs-1', loading: false, error: null,
    switchTo: vi.fn(), create: vi.fn(), update: vi.fn(), remove: vi.fn(), refresh: vi.fn(),
  }),
}))

const rule: Rule = {
  id: 'rule-1', rule_no: 1, rule_code: 'R0001', doc_type: '出口报关单',
  check_category: '信息准确性', scenario: null, rule_text: '合同号必须一致',
  tolerance: {}, enabled: false, priority: 100, rule_set_id: 'rs-1', confidence: 0.9,
  status: 'pending', defects: [], confirmed_at: null, confirmed_by: null,
  updated_at: '2026-12-02T00:00:00Z', created_at: '2026-12-02T00:00:00Z',
  structure: null, scope: null, intents: [], provenance: null,
}

async function openRuleList() {
  await userEvent.click(await screen.findByRole('tab', { name: '规则列表' }))
  await screen.findByText('合同号必须一致')
}

beforeEach(() => {
  vi.clearAllMocks()
  apiMocks.rulesList.mockResolvedValue([rule])
  apiMocks.snapshots.mockResolvedValue([])
  apiMocks.docTypes.mockResolvedValue({ doc_types: [], check_categories: [], completeness_category: '齐套性' })
  apiMocks.ruleSetGet.mockResolvedValue({
    id: 'rs-1', name: '规则集', description: null, doc_types: [], check_categories: [],
    use_default_skill: true, is_default: true,
    created_at: '2026-12-02T00:00:00Z', updated_at: '2026-12-02T00:00:00Z',
  })
  apiMocks.checkIntents.mockResolvedValue([])
  apiMocks.skillList.mockResolvedValue([])
  apiMocks.update.mockResolvedValue({ ...rule, enabled: true, status: 'confirmed' })
})

describe('RulesPage 最终产品态', () => {
  for (const retiredMode of ['shadow', 'live']) {
    it(`忽略历史 ${retiredMode} 档位，不展示实验横幅、四轴或收件箱出口`, async () => {
      apiMocks.defectSummary.mockResolvedValue({
        total_rules: 1, healthy: 1, conflict: 0, error: 0, warning: 0, info: 0,
        mode: retiredMode, shadow: retiredMode === 'shadow',
      })
      render(<MemoryRouter><RulesPage /></MemoryRouter>)
      await openRuleList()

      expect(screen.queryByTestId('rules-axes-shadow-banner')).not.toBeInTheDocument()
      expect(screen.queryByTestId('rules-axes-live-banner')).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: '四轴' })).not.toBeInTheDocument()
      expect(screen.queryByText(/收件箱/)).not.toBeInTheDocument()
      expect(screen.getByRole('button', { name: /一键确认并启用/ })).toBeInTheDocument()
    })
  }

  it('历史 live 字段不会把启用操作切到实验 execution 通道', async () => {
    apiMocks.defectSummary.mockResolvedValue({ total_rules: 1, healthy: 1, mode: 'live' })
    render(<MemoryRouter><RulesPage /></MemoryRouter>)
    await openRuleList()

    await userEvent.click(screen.getByRole('switch'))
    await waitFor(() => expect(apiMocks.update).toHaveBeenCalledWith('rule-1', {
      enabled: true,
      status: 'confirmed',
    }))
    expect(apiMocks.setExecution).not.toHaveBeenCalled()
  })
})
