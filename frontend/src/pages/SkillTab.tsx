import { useState, useEffect } from 'react'
import { load as yamlLoad } from 'js-yaml'
import {
  Table, Tag, Button, Modal, Form, Input, Space, message, Typography, Tooltip,
  Popconfirm, Switch, Alert, Collapse,
} from 'antd'
import { PlusOutlined, EditOutlined, DeleteOutlined, ReloadOutlined, WarningOutlined, ThunderboltOutlined } from '@ant-design/icons'
import { skillsApi, getErrorDetail, getErrorMessage } from '../api/client'
import { PendingKnowledgeApprovals } from '../components/KnowledgeLifecycle'
import type { RuleParseSkill, RuleParseSkillCreate, RuleParseSkillUpdate } from '../types'

const { Text } = Typography
const { TextArea } = Input

/** Task E7.4 ②：折叠区标题 —— "高级诊断"（默认收起 ⇒ Skill 不再是新场景必经流程）。 */
export const ADVANCED_DIAGNOSTICS_TITLE = '高级诊断：解析 Skill（兼容入口）'

/** 兼容写入口分区的标题（登记退役 **E8.4**；默认关闭）。 */
export const COMPAT_WRITE_SECTION_TITLE = '兼容写入口（人工编辑 Skill；登记退役 E8.4）'

/** "待批准知识"区标题（与 ④ 同一个面；不新增第五个页面）。 */
export const PENDING_KNOWLEDGE_TITLE = '待批准知识（高风险修正需人工批准）'

/**
 * Task E7.4（②）：**Skill 管理降级为「高级诊断」入口**。
 *
 * 为什么**不删**（Lead Q3 裁决）：Skill 的 `field_mappings` / `term_normalization` /
 * `prompt_instructions` 是**今天唯一真正注入解析提示词的纠偏面**
 * （`rule_import_service` 渲染时消费），而 E7.1–E7.3 的修正知识**生效面尚未接入**
 * ⇒ 删掉 Skill 会造成"修正无处生效"。
 *
 * 降级形态（三条）：
 *
 * 1. **整段折叠**进 `<Collapse>`「高级诊断」（默认收起 ⇒ 不再是必经流程）；
 * 2. **默认只读**：人工写入口（新建 / 编辑 / 删除 / 启停）收进
 *    {@link COMPAT_WRITE_SECTION_TITLE} 分区，需显式开启 ⇒ **登记退役 E8.4**；
 * 3. **删除「纠偏引导」**（向导式生成别名/映射表 ⇒ 人手维护别名表，撞红线 1/3）；
 *    `AI 归并经验`（`skillsApi.consolidate`）**保留**并留在默认面：它是 LLM 维护通道，
 *    砍掉它等于砍 LLM 在规则理解上的参与（红线 4）。
 */
interface Props {
  ruleSetId: string
  readOnly?: boolean
}

