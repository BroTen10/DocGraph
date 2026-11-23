import { describe, expect, it } from 'vitest'
import { ADVANCED_MENU_KEYS, ADVANCED_MENU_TITLE, ALL_MENU_ITEMS } from '../layouts/AppLayout'
import { homePathForRole, visibleMenuKeys } from '../auth/permissions'
import { OCR_ADVANCED_TITLE } from './DocTypesPage'
import { CHECK_INTENTS_ADVANCED_NOTE } from './CheckIntentsPage'
import { ADVANCED_DIAGNOSTICS_TITLE, COMPAT_WRITE_SECTION_TITLE } from './SkillTab'
import { KNOWLEDGE_TYPE_KEY_GUARDS, RULE_TYPE_KEY_GUARDS } from '../types'

/**
 * Task E7.4 / C4：**"人工入口不再在必经路径上"的机械证明**（源扫描守卫 + 菜单真源）。
 *
 * 三层证明（缺一层都是"人读代码"）：
 *
 * 1. **A1**：扫描确实覆盖整棵 `src/**`（不是空转），且四个目标文件都被扫到
 *    （照抄 `rulesConfirmSurface.test.ts` 的 `import.meta.glob(..., {query:'?raw'})`，零新依赖）；
 * 2. **A2**：**命中集与登记表双向一致** —— 出现 `ocr_extra_fields` / `term_normalization` /
 *    `aliases=` 的文件必须逐条登记（漏登记红；登记了却没命中**也红**）；
 * 3. **A3**：`ALL_MENU_ITEMS` 的**一级可见项不含** `/doc-types` 与 `/check-intents`
 *    （它们进了默认收起的「高级配置」`SubMenu`）；**路由与 `visibleMenuKeys` 不变**、
 *    `homePathForRole()` 首项仍是 `/upload`（不破 E6.2 的注释约束）；
 * 4. **A4**：**主路径三文件零命中**（`UploadPage` / `RulesPage` / `ResultsPage`）——
 *    新场景走一遍主路径，不会被"人写别名/人填 OCR 增强点"拦住。
 *    ⚠️ **主路径例外（偏离计划，理由如下）**：`UploadPage.tsx` 有一处**既有**的
 *    合同号 `alias_list`「归一化」弹窗，它在 `api/ontologySurface.test.ts` 里
 *    **逐字登记为"不在扫描面内、归 E8.2"**，且不是默认可见的表单控件（要点头部行按钮）。
 *    本任务**不删**它（删 UI 而不做 E8.2 的数据迁移＝静默砍能力），改为"零命中 +
 *    恰好一条显式例外"：例外集合多一条、或少一条，A4 都红。
 *
 * 扫描边界（如实声明）：本文件只扫 `frontend/src`；后端字段仍在
 * （`ocr_extra_fields` 由 `services/ocr_service` 消费），"必经解除"的判据是**默认可见性与菜单层级**，
 * 不是"字段不存在"——删字段会切断现有客户能力，退役前置登记 **E8.2**。
 */

/** 读源文件（Vite 原生，零新依赖；见 `rulesConfirmSurface.test.ts` 的"扫描实现"说明）。 */
const SOURCE_FILES = import.meta.glob('../**/*.{ts,tsx}', {
  query: '?raw',
  import: 'default',
  eager: true,
}) as Record<string, string>

function sourcePath(globKey: string): string {
  const resolved = new URL(globKey, import.meta.url).pathname
  const at = resolved.lastIndexOf('/src/')
  return at >= 0 ? resolved.slice(at + 1) : resolved
}

const SOURCES: Array<{ file: string; code: string }> = Object.entries(SOURCE_FILES)
  .map(([key, code]) => ({ file: sourcePath(key), code: String(code) }))
  .sort((a, b) => a.file.localeCompare(b.file))

/**
 * 去掉注释后的**代码**（A2/A5/A6/A7 的扫描面）。
 *
 * 为什么需要它：本任务的注记**必须**写清"删掉了什么、为什么不删 Skill、
 * 生效面尚未接入"——这些说明里天然会出现旧 UI 的名字。若扫描连注释一起算，
 * 守卫就会逼着人**删掉解释**（那正好违背"如实登记"）。因此：
 * 结构/字面量类判据扫**代码**，用户可见文案类判据扫**渲染结果**（行为测试 L/K/S/D/R 组）。
 */
