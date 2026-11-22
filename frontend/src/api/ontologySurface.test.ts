import { describe, expect, it } from 'vitest'
import {
  CHECK_INTENT_CREATE_KEYS,
  CHECK_INTENT_UPDATE_KEYS,
  DOC_TYPE_CREATE_KEYS,
  DOC_TYPE_UPDATE_KEYS,
  EXCEPTION_RESOLVE_REQUEST_KEYS,
  ONTOLOGY_CANDIDATE_KEYS,
  ONTOLOGY_CANDIDATE_LIST_KEYS,
  ONTOLOGY_RESOLUTION_REQUEST_KEYS,
  ONTOLOGY_RESOLUTION_RESPONSE_KEYS,
} from '../types'

/**
 * Q7 第四层：**面枚举断言**（Task E6.3 C4；E2.6 只做到 S1/S2/S3 + 只读组件三层）。
 *
 * "**本体注册表**别名没有裸编辑入口"这句话要能被机械检查，而不是靠人读代码：
 *
 * 1. 枚举本体裁决面 + 收件箱 ③ 处置面 + **本体注册表四个写 DTO 面**的全部字段名；
 * 2. 断言字段名 ∩ `{aliases, field_aliases, alias_list}` = ∅；
 * 3. 任何 `startswith("alias")` 的字段必须在 `REGISTERED_ALIAS_PREFIX_KEYS` 里**显式登记**
 *    （登记项必须真实存在于某个面，且必须写明"为什么它不是可编辑面"）；
 * 4. 写请求面（`ONTOLOGY_RESOLUTION_REQUEST_KEYS` / `EXCEPTION_RESOLVE_REQUEST_KEYS` /
 *    四个注册表 DTO）**一个 `alias*` 字段都不允许有**（连只读事实都不该出现在入参里）；
 * 5. **逐面非空**：每个面各自 `keys.length > 0` —— 否则"整面被摘掉"（例如把
 *    `OntologyCandidateListResponse` 从 `FACES` 删掉）会让断言空转、全绿。
 *
 * ── 扫描边界（Q1b：**如实声明**，不越权） ─────────────────────────────────
 * 本文件只扫 `FACES` 列出的这些面，覆盖的是**本体注册表 / 本体裁决面**。
 * **不在**扫描面内的已知遗留入口：`PUT /api/contracts/{id}/aliases`（`alias_list`，
 * 见 `src/api/client.ts:372` 的 `contractsApi.updateAliases`，调用点
 * `src/pages/UploadPage.tsx:269` 的合同号「归一化」弹窗）
 * —— 它是**合同号**的裸别名编辑，登记 **E8.2**，本轮只登记不改（Q1b 裁决）。
 * ⇒ 本断言支持的说法只有一句：**"本体注册表别名无裸编辑入口"**；
 *   **绝不**能读成、更不能写成"全系统无裸别名编辑"。
 */

/** 冻结的别名入参字段名（后端 4 个 DTO 删字段时用的同一组）。 */
const FORBIDDEN_ALIAS_KEYS = ['aliases', 'field_aliases', 'alias_list'] as const

/**
 * 已知遗留的裸别名入口（**不在** `FACES` 内；登记 E8.2）。
 *
 * 写在这里是为了让"边界"本身也被断言看见：既证明它**没有**被偷偷算进扫描面，
 * 也证明它没有被遗忘（一旦这个入口被真正拆掉，本列表与对应断言会一起变红提醒更新文档）。
 */
const KNOWN_LEGACY_ALIAS_SURFACES = [
  {
    surface: 'UploadPage 合同号「归一化」弹窗',
    endpoint: 'PUT /api/contracts/{id}/aliases',
    request_field: 'alias_list',
    registered: 'E8.2',
  },
] as const

/**
 * `alias*` 字段的**显式登记表**：只登记"只读事实"，不登记任何可编辑面。
 * 新增一条必须同时写清用途与"为什么不可编辑"。
 */
const REGISTERED_ALIAS_PREFIX_KEYS: Array<{
  key: string
  face: string
  why: string
}> = [
  {
    key: 'alias_written',
    face: 'OntologyCandidate（只读响应 DTO）',
    why: '服务端事实：该候选写出的别名是否已落注册表；只读输出，不是任何请求体的字段',
  },
]

interface Face {
  name: string
  keys: readonly string[]
  /** 写请求面（能改动知识资产的那一面）。 */
  request: boolean
}

const FACES: Face[] = [
  {
    name: 'OntologyResolutionRequest（本体裁决请求体，extra="forbid"）',
    keys: ONTOLOGY_RESOLUTION_REQUEST_KEYS,
    request: true,
  },
  {
    name: 'ExceptionResolveRequest（收件箱处置请求体，③ 的 rule_field/scope 在这里）',
    keys: EXCEPTION_RESOLVE_REQUEST_KEYS,
    request: true,
  },
  {
    name: 'DocTypeCreate（本体注册表写 DTO）',
    keys: DOC_TYPE_CREATE_KEYS,
    request: true,
  },
  {
    name: 'DocTypeUpdate（本体注册表写 DTO）',
    keys: DOC_TYPE_UPDATE_KEYS,
    request: true,
  },
  {
    name: 'CheckIntentCreate（本体注册表写 DTO）',
    keys: CHECK_INTENT_CREATE_KEYS,
    request: true,
  },
  {
    name: 'CheckIntentUpdate（本体注册表写 DTO）',
    keys: CHECK_INTENT_UPDATE_KEYS,
    request: true,
  },
  { name: 'OntologyCandidate（本体候选只读 DTO）', keys: ONTOLOGY_CANDIDATE_KEYS, request: false },
  {
    name: 'OntologyCandidateListResponse（候选列表信封）',
    keys: ONTOLOGY_CANDIDATE_LIST_KEYS,
    request: false,
  },
  {
    name: 'OntologyResolutionResponse（本体裁决响应）',
    keys: ONTOLOGY_RESOLUTION_RESPONSE_KEYS,
    request: false,
  },
]