/** 新建 Skill 的 YAML 模板（YAML 支持注释，直接在模板里教用户写法） */
const YAML_TEMPLATE = `# ===== 通用贸易文档审查规则解析 Skill =====
# 覆盖场景：出口（代理/自营/退税/不退税）、进口、转口、内贸
# 四维检查项：齐套性 / 基础判断 / 信息准确性 / 时间逻辑
# ============================================
# 只需保留你要用的段落，其余可整段删除。

# 1) 解析指令：逐条注入大模型提示词
prompt_instructions:
  # 文件类型（根据实际业务增删）
  - 文件类型从以下枚举选择：报关单、委托出口确认单、代理协议、采购合同、销售合同、商业发票、装箱单、提单（海运提单/空运提单）、原产地证、保险单、报关委托书、产品清单、出入仓单、派车单、运输单据（运输合同/运单）、水单（收汇/付汇水单）、形式发票、信用证、质检单、重量单、报关单草稿
  - 检查项从以下枚举选择：齐套性、基础判断、信息准确性、时间逻辑
  # 齐套性：文件是否齐全
  - 齐套性规则聚焦：关键单据是否齐全、是否缺失、是否有替代文件
  - 条件齐套用 condition 标记：仅当某场景或系统选项开启时才必备
  # 基础判断：用印、签章、关联
  - 基础判断聚焦：用印一致性（印章匹配）、签章完整性、企业与单据关联关系
  - 一致类规则（应一致/应匹配）拆为 operator== 断言
  # 信息准确性：金额/数量/产品信息
  - 信息准确性聚焦：金额比对、数量比对、产品信息（名称/型号/HS编码）一致性
  - 金额比对用 operator: ≤ / == / ≠，显式写出比较方向
  - 数量比对同样处理：出口数量不可大于委托数量 对应 operator: ≤
  # 时间逻辑：日期先后
  - 时间逻辑聚焦：日期先后关系、有效期覆盖、合同期限
  - 时间链规则需按时间先后顺序输出，标注 pairwise
  # 通用规则
  - 每条规则只含一个断言。若原文含多条规则，分别拆为独立条目输出
  - 比较方向必须显式输出 operator 字段（可选值：==/≤/≥/≠/覆盖/加总≤）
  - 规则若明确写 待人工确认 交人工判定 等词，severity 设为 warning
  - 若规则含例外条款（如 税款除外 另有约定除外），保留为 exception 字段
  - 若原文缺失比较阈值或参考对象，标记缺陷类型 incomplete_condition

# 2) 字段值映射：{字段名: {原值: 目标值}}
field_mappings:
  check_category:
    齐套: 齐套性
    基础: 基础判断
    信息: 信息准确性
    时间: 时间逻辑
    必备性: 齐套性
  severity:
    人工确认: warning
    人工判定: warning
    人工核实: warning

# 3) 默认值：容差与优先级
defaults:
  tolerance:
    amount_percent: 0
    weight_kg: 0
  priority:
    齐套性: 10
    基础判断: 20
    信息准确性: 30
    时间逻辑: 40

# 4) 结果校验规则
validations:
  - field: defaults.tolerance.amount_percent
    rule: 值必须在 0-100 之间
    severity: error
    message: 金额容差超出 0-100 范围
  - field: defaults.tolerance.weight_kg
    rule: 值必须 >= 0
    severity: error

# 5) 文本预处理（正则替换，解析前执行）
text_preprocessing:
  - type: regex
    pattern: 我我司
    replacement: 我司
  - type: regex
    pattern: (\.\.+|…+)
    replacement: …
  - type: regex
    pattern: \\b\\d+\\)(?!\\s*[\\u4e00-\\u9fff])
    replacement: ""
  - type: regex
    pattern: \s{3,}
    replacement: " "

# 6) 术语归一：{标准词: [别名列表]}
# 注意：短词会被朴素替换污染，只放安全长词条
term_normalization:
  委托出口确认单:
    - 委托出口代理订单
    - 委托确认单
  报关单:
    - 出口报关单
    - 进口报关单
  代理协议:
    - 代理合同
    - 委托代理协议
  运输单据:
    - 运输合同
    - 运单
  出入仓单:
    - 入库单
    - 出库单
    - 入仓单
    - 出仓单
  商业发票:
    - 形式发票
  产品清单:
    - 产品明细
    - 规格明细

# 7) 领域上下文：词汇表与常见模式
domain_context:
  glossary:
    齐套性: 检查规定过程文件是否齐全、完备
    基础判断: 检查文件的印章、签章、企业关联等基础信息
    信息准确性: 检查金额、数量、产品信息等数据准确性
    时间逻辑: 检查日期、期限等时间关系的合理性
    N9B系统: 贸易业务管理系统，存储合同、订单、出入仓等信息
    HS编码: 海关编码，用于商品归类
    回签: 合同双方签字盖章确认
    大合同: 框架性采购/销售合同，分批执行
    虚仓: 不在实体仓库中转存储的业务场景
    备案印章: 在合同中备案的额外可用印章
  common_patterns:
    - 金额比对类规则通常涉及报关单金额 vs 委托单金额
    - 数量比对类规则通常涉及报关单数量 vs 委托单数量
    - 日期链：签订日期 < 报关日期 < 提单日期 < 装运日期 < 发/收货日期
    - 产品信息：产品名称/规格型号/HS编码在多单据间一致
    - 大合同与分批单：分批金额之和不可超过大合同总额
`