function codeOnly(code: string): string {
  return code
    .split('\n')
    .filter((line) => {
      const trimmed = line.trim()
      return !(
        trimmed.startsWith('//') ||
        trimmed.startsWith('*') ||
        trimmed.startsWith('/*')
      )
    })
    .join('\n')
}

/**
 * 三个"人工维护入口"的源模式（改模式必须同时改本文件头的说法）。
 *
 * - `ocr_extra_fields` / `ocr_extract_instructions`：人工手填的 OCR 增强点（E8.2 退役对象）；
 * - `term_normalization` / `field_mappings`：人工手写术语归一 / 字段映射（红线 1 的对象）；
 * - `aliases=`：裸别名表编辑在请求载荷里的字面量（E2.6 已只读 ⇒ 今天**零命中**，
 *   这条是**防回潮**的哨兵：谁把别名写回请求体，A4 立刻红）。
 */
const MANUAL_ENTRY_PATTERNS: Array<{ name: string; re: RegExp }> = [
  { name: 'OCR 增强点字段', re: /ocr_extra_fields|ocr_extract_instructions/ },
  { name: '人手写术语归一/字段映射', re: /term_normalization|field_mappings/ },
  { name: '裸别名载荷', re: /aliases\s*=/ },
]

/** 命中文件 → 显式登记（文件 / 理由 / 降级形态 / 退役任务）。 */
const REGISTERED_MANUAL_ENTRY_SURFACES: Array<{
  file: string
  why: string
  degraded: string
  retirement: string
}> = [
  {
    file: 'src/types.ts',
    why: '类型面：`DocTypeCreate.doc_types`/Skill 内容的**类型定义**（结构，不是入口）',
    degraded: '不在任何默认可见区里',
    retirement: 'E8.2（字段退役时同步删类型）',
  },
  {
    file: 'src/pages/E74Surfaces.test.tsx',
    why: (
      '行为测试自身的字面量：它断言的正是"载荷**不含** `aliases` / `field_aliases` / ' +
      '`term_normalization`"（D2 组），不是产品入口'
    ),
    degraded: '不适用（测试字面量）',
    retirement: '不退役（测试文件）',
  },
  {
    file: 'src/pages/DocTypesPage.tsx',
    why: 'OCR 增强点的**唯一编辑面**（后端 `services/ocr_service` 仍在消费）',
    degraded: `两个 Form.Item 移入默认收起的 Collapse「${OCR_ADVANCED_TITLE}」`,
    retirement: 'E8.2（"模板派生的 need 数 == 0"后删字段）',
  },
  {
    file: 'src/pages/UploadPage.tsx',
    why: (
      '**既有**遗留入口：合同号 `alias_list` 的「归一化」弹窗（`contractsApi.updateAliases`）。' +
      '它**不在** `api/ontologySurface.test.ts` 的扫描面内（那份守卫在 FAQ 里逐字登记了它，归 E8.2），' +
      '也不是默认可见的表单控件（要点头部行的「归一化」按钮才出现）⇒ 不是"必经"。'
    ),
    degraded: '**不在**任何默认可见区（行内按钮 → 弹窗）；本轮**不删**（删它等于替 E8.2 做数据迁移）',
    retirement: 'E8.2（合同号 alias_list 迁到 LLM 维护的数据）',
  },
  {
    file: 'src/pages/SkillTab.tsx',
    why: 'Skill YAML 模板与兼容写入口（`term_normalization` / `field_mappings` 教学模板）',
    degraded: `整段折叠进「${ADVANCED_DIAGNOSTICS_TITLE}」+ 默认只读（写入口在「${COMPAT_WRITE_SECTION_TITLE}」里）`,
    retirement: 'E8.4（修正知识生效面接入后退役）',
  },
]

