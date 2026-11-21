import { useEffect, useMemo, useState } from 'react'
import {
  Alert,
  Badge,
  Button,
  Card,
  Collapse,
  Empty,
  Input,
  InputNumber,
  Modal,
  Segmented,
  Select,
  Space,
  Spin,
  Switch,
  Tabs,
  Tag,
  Tooltip,
  Typography,
  message,
} from 'antd'
import {
  ReloadOutlined,
  SaveOutlined,
  SearchOutlined,
  ThunderboltOutlined,
  UndoOutlined,
} from '@ant-design/icons'
import { settingsApi, getErrorMessage } from '../../api/client'
import type { RejectedSetting, SettingsItem, PromptOptimizeResult } from '../../types'
import VersionCard from '../../components/VersionCard'

const { Text, Paragraph } = Typography
const { TextArea } = Input

const GROUP_ORDER = [
  'OCR 识别',
  '规则解析',
  '审查与建议',
  '文档类型',
  '图谱',
  '运行参数',
  '实验特性',
]
const ALL_GROUP = '全部'
/** 后端约定的实验特性分组名：只有该分组需要展示影子/放量风险提示 */
const EXPERIMENTAL_GROUP = '实验特性'

type StatusFilter = 'all' | 'custom' | 'prompt' | 'param' | 'mode'

const STATUS_OPTIONS = [
  { label: '全部', value: 'all' },
  { label: '已自定义', value: 'custom' },
  { label: '提示词', value: 'prompt' },
  { label: '运行参数', value: 'param' },
  { label: '实验开关', value: 'mode' },
]

/** kind → 中文类型名（未知 kind 不猜测，显示"未知"并降级为只读） */
const KIND_LABELS: Record<string, string> = {
  text: '提示词',
  mode: '实验开关',
  list: '名单',
  number: '参数',
  boolean: '参数',
}

/** kind → 标签配色 */
const KIND_COLORS: Record<string, string> = {
  text: 'purple',
  mode: 'red',
  list: 'orange',
  number: 'geekblue',
  boolean: 'geekblue',
}

/** kind==='list' 的 placeholder：按元素语义取自后端元数据，未知语义给通用提示 */
const LIST_PLACEHOLDERS: Record<string, string> = {
  tenant_id: '租户 UUID',
  rule_set_id: '规则集 UUID',
}

const kindLabel = (item: SettingsItem) => KIND_LABELS[item.kind] ?? '未知'

const kindColor = (item: SettingsItem) => KIND_COLORS[item.kind]

const listPlaceholder = (item: SettingsItem) =>
  (item.item_kind && LIST_PLACEHOLDERS[item.item_kind]) || '输入后回车添加'

/**
 * 保存前的通用归一化：名单类设置排序去重，避免 JSONB 数组顺序差异造成"看起来没保存"。
 * 只按 kind 处理，不针对具体 key。
 */
export const normalizeForSave = (item: SettingsItem, value: unknown): unknown => {
  if (item.kind !== 'list' || !Array.isArray(value)) return value
  const tokens = value.map((entry) => String(entry ?? '').trim()).filter(Boolean)
  return Array.from(new Set(tokens)).sort()
}

/** 被拒收项的统一提示文案：列出 key 与原因码 */
const formatRejected = (rejected: RejectedSetting[]) =>
  rejected
    .map((entry) =>
      entry.value_preview
        ? `${entry.key}（${entry.reason}，本次值 ${entry.value_preview}）`
        : `${entry.key}（${entry.reason}）`,
    )
    .join('；')

/** 状态筛选：只按 kind 归类，新增 kind 不会误入其它筛选页 */
const matchesStatus = (item: SettingsItem, filter: StatusFilter) => {
  switch (filter) {
    case 'all':
      return true
    case 'custom':
      return !item.is_default
    case 'prompt':
      return item.kind === 'text'
    case 'mode':
      return item.kind === 'mode' || item.kind === 'list'
    default:
      // 运行参数：提示词/实验开关/名单之外的普通参数（含未知 kind，保持可见可降级保存）
      return item.kind !== 'text' && item.kind !== 'mode' && item.kind !== 'list'
  }
}