export default function SkillTab({ ruleSetId, readOnly = false }: Props) {
  const [skills, setSkills] = useState<RuleParseSkill[]>([])
  const [loading, setLoading] = useState(false)
  const [consolidating, setConsolidating] = useState(false)
  const [modalOpen, setModalOpen] = useState(false)
  const [editing, setEditing] = useState<RuleParseSkill | null>(null)
  const [saving, setSaving] = useState(false)
  const [name, setName] = useState('')
  const [description, setDescription] = useState('')
  const [yamlText, setYamlText] = useState('')
  const [yamlError, setYamlError] = useState('')
  // Task E7.4 ②：**默认只读**。兼容写入口（新建/编辑/删除/启停）要显式开启
  // （登记退役 **E8.4**：等修正知识的生效面接入后，这条人工写通道随之退役）。
  const [compatWrites, setCompatWrites] = useState(false)
  //: 默认只读 = 无管理权限 **或** 未开启兼容写入口。
  const readOnlyView = readOnly || !compatWrites

  /** LLM 归并经验指令与人工修正账本（指令由模型维护，人只做修正） */
  const handleConsolidate = async () => {
    if (!ruleSetId) return
    setConsolidating(true)
    try {
      const resp = await skillsApi.consolidate(ruleSetId)
      message.success(
        `已归并「${resp.skill.name}」：${resp.summary.before} 条 → ${resp.summary.after} 条` +
          (resp.summary.note ? `（${resp.summary.note}）` : ''),
      )
      await load()
    } catch (e) {
      message.error('归并失败: ' + getErrorMessage(e))
    } finally {
      setConsolidating(false)
    }
  }

  const load = async () => {
    if (!ruleSetId) return
    setLoading(true)
    try {
      const data = await skillsApi.list(ruleSetId)
      setSkills(data)
    } catch (e) {
      message.error('加载 Skill 失败: ' + getErrorMessage(e))
    } finally {
      setLoading(false)
    }
  }

  useEffect(() => { load() }, [ruleSetId])

  const openCreate = () => {
    setEditing(null)
    setName('')
    setDescription('')
    setYamlText(YAML_TEMPLATE)
    setYamlError('')
    setModalOpen(true)
  }

  const openEdit = (skill: RuleParseSkill) => {
    setEditing(skill)
    setName(skill.name)
    setDescription(skill.description || '')
    setYamlText(skill.content_yaml || '')
    setYamlError('')
    setModalOpen(true)
  }

  const handleSave = async () => {
    const trimmedName = name.trim()
    if (!trimmedName) {
      message.warning('请填写 Skill 名称')
      return
    }
    // 批次 5-4：前端 YAML 预校验，语法错误直接拦截，避免后端往返
    if (!yamlText.trim()) {
      setYamlError('Skill 内容不能为空')
      return
    }
    try {
      yamlLoad(yamlText)
    } catch (yamlErr) {
      const msg = yamlErr instanceof Error ? yamlErr.message.replace(/^YAMLException:\s*/, '') : String(yamlErr)
      setYamlError(`YAML 语法错误：${msg}`)
      message.error('YAML 语法错误，请修正后保存')
      return
    }
    setYamlError('')
    setSaving(true)
    try {
      if (editing) {
        const payload: RuleParseSkillUpdate = { content_yaml: yamlText }
        // 编辑内置产生副本时也带上名称/描述；编辑自定义时仅在有变化时提交
        if (trimmedName !== editing.name) payload.name = trimmedName
        if (description !== (editing.description || '')) payload.description = description
        const saved = await skillsApi.update(ruleSetId, editing.id, payload)
        message.success(
          editing.is_builtin
            ? `已保存为自定义副本「${saved.name}」（内置默认未改动）`
            : `Skill 已更新（v${saved.version}）`
        )
      } else {
        const payload: RuleParseSkillCreate = {
          name: trimmedName,
          description,
          content_yaml: yamlText,
        }
        const saved = await skillsApi.create(ruleSetId, payload)
        message.success(`Skill「${saved.name}」已创建`)
      }
      setModalOpen(false)
      await load()
    } catch (e) {
      const detail = getErrorDetail(e)
      if (typeof detail === 'string' && detail.includes('YAML')) {
        setYamlError(detail)
      } else {
        message.error('保存失败: ' + getErrorMessage(e))
      }
    } finally {
      setSaving(false)
    }
  }

  const handleDelete = async (skill: RuleParseSkill) => {
    try {
      await skillsApi.delete(ruleSetId, skill.id)
      message.success('已删除')
      await load()
    } catch (e) {
      message.error('删除失败: ' + getErrorMessage(e))
    }
  }

  const handleToggleEnabled = async (skill: RuleParseSkill, enabled: boolean) => {
    try {
      await skillsApi.update(ruleSetId, skill.id, { enabled })
      message.success(`「${skill.name}」已${enabled ? '启用' : '停用'}`)
      await load()
    } catch (e) {
      message.error('更新失败: ' + getErrorMessage(e))
    }
  }

  const columns = [
    {
      title: '名称', dataIndex: 'name', key: 'name', width: 200,
      render: (v: string, row: RuleParseSkill) => (
        <Space size={4}>
          <Text strong={!row.is_builtin}>{v}</Text>
          {row.parent_id && <Tooltip title="由编辑内置默认产生的副本"><Tag color="purple" style={{ fontSize: 11 }}>副本</Tag></Tooltip>}
        </Space>
      ),
    },
    {
      title: '来源', key: 'type', width: 150,
      render: (_: unknown, row: RuleParseSkill) => (
        <Space size={4} wrap>
          {row.is_builtin ? <Tag color="blue">内置</Tag> : <Tag>自定义</Tag>}
          {row.scenario
            ? <Tooltip title={`仅当规则集/导入文件声明场景为 ${row.scenario} 时生效`}><Tag color="geekblue" style={{ fontSize: 11 }}>场景：{row.scenario}</Tag></Tooltip>
            : (row.is_builtin
                ? <Tooltip title="通用解析契约：所有业务场景都生效"><Tag style={{ fontSize: 11 }}>通用</Tag></Tooltip>
                : null)}
        </Space>
      ),
    },
    {
      title: '启用', key: 'enabled', width: 70,
      render: (_: unknown, row: RuleParseSkill) => (
        readOnlyView ? (
          <Tag color={row.enabled ? 'green' : 'default'}>{row.enabled ? '已启用' : '已停用'}</Tag>
        ) : (
          <Tooltip title={row.is_builtin ? '修改内置 Skill 将在当前规则集创建副本' : undefined}>
            <Switch size="small" checked={row.enabled} onChange={(v) => handleToggleEnabled(row, v)} />
          </Tooltip>
        )
      ),
    },
    {
      title: '版本', dataIndex: 'version', key: 'version', width: 60,
      render: (v: number) => <Tag style={{ fontSize: 11 }}>v{v}</Tag>,
    },
    {
      title: '描述', dataIndex: 'description', key: 'description', ellipsis: true,
      render: (v: string | null) => v || <Text type="secondary">-</Text>,
    },
    {
      title: '能力概况', key: 'summary', width: 220,
      render: (_: unknown, row: RuleParseSkill) => {
        const c = row.content || ({} as RuleParseSkill['content'])
        const tags: string[] = []
        if ((c.prompt_instructions || []).length) tags.push(`指令×${c.prompt_instructions.length}`)
        if (Object.keys(c.field_mappings || {}).length) tags.push('映射')
        if (Object.keys(c.defaults || {}).length) tags.push('默认值')
        if ((c.validations || []).length) tags.push(`校验×${c.validations.length}`)
        if ((c.text_preprocessing || []).length) tags.push(`预处理×${c.text_preprocessing.length}`)
        if (Object.keys(c.term_normalization || {}).length) tags.push('术语归一')
        if (Object.keys(c.domain_context?.glossary || {}).length || (c.domain_context?.common_patterns || []).length) tags.push('领域')
        return tags.length ? <Space size={4} wrap>{tags.map((t) => <Tag key={t} style={{ fontSize: 11 }}>{t}</Tag>)}</Space> : <Text type="secondary">空</Text>
      },
    },
    {
      title: '操作', key: 'action', width: 110,
      render: (_: unknown, row: RuleParseSkill) => (
        readOnlyView ? <Text type="secondary">只读</Text> : (
          <Space>
            <Tooltip title={row.is_builtin ? '编辑（保存为自定义副本）' : '编辑'}>
              <Button size="small" icon={<EditOutlined />} onClick={() => openEdit(row)} />
            </Tooltip>
            {!row.is_builtin && (
              <Popconfirm title="确定删除此 Skill？" onConfirm={() => handleDelete(row)}>
                <Button size="small" danger icon={<DeleteOutlined />} />
              </Popconfirm>
            )}
          </Space>
        )
      ),
    },
  ]

  return (
    <div>
      <Collapse
        defaultActiveKey={[]}
        items={[
          {
            key: 'diagnostics',
            label: ADVANCED_DIAGNOSTICS_TITLE,
            children: (
              <div>
                <Space>
                  {!readOnly && (
                    <Tooltip title="由大模型把累积的经验指令与人工修正账本归并成一份稳定清单（替代人工整理；失败时经验保持原样）">
                      <Button icon={<ThunderboltOutlined />} loading={consolidating} onClick={handleConsolidate}>
                        AI 归并经验
                      </Button>
                    </Tooltip>
                  )}
                  <Button icon={<ReloadOutlined />} onClick={load}>刷新</Button>
                </Space>
                <Alert
                  type="warning"
                  showIcon
                  style={{ marginTop: 8 }}
                  message={COMPAT_WRITE_SECTION_TITLE}
                  description={
                    <span style={{ fontSize: 12 }}>
                      人工写 Skill（新建 / 编辑 / 删除 / 启停）是**兼容入口**，默认关闭，
                      登记退役 <Text code>E8.4</Text>：等修正知识的生效面接入后随之退役。
                      在此之前它仍是**今天唯一真正注入解析提示词**的纠偏面，因此**不删**。
                    </span>
                  }
                  action={
                    !readOnly && (
                      <Switch
                        size="small"
                        checked={compatWrites}
                        onChange={setCompatWrites}
                        aria-label={COMPAT_WRITE_SECTION_TITLE}
                      />
                    )
                  }
                />
                {!readOnlyView && (
                  <Space style={{ marginTop: 8 }}>
                    <Button type="primary" icon={<PlusOutlined />} onClick={openCreate}>新建 Skill</Button>
                  </Space>
                )}
                <Alert
                  type="info"
                  showIcon
                  style={{ marginTop: 8 }}
                  message={
                    <span>
                      Skill 用 <Text code>YAML</Text> 描述，控制大模型解析规则的过程；导入规则时自动应用已启用的 Skill。
                      启用/停用不产生新版本；仅内容修改会使版本 +1。
                      <br />
                      <Text strong>规则保存后不再询问"写入 Skill"</Text>：同一次修正已由后端
                      **自动记账**（<Text code>correction_events</Text> 追加一行）并在导入规则时
                      **自动回灌**（<Text code>corrections_digest</Text>）⇒ 这里只是高级诊断入口。
                    </span>
                  }
                />

                <Table
                  dataSource={skills}
                  columns={columns}
                  rowKey="id"
                  size="small"
                  pagination={false}
                  loading={loading}
                />
              </div>
            ),
          },
          {
            key: 'pending',
            label: PENDING_KNOWLEDGE_TITLE,
            children: <PendingKnowledgeApprovals onChanged={load} />,
          },
        ]}
      />

      <Modal
        title={editing ? `编辑 Skill：${editing.name}${editing.is_builtin ? '（保存为自定义副本）' : ''}` : '新建 Skill'}
        open={modalOpen}
        onOk={handleSave}
        onCancel={() => setModalOpen(false)}
        width={860}
        confirmLoading={saving}
        okText="保存"
      >
        {editing?.is_builtin && (
          <Alert
            type="warning"
            showIcon
            icon={<WarningOutlined />}
            style={{ marginBottom: 12 }}
            message="编辑内置默认 Skill 将在当前规则集下创建自定义副本，原始内置不受影响。如只想停用内置，请直接用列表中的开关。"
          />
        )}
        <Form layout="vertical">
          <Space style={{ width: '100%' }} align="start" size={16}>
            <Form.Item label="名称" required style={{ width: 320 }}>
              <Input
                value={name}
                onChange={(e) => setName(e.target.value)}
                placeholder="如：贸易合同校验解析 Skill"
                maxLength={100}
              />
            </Form.Item>
            <Form.Item label="描述" style={{ width: 460 }}>
              <Input
                value={description}
                onChange={(e) => setDescription(e.target.value)}
                placeholder="Skill 用途说明（可选）"
              />
            </Form.Item>
          </Space>
          <Form.Item
            label={
              <Space>
                <span>Skill 内容（YAML，支持 # 注释）</span>
              </Space>
            }
            validateStatus={yamlError ? 'error' : undefined}
            help={yamlError || undefined}
          >
            <TextArea
              rows={22}
              value={yamlText}
              onChange={(e) => { setYamlText(e.target.value); setYamlError('') }}
              placeholder="输入 YAML 格式的 Skill 内容..."
              style={{ fontFamily: 'Consolas, Monaco, monospace', fontSize: 12 }}
              spellCheck={false}
            />
          </Form.Item>
        </Form>
      </Modal>
    </div>
  )
}