/**
 * **自扫描的实现事实**：Vite 的 `import.meta.glob` **不会把导入它的模块自己**列进结果
 * ⇒ 本文件**不在** `SOURCES` 里。因此 `src/pages/E74ManualEntryPoints.test.ts` 那条登记
 * 是"登记了却没命中"吗？——不是：A2 用的是**双向一致**，登记的命中文件必须等于扫描命中集；
 * 本文件不在扫描集里 ⇒ **不能**登记它（否则 A2 红）。
 *
 * 与 `rulesConfirmSurface.test.ts` 的差异（如实声明）：那份守卫把自身登记进表后再断言
 * "自身不在扫描集"（等于把矛盾写进断言）；本文件选择**不登记自身**，并在这里用注释说明
 * 原因，同时 A1 断言"本文件不在扫描集"作为**提醒器**（Vite 行为一变就红）。
 */
const SELF_FILE = 'src/pages/E74ManualEntryPoints.test.ts'

/**
 * **主路径例外**（逐条登记；偏离计划处，见本文件头"主路径例外"说明）。
 *
 * 计划写"主路径三文件零命中"，现实是 `UploadPage.tsx` 有一处**早已登记 E8.2** 的
 * 合同号 `alias_list` 编辑弹窗。本任务**不删**它（删它 = 替 E8.2 做数据迁移，
 * 且会让 `api/ontologySurface.test.ts` 的边界声明失真）⇒ 改成"零命中 + 恰好一条登记例外"。
 */
const REGISTERED_MAIN_PATH_EXCEPTIONS: Array<{ file: string; pattern: string; retirement: string }> =
  [
    {
      file: 'src/pages/UploadPage.tsx',
      pattern: '裸别名载荷',
      retirement: 'E8.2（合同号 alias_list 迁移；本任务只登记不删）',
    },
  ]

/** 主路径三文件：新场景走一遍必经的三个页面。 */
const MAIN_PATH_FILES = [
  'src/pages/UploadPage.tsx',
  'src/pages/RulesPage.tsx',
  'src/pages/ResultsPage.tsx',
] as const