export default function RuntimeSettingsTab() {
  const [settings, setSettings] = useState<SettingsItem[]>([])
  const [loading, setLoading] = useState(false)
  const [savingKey, setSavingKey] = useState<string | null>(null)
  const [values, setValues] = useState<Record<string, unknown>>({})
  const [optimizing, setOptimizing] = useState(false)
  const [optimizeTarget, setOptimizeTarget] = useState<SettingsItem | null>(null)
  const [optimizeResult, setOptimizeResult] = useState<PromptOptimizeResult | null>(null)
  const [optimizeDraft, setOptimizeDraft] = useState('')
  const [optimizeInstruction, setOptimizeInstruction] = useState('')
  const [activeGroup, setActiveGroup] = useState(ALL_GROUP)
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('all')
  const [searchText, setSearchText] = useState('')
  const [expandedKeys, setExpandedKeys] = useState<string[]>([])

  const syncSettings = (next: SettingsItem[]) => {
    setSettings(next)
    setValues(Object.fromEntries(next.map((s) => [s.key, s.value])))
  }

  const load = async () => {
    setLoading(true)
    try {
      const res = await settingsApi.list()
      syncSettings(res.settings)
    } catch (e) {
      message.error('加载系统设置失败: ' + getErrorMessage(e, ''))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    load()
  }, [])

  const groups = useMemo(() => {
    const map = new Map<string, SettingsItem[]>()
    for (const s of settings) {
      map.set(s.group, [...(map.get(s.group) || []), s])
    }
    const order = (name: string) => {
      const index = GROUP_ORDER.indexOf(name)
      return index === -1 ? GROUP_ORDER.length : index
    }
    return [...map.entries()].sort((a, b) => order(a[0]) - order(b[0]))
  }, [settings])

  const groupTabs = useMemo(
    () => [
      { key: ALL_GROUP, label: `全部（${settings.length}）` },
      ...groups.map(([group, items]) => ({
        key: group,
        label: `${group}（${items.length}）`,
      })),
    ],
    [groups, settings.length],
  )

  const dirtySettings = useMemo(
    () =>
      settings.filter(
        (item) => JSON.stringify(values[item.key]) !== JSON.stringify(item.value),
      ),
    [settings, values],
  )

  const dirtyKeys = useMemo(
    () => new Set(dirtySettings.map((item) => item.key)),
    [dirtySettings],
  )

  const visibleGroups = useMemo(() => {
    const keyword = searchText.trim().toLowerCase()
    const targetGroups =
      activeGroup === ALL_GROUP ? groups : groups.filter(([group]) => group === activeGroup)

    return targetGroups
      .map(([group, items]) => {
        const filtered = items.filter((item) => {
          if (
            keyword &&
            ![item.label, item.description, item.key].some((text) =>
              String(text || '')
                .toLowerCase()
                .includes(keyword),
            )
          ) {
            return false
          }
          if (!matchesStatus(item, statusFilter)) return false
          return true
        })
        return [group, filtered] as const
      })
      .filter(([, items]) => items.length > 0)
  }, [activeGroup, groups, searchText, statusFilter])

  const saveItem = async (item: SettingsItem, value: unknown) => {
    setSavingKey(item.key)
    try {
      const res = await settingsApi.update([
        { key: item.key, value: value === null ? null : normalizeForSave(item, value) },
      ])
      syncSettings(res.settings)
      const rejected = res.rejected ?? []
      if (rejected.length > 0) {
        message.warning(
          `「${item.label}」未被接受，仍按原值：${formatRejected(rejected)}`,
        )
        return
      }
      message.success(
        value === null ? `「${item.label}」已重置为默认` : `「${item.label}」已保存`,
      )
    } catch (e) {
      message.error('保存失败: ' + getErrorMessage(e, ''))
    } finally {
      setSavingKey(null)
    }
  }

  const saveAllDirty = async () => {
    if (dirtySettings.length === 0) return
    setSavingKey('__all__')
    try {
      const payload = dirtySettings.map((item) => ({
        key: item.key,
        value: normalizeForSave(item, values[item.key]),
      }))
      const res = await settingsApi.update(payload)
      syncSettings(res.settings)
      const rejected = res.rejected ?? []
      if (rejected.length > 0) {
        message.warning(
          `已提交 ${payload.length} 项，其中 ${rejected.length} 项未被接受：${formatRejected(rejected)}`,
        )
        return
      }
      message.success(`已保存 ${dirtySettings.length} 项设置`)
    } catch (e) {
      message.error('批量保存失败: ' + getErrorMessage(e, ''))
    } finally {
      setSavingKey(null)
    }
  }

  const openOptimize = (item: SettingsItem) => {
    setOptimizeTarget(item)
    setOptimizeResult(null)
    setOptimizeDraft('')
    setOptimizeInstruction('')
  }

  const runOptimize = async () => {
    if (!optimizeTarget) return
    setOptimizing(true)
    setOptimizeResult(null)
    try {
      const res = await settingsApi.optimizePrompt(
        optimizeTarget.key,
        String(values[optimizeTarget.key] ?? ''),
        optimizeInstruction,
      )
      setOptimizeResult(res)
      setOptimizeDraft(res.suggested || '')
      if (res.error) message.warning(res.error)
    } catch (e) {
      message.error('优化失败: ' + getErrorMessage(e, ''))
    } finally {
      setOptimizing(false)
    }
  }

  const applyOptimized = async () => {
    if (!optimizeTarget || !optimizeDraft.trim()) return
    await saveItem(optimizeTarget, optimizeDraft)
    setOptimizeTarget(null)
    setOptimizeResult(null)
    setOptimizeInstruction('')
  }

  const expandGroup = (items: SettingsItem[]) => {
    setExpandedKeys((prev) =>
      Array.from(new Set([...prev, ...items.map((item) => item.key)])),
    )
  }

  const collapseGroup = (items: SettingsItem[]) => {
    const keys = new Set(items.map((item) => item.key))
    setExpandedKeys((prev) => prev.filter((key) => !keys.has(key)))
  }

  const renderEditor = (item: SettingsItem) => {
    const value = values[item.key]
    const isText = item.kind === 'text'
    const rows = item.key === 'rule_import.system'
      ? 18
      : item.key.startsWith('ocr.') || item.key.startsWith('rule_import.')
        ? 12
        : 8
    const modeOptions = item.options ?? []
    const modeHint = modeOptions.find(
      (option) => option.value === String(value ?? ''),
    )?.hint

    return (
      <Space direction="vertical" style={{ width: '100%' }} size={12}>
        {item.description && (
          <div className="settings-editor-description">{item.description}</div>
        )}

        {item.kind === 'text' && (
          <TextArea
            rows={rows}
            value={String(value ?? '')}
            onChange={(e) => setValues((cur) => ({ ...cur, [item.key]: e.target.value }))}
            style={{ fontFamily: 'monospace', fontSize: 12 }}
          />
        )}

        {item.kind === 'number' && (
          <InputNumber
            value={value as number}
            min={item.min ?? 0}
            max={item.max}
            step={item.step ?? 0.1}
            addonAfter={item.unit}
            onChange={(next) => setValues((cur) => ({ ...cur, [item.key]: next }))}
            style={{ width: 200 }}
          />
        )}

        {item.kind === 'boolean' && (
          <Switch
            checked={Boolean(value)}
            checkedChildren="开"
            unCheckedChildren="关"
            onChange={(next) => setValues((cur) => ({ ...cur, [item.key]: next }))}
          />
        )}

        {item.kind === 'mode' && (
          <Space direction="vertical" size={4} style={{ width: '100%' }}>
            <Segmented
              value={String(value ?? '')}
              options={modeOptions.map((option) => ({
                label: option.label,
                value: option.value,
              }))}
              onChange={(next) => setValues((cur) => ({ ...cur, [item.key]: next }))}
            />
            {modeHint && (
              <Text type="secondary" style={{ fontSize: 12 }}>
                {modeHint}
              </Text>
            )}
            {item.retire_condition && (
              <Text type="secondary" style={{ fontSize: 12 }}>
                退役条件：{item.retire_condition}
              </Text>
            )}
          </Space>
        )}

        {item.kind === 'list' && (
          <Space direction="vertical" size={4} style={{ width: '100%' }}>
            <Select
              mode="tags"
              allowClear
              style={{ width: '100%' }}
              value={Array.isArray(value) ? (value as string[]) : []}
              tokenSeparators={[',', '\n', ' ']}
              placeholder={listPlaceholder(item)}
              onChange={(next) => setValues((cur) => ({ ...cur, [item.key]: next }))}
            />
            {item.empty_means && (
              <Text type="secondary" style={{ fontSize: 12 }}>
                留空表示：{item.empty_means}
              </Text>
            )}
          </Space>
        )}

        <div
          style={{
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 12,
            flexWrap: 'wrap',
          }}
        >
          {isText ? (
            <Button
              icon={<ThunderboltOutlined />}
              loading={optimizing && optimizeTarget?.key === item.key}
              onClick={() => openOptimize(item)}
            >
              LLM 优化
            </Button>
          ) : (
            <span />
          )}

          <Space>
            <Tooltip
              title={
                item.is_default
                  ? '当前为内置默认值，无需重置'
                  : '恢复为内置默认提示词/参数'
              }
            >
              <Button
                icon={<UndoOutlined />}
                disabled={item.is_default || savingKey === item.key}
                onClick={() => saveItem(item, null)}
              >
                重置默认
              </Button>
            </Tooltip>
            <Button
              type="primary"
              icon={<SaveOutlined />}
              loading={savingKey === item.key}
              disabled={!dirtyKeys.has(item.key)}
              onClick={() => saveItem(item, values[item.key])}
            >
              保存
            </Button>
          </Space>
        </div>
      </Space>
    )
  }

  const renderGroup = ([group, items]: readonly [string, SettingsItem[]]) => {
    const customCount = items.filter((item) => !item.is_default).length

    return (
      <Card
        key={group}
        size="small"
        className="settings-group-card"
        title={
          <Space size={8}>
            <Text strong>{group}</Text>
            <Tag>{items.length}</Tag>
            {customCount > 0 && <Tag color="blue">{customCount} 项已自定义</Tag>}
          </Space>
        }
        extra={
          <Space size={4}>
            <Button size="small" type="text" onClick={() => expandGroup(items)}>
              展开本组
            </Button>
            <Button size="small" type="text" onClick={() => collapseGroup(items)}>
              收起本组
            </Button>
          </Space>
        }
        style={{ marginBottom: 16 }}
      >
        {group === EXPERIMENTAL_GROUP && (
          <Alert
            type="warning"
            showIcon
            style={{ marginBottom: 12 }}
            message="实验特性尚未默认启用"
            description={
              <div style={{ fontSize: 12, lineHeight: 1.7 }}>
                <div>这些开关是新链路的入口，默认全部为 off，验证通过后才会逐步放量。</div>
                <div>shadow：新链路只写影子数据，对正式规则、图谱、审查结果零副作用。</div>
                <div>pipeline.kill_switch 可一键关闭全部实验链路（含影子运行）。</div>
                <div>每次审查任务都会把当时的开关快照写入运行记录，便于复现当次配置。</div>
              </div>
            }
          />
        )}
        <Collapse
          ghost
          activeKey={expandedKeys}
          onChange={(keys) => setExpandedKeys(typeof keys === 'string' ? [keys] : keys)}
          items={items.map((item) => ({
            key: item.key,
            label: (
              <div className="settings-item-label">
                <div className="settings-item-label-main">
                  <Text strong>{item.label}</Text>
                  {item.risk === 'high' && <Tag color="red">实验</Tag>}
                  {!item.is_default && <Tag color="blue">已自定义</Tag>}
                  {dirtyKeys.has(item.key) && <Tag color="orange">未保存</Tag>}
                </div>
                <div className="settings-item-label-meta">
                  <Text
                    type="secondary"
                    style={{
                      fontSize: 12,
                      maxWidth: 220,
                      overflow: 'hidden',
                      textOverflow: 'ellipsis',
                      whiteSpace: 'nowrap',
                    }}
                  >
                    {item.key}
                  </Text>
                  <Tag color={kindColor(item)}>
                    {kindLabel(item)}
                  </Tag>
                </div>
              </div>
            ),
            children: renderEditor(item),
          }))}
        />
      </Card>
    )
  }

  const toolbar = (
    <Space wrap style={{ justifyContent: 'flex-end' }}>
      <Input
        allowClear
        prefix={<SearchOutlined />}
        placeholder="搜索设置名称、说明或键"
        value={searchText}
        onChange={(e) => setSearchText(e.target.value)}
        style={{ width: 230 }}
      />
      <Segmented
        value={statusFilter}
        options={STATUS_OPTIONS}
        onChange={(value) => setStatusFilter(value as StatusFilter)}
      />
    </Space>
  )

  const tabContent =
    visibleGroups.length === 0 ? (
      <Empty
        description="没有匹配的设置项"
        style={{ paddingTop: 48, paddingBottom: 48 }}
      />
    ) : (
      <div>{visibleGroups.map(renderGroup)}</div>
    )

  return (
    <div>
      <div
        style={{
          display: 'flex',
          justifyContent: 'flex-end',
          gap: 12,
          marginBottom: 12,
        }}
      >
        <Badge count={dirtySettings.length} size="small">
          <Button
            type="primary"
            icon={<SaveOutlined />}
            disabled={dirtySettings.length === 0}
            loading={savingKey === '__all__'}
            onClick={saveAllDirty}
          >
            保存全部修改
          </Button>
        </Badge>
        <Button icon={<ReloadOutlined />} onClick={load} loading={loading}>
          刷新
        </Button>
      </div>

      <VersionCard />

      {loading ? (
        <div style={{ textAlign: 'center', padding: 60 }}>
          <Spin size="large" tip="加载设置中...">
            <div style={{ padding: 40 }} />
          </Spin>
        </div>
      ) : settings.length === 0 ? (
        <Empty description="暂无设置项" />
      ) : (
        <>
          <Tabs
            activeKey={activeGroup}
            onChange={setActiveGroup}
            items={groupTabs.map((tab) => ({ key: tab.key, label: tab.label }))}
            tabBarExtraContent={toolbar}
          />
          {tabContent}
        </>
      )}

      <Modal
        title={`LLM 优化提示词 - ${optimizeTarget?.label || ''}`}
        open={Boolean(optimizeTarget)}
        onCancel={() => {
          setOptimizeTarget(null)
          setOptimizeResult(null)
          setOptimizeInstruction('')
        }}
        width={860}
        footer={
          optimizeResult ? (
            <Space>
              <Button
                onClick={() => {
                  setOptimizeTarget(null)
                  setOptimizeResult(null)
                  setOptimizeInstruction('')
                }}
              >
                放弃
              </Button>
              <Button
                type="primary"
                disabled={!optimizeDraft.trim()}
                onClick={applyOptimized}
              >
                应用该版本
              </Button>
            </Space>
          ) : (
            <Space>
              <Button onClick={() => setOptimizeTarget(null)}>取消</Button>
              <Button type="primary" loading={optimizing} onClick={runOptimize}>
                开始优化
              </Button>
            </Space>
          )
        }
      >
        {optimizeTarget && !optimizeResult && (
          <Space direction="vertical" style={{ width: '100%' }}>
            <Alert
              type="info"
              showIcon
              message="优化不会直接覆盖"
              description="LLM 会基于当前提示词生成建议版本与改动说明，确认后再应用。占位符（{xxx}）会被要求保持不变。"
            />
            <div>
              <Text type="secondary">优化要求（可选）：</Text>
              <TextArea
                rows={2}
                value={optimizeInstruction}
                onChange={(e) => setOptimizeInstruction(e.target.value)}
                placeholder="例如：强调多行明细必须汇总、输出必须严格 JSON…"
              />
            </div>
          </Space>
        )}
        {optimizeResult && (
          <Space direction="vertical" style={{ width: '100%' }}>
            {optimizeResult.error && (
              <Alert type="error" showIcon message={optimizeResult.error} />
            )}
            {optimizeResult.reasoning && (
              <div>
                <Text strong>改动说明：</Text>
                <Paragraph style={{ marginTop: 4, whiteSpace: 'pre-wrap' }}>
                  {optimizeResult.reasoning}
                </Paragraph>
              </div>
            )}
            <div>
              <Text strong>优化后的提示词（可再编辑）：</Text>
              <TextArea
                rows={14}
                value={optimizeDraft}
                onChange={(e) => setOptimizeDraft(e.target.value)}
                style={{ fontFamily: 'monospace', fontSize: 12, marginTop: 4 }}
              />
            </div>
          </Space>
        )}
      </Modal>
    </div>
  )
}
