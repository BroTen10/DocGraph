import { describe, expect, it } from 'vitest'
import { EXECUTION_REFUSAL_CODES } from '../components/RuleConfirmationAxes'
import {
  RULE_DEFECT_SUMMARY_KEYS,
  RULE_KEYS,
  RULE_MUTATION_KEYS,
  RULE_WOULD_REFUSE_KEYS,
} from '../types'

/**
 * Task E6.4 / C3：**"V2 页面不再调用旧批量确认"的机械证明**（源扫描守卫）。
 *
 * 这句话不能靠人读代码，也不能只靠组件测试（组件测试只覆盖"当前渲染路径"）。
 * 本文件用**源扫描**把整棵 `src/**` 树枚举一遍：
 *
 * 1. 找出所有出现 `confirmBatch`（API 函数名）或请求路径字面量 `/rules/confirm`
 *    （**单引号 / 双引号 / 模板串三种写法都算**，见 `CONFIRM_PATTERNS`）的文件；
 * 2. **每个命中文件都必须显式登记**（文件 + 理由 + 退役任务），登记表与扫描结果**双向一致**
 *    （漏登记 ⇒ 红；登记了却没有命中 ⇒ 也红）；
 * 3. V2 面（`ExceptionInboxPage.tsx`、`RuleConfirmationAxes.tsx`）**零命中**；
 * 4. 同一文件顺带守住 E6.4 的**口径回潮**：`utils/defects.ts` 顶部不得再宣称
 *    "确认即视为认可全部缺陷"（见 §D）。
 *
 * ── 扫描实现（**偏离计划并说明原因**）──────────────────────────────────────
 * 计划写的是 `node:fs` + 正则。现实：本仓 `frontend` **没有装 `@types/node`**，
 * 而本轮禁止新增依赖 / 改 `package.json` ⇒ `import ... from 'node:fs'` 会让 `tsc -b` 直接失败。
 * 降级方案 = Vite 原生的 `import.meta.glob(..., { query: '?raw' })`：**零新依赖**、
 * 同一份真实文件内容、同样用正则断言，且 jsdom 下可用（`vite/client` 类型已在
 * `src/vite-env.d.ts` 里全局引用）。机械强度不变，只换了取字节的手段。
 *
 * ── 扫描边界（如实声明）──────────────────────────────────────────────────
 * 本文件只扫 `frontend/src`。后端仍保留该端点（`deprecated=True` + Sunset 头），
 * 退役任务登记 **E6.5**；`off` / `shadow` 档旧入口仍可用是 Q11 的**有意裁决**，
 * 因此 `RulesPage.tsx` 的命中是"按档位分派"而非遗漏，其 live 档不渲染由
 * `RulesPage.axes.test.tsx` 的 G1/G2（行为断言：不渲染 + 零调用）负责。
 */

/** 读源文件（Vite 原生，零新依赖；见文件头"扫描实现"）。 */
const SOURCE_FILES = import.meta.glob('../**/*.{ts,tsx}', {
  query: '?raw',
  import: 'default',
  eager: true,
}) as Record<string, string>

/**
 * `import.meta.glob` 的键是**相对当前文件目录**的（同目录为 `./x.ts`，其余为 `../x.ts`）
 * ⇒ 统一解析成 `src/...`（`new URL` 对两种形状都成立，不靠字符串前缀猜）。
 */
function sourcePath(globKey: string): string {
  const resolved = new URL(globKey, import.meta.url).pathname
  const at = resolved.lastIndexOf('/src/')
  return at >= 0 ? resolved.slice(at + 1) : resolved
}

const SOURCES: Array<{ file: string; code: string }> = Object.entries(SOURCE_FILES)
  .map(([key, code]) => ({ file: sourcePath(key), code: String(code) }))
  .sort((a, b) => a.file.localeCompare(b.file))

/**
 * 两个固定的扫描模式（改模式必须同时改本文件头部的说法）。
 *
 * 请求路径用**字符类**同时覆盖单引号 / 双引号 / 模板串：
 * 只认单引号时，`http.post("/rules/confirm")` 能整条绕过（E6.4 复审植入反证）。
 */
