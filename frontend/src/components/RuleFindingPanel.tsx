import { useEffect, useMemo, useState } from 'react'
import { Alert, Button, Card, Popconfirm, Select, Space, Table, Tag, Typography, message } from 'antd'
import { CheckOutlined, ReloadOutlined, StopOutlined } from '@ant-design/icons'
import { getErrorMessage, ruleFindingsApi } from '../api/client'
import type { RuleFindingItem, RuleFindingListResponse } from '../types'

const { Text } = Typography

const EMPTY: RuleFindingListResponse = {
  items: [],
  next_cursor: null,
  total: 0,
  truncated: false,
  run_id: null,
  rule_set_id: null,
  facets: { status: {}, type: {}, reason_code: {} },
}

export default function RuleFindingPanel({
  ruleSetId,
  canManage,
}: {
  ruleSetId: string
  canManage: boolean
}) {
  const [data, setData] = useState<RuleFindingListResponse>(EMPTY)
  const [loading, setLoading] = useState(false)
  const [saving, setSaving] = useState(false)
  const [selected, setSelected] = useState<string[]>([])
  const [filters, setFilters] = useState<Record<string, string>>({ status: 'open' })
  const activeFilters = () => Object.fromEntries(
    Object.entries(filters).filter(([, value]) => Boolean(value)),
  )

  const load = async () => {
    setLoading(true)
    try {
      const result = await ruleFindingsApi.list(ruleSetId, { ...activeFilters(), limit: 200 })
      setData(result)
      setSelected([])
    } catch (error) {
      message.error(`待处理问题加载失败：${getErrorMessage(error)}`)
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => {
    setData(EMPTY)
    setSelected([])
    void load()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ruleSetId, filters.status, filters.type, filters.reason_code])

  const options = (name: 'status' | 'type' | 'reason_code') =>
    Object.entries(data.facets?.[name] || {}).map(([value, count]) => ({
      value,
      label: `${value}（${count}）`,
    }))

  const selectedRows = useMemo(
    () => data.items.filter((item) => selected.includes(item.id)),
    [data.items, selected],
  )
  const sameReason = new Set(selectedRows.map((item) => item.reason_code)).size <= 1
  const actionable = selected.length > 0 && sameReason

  const bulkResolve = async (action: 'accept_auto_fix' | 'reject') => {
    if (!actionable) return
    setSaving(true)
    try {
      const result = await ruleFindingsApi.bulkResolve(ruleSetId, {
        finding_ids: selected,
        action,
        filters: activeFilters(),
      })
      message.success(`已批量处理 ${result.resolved} 条；结论将在下一次编译形成新版本`)
      await load()
    } catch (error) {
      message.error(`批量处理失败：${getErrorMessage(error)}`)
    } finally {
      setSaving(false)
    }
  }

  return (
    <Card
      data-testid="rule-finding-panel"
      title="当前规则集待处理问题"
      extra={<Button icon={<ReloadOutlined />} onClick={() => void load()}>刷新</Button>}
    >
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 12 }}
        message="模型已先行判断；未处理项不会阻塞可用子集发布"
        description="这里沿用规则现场，按状态、类型和原因筛选同类项后批量处理。无需填写额外理由，处理结果由下一次编译形成新版本。"
      />
      <Space wrap style={{ marginBottom: 12 }}>
        <Select
          aria-label="按状态筛选"
          allowClear
          style={{ width: 180 }}
          value={filters.status || undefined}
          placeholder="状态"
          options={options('status')}
          onChange={(value) => setFilters((old) => ({ ...old, status: value || '' }))}
        />
        <Select
          aria-label="按类型筛选"
          allowClear
          style={{ width: 220 }}
          value={filters.type || undefined}
          placeholder="问题类型"
          options={options('type')}
          onChange={(value) => setFilters((old) => ({ ...old, type: value || '' }))}
        />
        <Select
          aria-label="按原因筛选"
          allowClear
          style={{ width: 280 }}
          value={filters.reason_code || undefined}
          placeholder="原因"
          options={options('reason_code')}
          onChange={(value) => setFilters((old) => ({ ...old, reason_code: value || '' }))}
        />
        {canManage && (
          <>
            <Popconfirm
              title={`采纳选中 ${selected.length} 条的模型修复？`}
              disabled={!actionable}
              onConfirm={() => void bulkResolve('accept_auto_fix')}
            >
              <Button type="primary" icon={<CheckOutlined />} disabled={!actionable} loading={saving}>
                批量采纳（{selected.length}）
              </Button>
            </Popconfirm>
            <Popconfirm
              title={`将选中 ${selected.length} 条判为误报？`}
              disabled={!actionable}
              onConfirm={() => void bulkResolve('reject')}
            >
              <Button icon={<StopOutlined />} disabled={!actionable} loading={saving}>
                批量判为误报
              </Button>
            </Popconfirm>
          </>
        )}
      </Space>
      {!sameReason && selected.length > 1 && (
        <Alert type="warning" message="请先按原因筛成同类问题，再执行批量处置" style={{ marginBottom: 12 }} />
      )}
      <Table<RuleFindingItem>
        rowKey="id"
        loading={loading}
        size="small"
        pagination={false}
        dataSource={data.items}
        rowSelection={canManage ? { selectedRowKeys: selected, onChange: (keys) => setSelected(keys.map(String)) } : undefined}
        locale={{ emptyText: data.run_id ? '当前筛选条件下没有问题' : '当前规则集还没有编译记录' }}
        columns={[
          { title: '状态', dataIndex: 'status', width: 130, render: (value: string) => <Tag>{value}</Tag> },
          { title: '类型', dataIndex: 'type', width: 180 },
          { title: '原因', dataIndex: 'reason_code', width: 240, render: (value: string) => <Text code>{value}</Text> },
          { title: '对象', dataIndex: 'target_ref', ellipsis: true },
          { title: '影响', dataIndex: 'blocking', width: 100, render: (value: boolean) => value ? <Tag color="orange">默认禁用</Tag> : <Tag>提示</Tag> },
        ]}
      />
      {data.truncated && <Text type="secondary">当前仅显示前 200 条，请继续收窄筛选条件。</Text>}
    </Card>
  )
}
