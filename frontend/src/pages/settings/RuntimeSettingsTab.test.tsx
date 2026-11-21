import { afterEach, describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { settingsApi } from '../../api/client'
import type { SettingsItem } from '../../types'
import RuntimeSettingsTab, { normalizeForSave } from './RuntimeSettingsTab'

// VersionCard 自己会请求 /api/version；这里替换成空组件，避免用例依赖无关请求
vi.mock('../../components/VersionCard', () => ({ default: () => null }))

/** 四态实验开关：元数据全部由后端给出，前端不做 key 判断 */
const modeSetting: SettingsItem = {
  key: 'rules.parser_v2_mode',
  label: '规则解析 V2 模式',
  group: '实验特性',
  description: '多轮 Rule Compiler V2（候选/批判/修复）',
  kind: 'mode',
  value: 'off',
  is_default: true,
  risk: 'high',
  retire_condition: '旧解析链路删除并稳定运行一个版本后',
  options: [
    { value: 'off', label: '关闭' },
    { value: 'shadow', label: '影子', hint: '只写影子数据，不影响正式结果' },
    { value: 'canary', label: '灰度' },
    { value: 'on', label: '正式' },
  ],
}

/** 名单类设置：元素语义来自 item_kind，留空含义来自 empty_means */
const listSetting: SettingsItem = {
  key: 'rules.publish_tenant_allowlist',
  label: '发布放量租户',
  group: '实验特性',
  description: '只有名单内租户读取新发布的规则版本',
  kind: 'list',
  value: [],
  is_default: true,
  item_kind: 'tenant_id',
  empty_means: '不限制',
}

const expand = async (label: string) => {
  await userEvent.click(await screen.findByText(label))
}

/** antd 按钮的可访问名带图标 aria-label（如 "save 保存"），用后缀匹配避免歧义 */
const itemSaveButton = () => screen.getByRole('button', { name: /保存$/ })
const saveAllButton = () => screen.getByRole('button', { name: /保存全部修改$/ })

afterEach(() => {
  vi.restoreAllMocks()
})

describe('RuntimeSettingsTab：通用渲染', () => {
  it('mode 项渲染为 Segmented，切到影子后按后端值保存并显示 hint', async () => {
    vi.spyOn(settingsApi, 'list').mockResolvedValue({ settings: [modeSetting] })
    const update = vi.spyOn(settingsApi, 'update').mockResolvedValue({
      settings: [{ ...modeSetting, value: 'shadow', is_default: false }],
    })

    render(<RuntimeSettingsTab />)
    await expand('规则解析 V2 模式')

    // 四态选项来自后端 options，不是前端写死的字面量
    expect(await screen.findByText('关闭')).toBeInTheDocument()
    expect(screen.getByText('灰度')).toBeInTheDocument()
    expect(screen.getByText('正式')).toBeInTheDocument()

    await userEvent.click(screen.getByText('影子'))

    expect(await screen.findByText('只写影子数据，不影响正式结果')).toBeInTheDocument()
    expect(screen.getByText(/退役条件：旧解析链路删除/)).toBeInTheDocument()

    await userEvent.click(itemSaveButton())

    await waitFor(() => {
      expect(update).toHaveBeenCalledWith([
        { key: 'rules.parser_v2_mode', value: 'shadow' },
      ])
    })
  })

  it('list 项渲染 tags 输入，保存前排序去重', async () => {
    vi.spyOn(settingsApi, 'list').mockResolvedValue({ settings: [listSetting] })
    const update = vi.spyOn(settingsApi, 'update').mockResolvedValue({
      settings: [{ ...listSetting, value: ['t1', 't2'], is_default: false }],
    })

    render(<RuntimeSettingsTab />)
    await expand('发布放量租户')

    const input = await screen.findByRole('combobox')
    expect(screen.getByText('租户 UUID')).toBeInTheDocument()
    expect(screen.getByText(/留空表示：不限制/)).toBeInTheDocument()

    // tokenSeparators 里的逗号即可提交一个标签（Enter 只在菜单关闭时生效）
    await userEvent.type(input, 't2,')
    await userEvent.type(input, 't1,')
    await userEvent.click(itemSaveButton())

    await waitFor(() => {
      expect(update).toHaveBeenCalledWith([
        { key: 'rules.publish_tenant_allowlist', value: ['t1', 't2'] },
      ])
    })
  })

  it('实验特性分组在 Collapse 之上显示风险提示', async () => {
    vi.spyOn(settingsApi, 'list').mockResolvedValue({
      settings: [modeSetting, listSetting],
    })

    render(<RuntimeSettingsTab />)

    const riskLine = await screen.findByText(/对正式规则、图谱、审查结果零副作用/)
    expect(screen.getByText(/pipeline\.kill_switch 可一键关闭全部实验链路/)).toBeInTheDocument()
    expect(screen.getByText(/开关快照写入运行记录/)).toBeInTheDocument()

    const alertEl = riskLine.closest('.ant-alert')
    const collapseEl = document.querySelector('.ant-collapse')
    expect(alertEl).not.toBeNull()
    expect(collapseEl).not.toBeNull()
    // 提示必须在分组折叠面板之前（比对文档顺序）
    expect(
      Boolean(
        alertEl!.compareDocumentPosition(collapseEl!) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true)
  })

  it('响应含 rejected 时给出 warning，列出 key 与原因码', async () => {
    vi.spyOn(settingsApi, 'list').mockResolvedValue({ settings: [modeSetting] })
    vi.spyOn(settingsApi, 'update').mockResolvedValue({
      settings: [modeSetting],
      rejected: [
        { key: 'rules.parser_v2_mode', reason: 'invalid_value', value_preview: 'on' },
      ],
    })

    render(<RuntimeSettingsTab />)
    await expand('规则解析 V2 模式')
    await userEvent.click(screen.getByText('正式'))
    await userEvent.click(itemSaveButton())

    expect(await screen.findByText(/invalid_value/)).toBeInTheDocument()
    expect(screen.getByText(/未被接受，仍按原值/)).toBeInTheDocument()
  })

  it('批量保存同样归一化名单，并在有 rejected 时提示', async () => {
    vi.spyOn(settingsApi, 'list').mockResolvedValue({ settings: [listSetting] })
    const update = vi.spyOn(settingsApi, 'update').mockResolvedValue({
      settings: [listSetting],
      rejected: [{ key: 'rules.publish_tenant_allowlist', reason: 'not_allowed' }],
    })

    render(<RuntimeSettingsTab />)
    await expand('发布放量租户')

    const input = await screen.findByRole('combobox')
    await userEvent.type(input, 'z,')
    await userEvent.type(input, 'a,')
    await userEvent.click(saveAllButton())

    await waitFor(() => {
      expect(update).toHaveBeenCalledWith([
        { key: 'rules.publish_tenant_allowlist', value: ['a', 'z'] },
      ])
    })
    expect(await screen.findByText(/not_allowed/)).toBeInTheDocument()
  })

  it('未知 kind 不崩溃：降级为不可编辑并保留保存按钮', async () => {
    const unknownSetting: SettingsItem = {
      key: 'future.quantum_mode',
      label: '未来类型设置',
      group: '运行参数',
      description: '后端先行注册、前端本版本还不认识的类型',
      // 后端可能先于前端注册新 kind：类型上允许，运行时只降级不崩溃
      kind: 'quantum',
      value: 'x',
      is_default: true,
    }
    vi.spyOn(settingsApi, 'list').mockResolvedValue({ settings: [unknownSetting] })

    render(<RuntimeSettingsTab />)

    expect(await screen.findByText('未来类型设置')).toBeInTheDocument()
    expect(screen.getByText('未知')).toBeInTheDocument()

    // 展开仍然安全：没有任何编辑器可渲染，只剩保存按钮
    await expand('未来类型设置')
    expect(itemSaveButton()).toBeInTheDocument()
    // 降级分支不渲染任何编辑器：没有 Select，也没有该项自己的 Segmented
    expect(document.querySelectorAll('.ant-select')).toHaveLength(0)
    expect(document.querySelectorAll('.ant-segmented')).toHaveLength(1)
    expect(screen.getByText('未知')).toBeInTheDocument()
  })

  it('名单归一化：排序、去重并忽略空白项', () => {
    expect(normalizeForSave(listSetting, [' t2 ', 't1', 't2', '', 't1'])).toEqual([
      't1',
      't2',
    ])
    // 非名单类型原样返回，不做任何猜测
    expect(normalizeForSave({ ...listSetting, kind: 'text' }, 'raw')).toBe('raw')
  })
})