const CONFIRM_PATTERNS: Array<{ name: string; re: RegExp }> = [
  { name: '客户端函数名', re: /confirmBatch/ },
  { name: '请求路径（任意引号）', re: /['"`]\/rules\/confirm['"`]/ },
]

/** 命中旧批量确认面的文件 → 显式登记（文件 / 理由 / 退役任务）。 */
const REGISTERED_LEGACY_CONFIRM_SURFACES: Array<{
  file: string
  why: string
  retirement: string
}> = [
  {
    file: 'src/api/client.ts',
    why: '旧端点定义本体：JSDoc 已标 @deprecated 并指向 acceptContent/setExecution；请求路径字面量只允许出现在这里',
    retirement: 'E6.5（后端 Sunset = Wed, 31 Dec 2026 23:59:59 GMT，随后端一起拆）',
  },
  {
    file: 'src/pages/RulesPage.tsx',
    why: "Q11 裁决：off/shadow 档旧入口仍可用（写行为与旧版逐字节一致）；live 档不渲染该按钮、handler 也先挡一层（不发明新写路径）",
    retirement: 'E6.5（等 off/shadow 档也退役时删掉该分支）',
  },
  {
    file: 'src/pages/RulesPage.axes.test.tsx',
    why: '档位分派测试自身的字面量：它断言的正是"live 档零调用 confirmBatch"（不是产品行为）',
    retirement: '不退役（测试文件）',
  },
]

/**
 * **自扫描的实现事实（实测，已由 A1 钉住）**：Vite 的 `import.meta.glob` **不会把导入它的
 * 模块自己**列进结果（本文件不在 `SOURCES` 里）⇒ 本文件里出现的模式字面量不会造成自命中，
 * 登记表也不需要"守卫自身"这一条。一旦 Vite 改成把自身也列进来，A1 会立刻变红，
 * 提醒把本文件按"测试自身的字面量"登记进登记表。
 */
const SELF_FILE = 'src/pages/rulesConfirmSurface.test.ts'

/** V2 面：这两个文件里**一个命中都不允许有**。 */
const V2_SURFACES = [
  'src/pages/ExceptionInboxPage.tsx',
  'src/components/RuleConfirmationAxes.tsx',
] as const

describe('A 旧批量确认面的源扫描枚举（双向登记表）', () => {
  it('A1 扫描确实覆盖整棵 src 树（不是空转；并钉住"自扫描"的实现事实）', () => {
    expect(SOURCES.length).toBeGreaterThan(40)
    SOURCES.forEach((entry) => {
      expect(entry.file.startsWith('src/')).toBe(true)
      expect(entry.code.length).toBeGreaterThan(0)
    })
    // 关键面被真的扫到（否则下面的"零命中"可能是文件名写错了）
    V2_SURFACES.forEach((file) => {
      expect(SOURCES.some((entry) => entry.file === file)).toBe(true)
    })
    expect(SOURCES.some((entry) => entry.file === 'src/api/client.ts')).toBe(true)
    // Vite 不把导入它的模块自己列进 glob ⇒ 自扫描不会命中本文件（见 SELF_FILE 处的说明）。
    // 这一条是**提醒器**：Vite 行为一变就红，逼迫把本文件登记进登记表。
    expect(SOURCES.some((entry) => entry.file === SELF_FILE)).toBe(false)
  })

  it('A2 命中文件集合与登记表**双向一致**（漏登记红；登记了却没命中同样红）', () => {
    const scanned = SOURCES.filter((entry) =>
      CONFIRM_PATTERNS.some((pattern) => pattern.re.test(entry.code)),
    ).map((entry) => entry.file)
    const registered = REGISTERED_LEGACY_CONFIRM_SURFACES.map((entry) => entry.file)

    expect(scanned.sort()).toEqual([...registered].sort())
  })

  it('A3 每条登记都必须写清理由与退役任务（不允许"占位式登记"）', () => {
    REGISTERED_LEGACY_CONFIRM_SURFACES.forEach((entry) => {
      expect(entry.why.length).toBeGreaterThan(20)
      expect(entry.retirement.length).toBeGreaterThan(3)
    })
    // 退役任务必须指向一个真实存在的后续任务号（不是"以后再说"）
    expect(
      REGISTERED_LEGACY_CONFIRM_SURFACES.filter((entry) => entry.retirement.includes('E6.5')).length,
    ).toBe(2)
  })

  it('A4 V2 面（收件箱 / 四轴面板）**零命中**：不调用 confirmBatch、不拼 /rules/confirm', () => {
    V2_SURFACES.forEach((file) => {
      const source = SOURCES.find((entry) => entry.file === file)
      expect(source, `${file} 不在扫描结果里`).toBeDefined()
      CONFIRM_PATTERNS.forEach((pattern) => {
        expect(
          pattern.re.test(String(source?.code)),
          `${file} 命中旧批量确认模式 ${pattern.name}`,
        ).toBe(false)
      })
    })
  })

  it('A5 请求路径模式覆盖**三种引号**（单/双/模板串），且对无关路径不误报', () => {
    const routePattern = CONFIRM_PATTERNS[1].re
    const positives = [
      "http.post('/rules/confirm', body)", // 单引号（现状）
      'http.post("/rules/confirm", body)', // 双引号（复审植入反证：旧正则漏抓）
      'http.post(`/rules/confirm`, body)', // 模板串
    ]
    positives.forEach((sample) => {
      expect(routePattern.test(sample), `未抓到：${sample}`).toBe(true)
    })
    // 反向：不是"见 /rules 就红"
    expect(routePattern.test("http.post('/rules/other')")).toBe(false)
    expect(routePattern.test("http.put('/rules/1/execution')")).toBe(false)
    // 函数名模式也非恒真
    expect(CONFIRM_PATTERNS[0].re.test('rulesApi.confirmBatch(id)')).toBe(true)
    expect(CONFIRM_PATTERNS[0].re.test('rulesApi.acceptContent(id)')).toBe(false)
  })

  it('A6 命中判定本身可用：把三种引号的样本喂进"文件级"判定都会被抓出', () => {
    const scan = (files: Array<{ file: string; code: string }>) =>
      files
        .filter((entry) => CONFIRM_PATTERNS.some((pattern) => pattern.re.test(entry.code)))
        .map((entry) => entry.file)
    expect(
      scan([
        { file: 'src/a.ts', code: 'await http.post("/rules/confirm", { ids: null })' },
        { file: 'src/b.ts', code: 'const x = `/rules/confirm`' },
        { file: 'src/c.ts', code: "await http.post('/rules/1/execution', { enabled })" },
      ]),
    ).toEqual(['src/a.ts', 'src/b.ts'])
  })
})

describe('B 轴② 的 409 码表（前端**逐字登记 + 人手同步**，非跨仓机械比对）', () => {
  it('B1 三个码逐字固定：前端清单被改动即红（后端新增第 4 码不会自动红 —— 见组件注释的边界声明）', () => {
    expect([...EXECUTION_REFUSAL_CODES].sort()).toEqual(
      [
        'axis_write_blocked_by_open_defect',
        'execution_disabled_by_published_version',
        'execution_requires_published_version',
      ].sort(),
    )
    // 说明：本断言只钉"前端清单不被悄悄改动"。与后端 `rule_service.py` 三个
    // `RuleAxisRefused` 的对应关系是**人手同步**（零依赖 + Vite fs 边界下没有跨仓读表通道）。
  })

  it('B2 码表在四轴面板源码里逐字出现（登记表 → 使用点，不是死数据）', () => {
    const panel = SOURCES.find((entry) => entry.file === 'src/components/RuleConfirmationAxes.tsx')
    expect(panel).toBeDefined()
    EXECUTION_REFUSAL_CODES.forEach((code) => {
      expect(String(panel?.code)).toContain(code)
    })
  })
})

describe('C live 档不再渲染的旧文案（"缺陷已标记为已处理"三处分派）', () => {
  /**
   * ⚠️ **本组是源码子串断言（脆）**：`RulesPage.tsx` 一重构（改量词、拆函数、改文案标点）
   * 就可能变红，而行为其实没变。它在这里的作用只是**口径守卫**（防止"live 档仍有假话"
   * 这种回潮），**行为证明以 `RulesPage.axes.test.tsx` 的 E/F/G 组为准**（渲染 + 调用断言）。
   */
  it('C1 三处旧入口/文案都接了档位分派（live 分支不再有假话）', () => {
    const page = SOURCES.find((entry) => entry.file === 'src/pages/RulesPage.tsx')
    expect(page).toBeDefined()
    const code = String(page?.code)

    // 旧文案仍在（off/shadow 档逐字节旧行为，Q11 有意保留）
    expect(code).toContain('缺陷已标记为已处理')
    // ① 批量确认 handler：live 先挡一层且**不发请求**
    expect(code).toContain('batch_confirm_retired_in_live_mode')
    expect(code).toContain('if (axesLive) {')
    // ② 行内"确认启用/标记已处理"：**live** 不渲染（off/shadow 保留旧入口）
    expect(code).toContain('const showAction = !axesLive && (needConfirm || openCount > 0)')
    // ③ 启用 Switch：live 改调 execution 端点（不再 PUT enabled）
    expect(code).toContain('await rulesApi.setExecution(row.id, checked)')
    // ④ 页面自报家门：live 横幅（旧批量确认已退役）
    expect(code).toContain('rules-axes-live-banner')
    // 新文案里不得再出现"确认即视为认可…缺陷将标记为已处理"这类 live 假话
    expect(code).toContain('普通确认不再关闭缺陷')
  })
})

describe('E 契约镜像（E6.2/E6.3 先例：运行时键集合 + 编译期 AssertSameKeys 双向守卫）', () => {
  it('E1 `would_refuse` **只在变更响应上**：`Rule`（GET）没有它，`RuleMutation` 必须有它', () => {
    expect([...RULE_KEYS]).not.toContain('would_refuse')
    expect([...RULE_MUTATION_KEYS]).toEqual([...RULE_KEYS, 'would_refuse'])
    expect([...RULE_WOULD_REFUSE_KEYS]).toEqual([
      'code',
      'keys',
      'blocked',
      'rule_id',
      'rule_code',
    ])
  })

  it('E2 `defect-summary` 的旧六键一字不改 + 四个加性新键（档位与 published 身份）', () => {
    const additive = ['mode', 'shadow', 'published_version_id', 'published_version_no']
    additive.forEach((key) => expect([...RULE_DEFECT_SUMMARY_KEYS]).toContain(key))
    expect([...RULE_DEFECT_SUMMARY_KEYS].slice(0, 6)).toEqual([
      'total_rules',
      'healthy',
      'conflict',
      'error',
      'warning',
      'info',
    ])
    expect([...RULE_DEFECT_SUMMARY_KEYS]).toHaveLength(10)
  })

  it('E3 编译期守卫被真实引用：删掉导出 / 摘掉一项 / 键集合空转 都会红', async () => {
    const types = await import('../types')
    expect(Array.isArray(types.RULE_TYPE_KEY_GUARDS)).toBe(true)
    // 11 = 被钉住的面数（删掉 tuple 里任一项 ⇒ tsc 报"长度不匹配"，这里的数字也一起变）
    // ⚠️ `.every(entry => entry === true)` 是**运行时恒真**（数组字面量就是 true），已删除：
    //    真正承重的是**编译期** `AssertSameKeys`（多/少一个键 ⇒ 该类型塌成 never ⇒ tsc -b 红）。
    expect(types.RULE_TYPE_KEY_GUARDS).toHaveLength(11)
    // 被钉的键集合本身非空且无重复（防"空数组充数"式假绿）
    expect(RULE_KEYS.length).toBeGreaterThan(20)
    expect(new Set(RULE_KEYS).size).toBe(RULE_KEYS.length)
    expect(new Set(RULE_MUTATION_KEYS).size).toBe(RULE_MUTATION_KEYS.length)
  })
})

describe('D 口径回潮守卫：utils/defects.ts 不得再宣称"确认即认可全部缺陷"', () => {
  /** 被 E6.4 删除的旧口径片段（**断言"不得出现"**，不是"必须出现"）。 */
  const RETRACTED_CLAIMS = ['即视为认可', '确认即视为', '认可该规则及其全部缺陷', '认可其全部缺陷']

  it('D1 顶部注释里不再有被撤回的口径（防回潮）', () => {
    const file = SOURCES.find((entry) => entry.file === 'src/utils/defects.ts')
    expect(file).toBeDefined()
    const code = String(file?.code)
    RETRACTED_CLAIMS.forEach((claim) => {
      expect(code, `utils/defects.ts 又出现了被撤回的口径：${claim}`).not.toContain(claim)
    })
    // 必须写明 live 档的新口径（不是把注释删空了事）
    expect(code).toContain('live')
    expect(code).toContain('verified_resolved')
  })

  it('D2 反向自证：同一断言对旧文本必须为假（断言不是恒真）', () => {
    const oldHeader = '方案 A：用户「确认规则」即视为认可该规则及其全部缺陷'
    expect(RETRACTED_CLAIMS.some((claim) => oldHeader.includes(claim))).toBe(true)
  })

  it('D3 阻塞谓词与后端同一口径：blockingDefects 只用 severity/冲突类判据，不读 resolution_note 等自由文本', () => {
    const file = SOURCES.find((entry) => entry.file === 'src/utils/defects.ts')
    const code = String(file?.code)
    expect(code).toContain('export const blockingDefects')
    expect(code).toContain('isConflictDefect(d) || d.severity')
    // 不得引入"人工白名单/自由文本"判据（那会造出第二套判据）
    expect(code).not.toMatch(/blockingDefects[\s\S]{0,400}resolution_note/)
  })
})
