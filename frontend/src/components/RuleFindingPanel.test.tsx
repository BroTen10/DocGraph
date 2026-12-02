import { beforeEach, describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import RuleFindingPanel from './RuleFindingPanel'
import type { RuleFindingItem, RuleFindingListResponse } from '../types'

const apiMocks = vi.hoisted(() => ({
  list: vi.fn(),
  bulkResolve: vi.fn(),
}))

vi.mock('../api/client', async () => {
  const actual = await vi.importActual<typeof import('../api/client')>('../api/client')
  return {
    ...actual,
    ruleFindingsApi: apiMocks,
  }
})

function finding(id: string, reasonCode: string): RuleFindingItem {
  return {
    id,
    type: 'uncertainty',
    severity: 'warning',
    blocking: true,
    status: 'open',
    reason_code: reasonCode,
    target_kind: 'candidate',
    target_ref: `target-${id}`,
    candidate_id: null,
    cluster_key: null,
    impact: {},
    reopen_count: 0,
    attempt_count: 0,
    created_at: null,
    updated_at: null,
    resolved_at: null,
  }
}

const response: RuleFindingListResponse = {
  items: [
    finding('finding-1', 'semantic_gap'),
    finding('finding-2', 'semantic_gap'),
    finding('finding-3', 'ambiguous_scope'),
  ],
  next_cursor: null,
  total: 3,
  truncated: false,
  run_id: 'run-1',
  rule_set_id: 'rule-set-1',
  facets: {
    status: { open: 3 },
    type: { uncertainty: 3 },
    reason_code: { semantic_gap: 2, ambiguous_scope: 1 },
  },
}

function checkboxFor(target: string) {
  const row = screen.getByText(target).closest('tr')
  if (!row) throw new Error(`找不到 ${target} 所在行`)
  return within(row).getByRole('checkbox')
}

describe('RuleFindingPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    apiMocks.list.mockResolvedValue(response)
    apiMocks.bulkResolve.mockResolvedValue({
      rule_set_id: 'rule-set-1',
      run_id: 'run-1',
      action: 'accept_auto_fix',
      resolved: 2,
      finding_ids: ['finding-1', 'finding-2'],
    })
  })

  it('只加载当前规则集，并把状态、类型、原因筛选传给列表接口', async () => {
    const user = userEvent.setup()
    render(<RuleFindingPanel ruleSetId="rule-set-1" canManage />)

    await waitFor(() => expect(apiMocks.list).toHaveBeenCalledWith('rule-set-1', {
      status: 'open',
      limit: 200,
    }))

    await user.click(screen.getByRole('combobox', { name: '按类型筛选' }))
    await user.click(await screen.findByText('uncertainty（3）'))
    await user.click(screen.getByRole('combobox', { name: '按原因筛选' }))
    await user.click(await screen.findByText('semantic_gap（2）'))

    await waitFor(() => expect(apiMocks.list).toHaveBeenLastCalledWith('rule-set-1', {
      status: 'open',
      type: 'uncertainty',
      reason_code: 'semantic_gap',
      limit: 200,
    }))
  })

  it('同原因条目按显式 ID 批量处置，且不要求填写理由', async () => {
    const user = userEvent.setup()
    render(<RuleFindingPanel ruleSetId="rule-set-1" canManage />)
    await screen.findByText('target-finding-1')

    expect(screen.queryByLabelText(/理由/)).not.toBeInTheDocument()
    expect(screen.queryByPlaceholderText(/理由/)).not.toBeInTheDocument()
    await user.click(checkboxFor('target-finding-1'))
    await user.click(checkboxFor('target-finding-2'))
    await user.click(screen.getByRole('button', { name: /批量采纳（2）/ }))
    await user.click(await screen.findByRole('button', { name: /^(OK|确\s*定)$/ }))

    await waitFor(() => expect(apiMocks.bulkResolve).toHaveBeenCalledWith('rule-set-1', {
      finding_ids: ['finding-1', 'finding-2'],
      action: 'accept_auto_fix',
      filters: { status: 'open' },
    }))
  })

  it('不同原因混选时禁用批量动作', async () => {
    const user = userEvent.setup()
    render(<RuleFindingPanel ruleSetId="rule-set-1" canManage />)
    await screen.findByText('target-finding-1')

    await user.click(checkboxFor('target-finding-1'))
    await user.click(checkboxFor('target-finding-3'))

    expect(screen.getByRole('button', { name: /批量采纳（2）/ })).toBeDisabled()
    expect(screen.getByRole('button', { name: /批量判为误报/ })).toBeDisabled()
    expect(screen.getByText('请先按原因筛成同类问题，再执行批量处置')).toBeInTheDocument()
  })
})