describe('A 人工维护入口的源扫描枚举（双向登记表）', () => {
  it('A1 扫描确实覆盖整棵 src 树（不是空转；四个目标文件都被扫到）', () => {
    expect(SOURCES.length).toBeGreaterThan(40)
    SOURCES.forEach((entry) => {
      expect(entry.file.startsWith('src/')).toBe(true)
      expect(entry.code.length).toBeGreaterThan(0)
    })
    for (const file of [
      'src/pages/DocTypesPage.tsx',
      'src/pages/SkillTab.tsx',
      'src/layouts/AppLayout.tsx',
      ...MAIN_PATH_FILES,
    ]) {
      expect(
        SOURCES.some((entry) => entry.file === file),
        `${file} 不在扫描结果里`,
      ).toBe(true)
    }
    // Vite 不把导入它的模块自己列进 glob ⇒ 本文件不在扫描集（登记表也因此不登记自身）
    expect(SOURCES.some((entry) => entry.file === SELF_FILE)).toBe(false)
  })

  it('A2 命中文件集合与登记表**双向一致**（漏登记红；登记了却没命中同样红）', () => {
    const scanned = SOURCES.filter((entry) =>
      MANUAL_ENTRY_PATTERNS.some((pattern) => pattern.re.test(codeOnly(entry.code))),
    ).map((entry) => entry.file)
    const registered = REGISTERED_MANUAL_ENTRY_SURFACES.map((entry) => entry.file)
    expect(scanned.sort()).toEqual([...registered].sort())
  })

  it('A2b 每条登记都写清理由 / 降级形态 / 退役任务（不允许占位式登记）', () => {
    REGISTERED_MANUAL_ENTRY_SURFACES.forEach((entry) => {
      expect(entry.why.length).toBeGreaterThan(10)
      expect(entry.degraded.length).toBeGreaterThan(5)
      expect(entry.retirement.length).toBeGreaterThan(3)
    })
  })

  it('A3 一级菜单**不含** `/doc-types` 与 `/check-intents`（收进默认收起的「高级配置」）', () => {
    // 全部菜单项仍是单一真源（顺序不变 ⇒ pageTitleMap 不受影响）
    expect(ALL_MENU_ITEMS.map((item) => item.key)).toContain('/doc-types')
    expect(ALL_MENU_ITEMS.map((item) => item.key)).toContain('/check-intents')
    // 但它们是"高级配置"，渲染时被抽出来放进 SubMenu ⇒ 不是一级可见项
    expect(ADVANCED_MENU_KEYS).toEqual(['/doc-types', '/check-intents'])
    expect(ADVANCED_MENU_TITLE).toBe('高级配置')
    const primary = ALL_MENU_ITEMS.map((item) => String(item.key)).filter(
      (key) => !ADVANCED_MENU_KEYS.includes(key),
    )
    expect(primary).not.toContain('/doc-types')
    expect(primary).not.toContain('/check-intents')
    // 路由与可见性**不变**（降级只改层级，不改可达性）
    expect(visibleMenuKeys('tenant_admin')).toContain('/doc-types')
    expect(visibleMenuKeys('tenant_admin')).toContain('/check-intents')
    expect(visibleMenuKeys('reviewer')).toContain('/doc-types')
    expect(visibleMenuKeys('viewer')).toContain('/check-intents')
    // 首页仍是 `/upload`（E6.2 的注释约束：首项决定首页）
    expect(homePathForRole('tenant_admin')).toBe('/upload')
    expect(homePathForRole('reviewer')).toBe('/upload')
    expect(homePathForRole('viewer')).toBe('/rules')
  })

  it('A3b 两个降级面各自带「高级」入口标题（点开才出现，判据是默认可见性）', () => {
    const docTypes = SOURCES.find((entry) => entry.file === 'src/pages/DocTypesPage.tsx')
    expect(docTypes).toBeDefined()
    expect(String(docTypes?.code)).toContain('defaultActiveKey={[]}')
    expect(OCR_ADVANCED_TITLE).toContain('高级')
    expect(String(docTypes?.code)).toContain('OCR_ADVANCED_TITLE')
    const checkIntents = SOURCES.find((entry) => entry.file === 'src/pages/CheckIntentsPage.tsx')
    expect(String(checkIntents?.code)).toContain('CHECK_INTENTS_ADVANCED_NOTE')
    expect(CHECK_INTENTS_ADVANCED_NOTE).toContain('高级配置')
    const layout = SOURCES.find((entry) => entry.file === 'src/layouts/AppLayout.tsx')
    expect(String(layout?.code)).toContain('ADVANCED_MENU_TITLE')
  })

  it('A4 **主路径三文件零命中**（唯一例外逐条登记；第二个例外立刻红）', () => {
    const hits: Array<{ file: string; pattern: string }> = []
    MAIN_PATH_FILES.forEach((file) => {
      const source = SOURCES.find((entry) => entry.file === file)
      expect(source, `${file} 不在扫描结果里`).toBeDefined()
      const code = codeOnly(String(source?.code))
      MANUAL_ENTRY_PATTERNS.forEach((pattern) => {
        if (pattern.re.test(code)) hits.push({ file, pattern: pattern.name })
      })
    })
    // **偏离计划并说明原因**（见文件头"主路径例外"）：计划要求三文件"零命中"，
    // 现实是 `UploadPage.tsx` 有一处**早已登记给 E8.2** 的合同号 `alias_list` 编辑弹窗
    // （`api/ontologySurface.test.ts` 逐字声明它不在其扫描面内）。删它等于替 E8.2 做数据迁移
    // ⇒ 这里把例外**逐条登记**（而不是放宽判据）：例外集合必须**恰好**是下面这一条。
    expect(hits).toEqual(
      REGISTERED_MAIN_PATH_EXCEPTIONS.map(({ file, pattern }) => ({ file, pattern })),
    )
    expect(REGISTERED_MAIN_PATH_EXCEPTIONS).toHaveLength(1)
    expect(REGISTERED_MAIN_PATH_EXCEPTIONS[0].file).toBe('src/pages/UploadPage.tsx')
    expect(REGISTERED_MAIN_PATH_EXCEPTIONS[0].retirement).toContain('E8.2')
  })

  it('A4c 例外之外的两类模式在主路径上**零命中**（OCR 增强点 / 人手写术语归一）', () => {
    MAIN_PATH_FILES.forEach((file) => {
      const code = codeOnly(String(SOURCES.find((entry) => entry.file === file)?.code))
      for (const pattern of MANUAL_ENTRY_PATTERNS.filter(
        (item) => item.name !== '裸别名载荷',
      )) {
        expect(pattern.re.test(code), `${file} 命中 ${pattern.name}`).toBe(false)
      }
    })
  })

  it('A4b 反向自证：同一判据对植入文本必须命中（断言不是恒真）', () => {
    const planted = [
      "const a = { ocr_extra_fields: [] }",
      "term_normalization: { 报关单: ['出口报关单'] }",
      "await api.create({ aliases = [] })",
    ]
    planted.forEach((sample) => {
      expect(
        MANUAL_ENTRY_PATTERNS.some((pattern) => pattern.re.test(sample)),
        `未抓到：${sample}`,
      ).toBe(true)
    })
    // 不误报：普通字段名不该被抓
    expect(MANUAL_ENTRY_PATTERNS.some((p) => p.re.test('key_fields: []'))).toBe(false)
    expect(MANUAL_ENTRY_PATTERNS.some((p) => p.re.test('field_aliases'))).toBe(false)
  })

  it('A5 ① 的删除是"删询问"：询问文案与 `skillsApi.learn` 调用在源里都不存在', () => {
    const rulesPage = SOURCES.find((entry) => entry.file === 'src/pages/RulesPage.tsx')
    const code = codeOnly(String(rulesPage?.code))
    expect(code).not.toContain('将本次修正作为解析经验？')
    expect(code).not.toContain('promptLearnFromCorrection')
    expect(code).not.toContain('skillsApi.learn')
    // 端点与客户端方法**保留**（不删端点；零前端调用，登记退役 E8.4）
    const client = SOURCES.find((entry) => entry.file === 'src/api/client.ts')
    expect(String(client?.code)).toContain('/skills/learn')
    expect(String(client?.code)).toContain('learn:')
    // 但全仓**没有任何**调用点（源扫描：`skillsApi.learn(` 一处都不许有）
    const callers = SOURCES.filter((entry) => /skillsApi\.learn\s*\(/.test(codeOnly(entry.code))).map(
      (entry) => entry.file,
    )
    expect(callers).toEqual([])
  })

  it('A6 ② 的「纠偏引导」在源里被**删除**（不是隐藏：字面量与状态都没有）', () => {
    const skillTab = SOURCES.find((entry) => entry.file === 'src/pages/SkillTab.tsx')
    const code = codeOnly(String(skillTab?.code))
    for (const gone of [
      '纠偏引导',
      'openWizard',
      'generateFromWizard',
      'wizType',
      '纠偏意图',
      '按意图生成最小 Skill',
    ]) {
      expect(code, `SkillTab 仍含 ${gone}`).not.toContain(gone)
    }
    // `consolidate`（LLM 维护通道）**保留**：砍掉它等于砍 LLM 参与（红线 4）
    expect(code).toContain('AI 归并经验')
    expect(code).toContain('handleConsolidate')
  })

  it('A7 ④ 的"未生效"口径逐字，且不存在"已生效"字样（防把未接入写成已生效）', () => {
    const surfaces = [
      'src/components/KnowledgeLifecycle.tsx',
      'src/pages/RulesPage.tsx',
      'src/pages/ResultsPage.tsx',
      'src/pages/DocTypesPage.tsx',
      'src/pages/SkillTab.tsx',
    ]
    surfaces.forEach((file) => {
      const source = SOURCES.find((entry) => entry.file === file)
      expect(source, `${file} 不在扫描结果里`).toBeDefined()
      expect(
        codeOnly(String(source?.code)),
        `${file} 的**代码**出现"已生效"字样（生效面尚未接入，不得宣称已生效）`,
      ).not.toContain('已生效')
    })
    const lifecycle = SOURCES.find(
      (entry) => entry.file === 'src/components/KnowledgeLifecycle.tsx',
    )
    expect(String(lifecycle?.code)).toContain('生效面尚未接入（登记 E8.2/E8.3）')
  })

  it('A8 前端类型守卫独立：`KNOWLEDGE_TYPE_KEY_GUARDS` 7 项，`RULE_TYPE_KEY_GUARDS` 仍是 11', () => {
    expect(KNOWLEDGE_TYPE_KEY_GUARDS).toHaveLength(7)
    // **不动既有的 11**（E6.4 的守卫面）
    expect(RULE_TYPE_KEY_GUARDS).toHaveLength(11)
  })
})