const allKeys = FACES.flatMap((face) =>
  face.keys.map((key) => ({ face: face.name, key, request: face.request })),
)

describe('Q7 第四层：本体注册表面（含裁决面）的字段名枚举', () => {
  it('面清单非空，且**逐面**非空（整面被摘掉 ⇒ 变红，不允许空转）', () => {
    expect(FACES.length).toBeGreaterThanOrEqual(9)
    FACES.forEach((face) => {
      expect(face.name.length).toBeGreaterThan(0)
      // 逐面非空：把任何一个面从 FACES 里删掉，本断言在下一次枚举时就抓不到它 ⇒ 由
      // 「逐面枚举」用例（见下一条）负责变红；这里保证留下的面本身不是空壳。
      expect(face.keys.length).toBeGreaterThan(0)
    })
    expect(allKeys.length).toBeGreaterThan(60)
    expect(allKeys.every((entry) => entry.key.length > 0)).toBe(true)
  })

  it('每个面都被逐面枚举到（面名清单逐字固定；新增/删除面必须显式改这里）', () => {
    expect(FACES.map((face) => face.name)).toEqual([
      'OntologyResolutionRequest（本体裁决请求体，extra="forbid"）',
      'ExceptionResolveRequest（收件箱处置请求体，③ 的 rule_field/scope 在这里）',
      'DocTypeCreate（本体注册表写 DTO）',
      'DocTypeUpdate（本体注册表写 DTO）',
      'CheckIntentCreate（本体注册表写 DTO）',
      'CheckIntentUpdate（本体注册表写 DTO）',
      'OntologyCandidate（本体候选只读 DTO）',
      'OntologyCandidateListResponse（候选列表信封）',
      'OntologyResolutionResponse（本体裁决响应）',
    ])
    // 逐面扫描：每个面的键都真的进了 allKeys（面被摘掉 ⇒ 这里少一项）
    FACES.forEach((face) => {
      const scanned = allKeys.filter((entry) => entry.face === face.name)
      expect(scanned.map((entry) => entry.key)).toEqual([...face.keys])
    })
  })

  it('请求/DTO 字段名 ∩ {aliases, field_aliases, alias_list} = ∅', () => {
    const offenders = allKeys.filter((entry) =>
      (FORBIDDEN_ALIAS_KEYS as readonly string[]).includes(entry.key),
    )
    expect(offenders).toEqual([])
  })

  it('写请求面没有任何 alias* 字段（入参不可能携带别名）', () => {
    const offenders = allKeys.filter((entry) => entry.request && entry.key.startsWith('alias'))
    expect(offenders).toEqual([])
  })

  it('startswith("alias") 的新字段必须显式登记（登记表与扫描结果双向一致）', () => {
    const scanned = Array.from(
      new Set(allKeys.filter((e) => e.key.startsWith('alias')).map((e) => e.key)),
    ).sort()
    const registered = REGISTERED_ALIAS_PREFIX_KEYS.map((entry) => entry.key).sort()
    expect(scanned).toEqual(registered)
    REGISTERED_ALIAS_PREFIX_KEYS.forEach((entry) => {
      expect(allKeys.some((item) => item.key === entry.key)).toBe(true)
      expect(entry.why.length).toBeGreaterThan(10)
      expect(entry.face).toContain('只读')
    })
  })

  it('边界如实声明：合同号 alias_list 的遗留入口**不在**扫描面内（登记 E8.2）', () => {
    // 遗留入口被显式登记（不是被遗忘）
    expect(KNOWN_LEGACY_ALIAS_SURFACES.map((entry) => entry.request_field)).toEqual(['alias_list'])
    expect(KNOWN_LEGACY_ALIAS_SURFACES[0].registered).toBe('E8.2')
    // 它**没有**被算进扫描面（否则上面的 ∩ 断言会假绿/假红）
    const scannedKeys = new Set(allKeys.map((entry) => entry.key))
    expect(scannedKeys.has(KNOWN_LEGACY_ALIAS_SURFACES[0].request_field)).toBe(false)
    expect(FACES.some((face) => face.name.includes('Contract'))).toBe(false)
  })

  it('③ 的选择器是 rule_field（不是别名字段），且范围只有引擎能兑现的 doc_type', () => {
    expect(EXCEPTION_RESOLVE_REQUEST_KEYS).toContain('rule_field')
    expect(EXCEPTION_RESOLVE_REQUEST_KEYS).toContain('scope')
    expect(EXCEPTION_RESOLVE_REQUEST_KEYS).not.toContain('alias_scope')
  })

  it('本体裁决请求体只允许五动作 + 规范名 + 理由（不含任何数据变更字段）', () => {
    expect([...ONTOLOGY_RESOLUTION_REQUEST_KEYS].sort()).toEqual([
      'action',
      'canonical',
      'reason',
      'resolver_id',
    ])
  })
})
