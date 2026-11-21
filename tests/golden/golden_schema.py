# -*- coding: utf-8 -*-
"""黄金集领域中立校验器（E0.2）。

本模块是黄金集的"结构契约 + 校验器"，刻意保持**领域中立**：

- 只包含枚举、字段约束、哈希与覆盖矩阵算法；
- **不包含**贸易、报销、危险品、客户、单据名称等业务字面量，
  也不含任何"某条规则该怎么判"的业务分支；
- 业务预期全部是 ``manifest.yaml`` 里的**数据**，本模块只校验数据自洽。

因此"明天加第 462 条规则 / 换新客户 / 换新单据"只需要改 manifest 与输入文档，
不需要改这里的一行代码（见 docs/项目基线-智能优先原则.md §5 Q2）。

三个入口：
- :func:`load_manifest` / :func:`validate_manifest`：加载 + 全量结构校验；
- :func:`validate_coverage`：覆盖矩阵一致性（声明 == 实际命中）；
- :func:`scan_committed_pii`：提交文件 PII 正则扫描（必须零命中）。
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

try:  # PyYAML 在 backend/.venv 中已具备；缺失时给出明确错误
    import yaml
except ImportError as exc:  # pragma: no cover
    raise RuntimeError("黄金集校验需要 PyYAML（backend/.venv 已内置）") from exc

# ============================================================================
# 枚举与常量（领域中立）
# ============================================================================

SCHEMA_VERSION = "1.0"
GENERATOR_VERSION = "1.0.0"
GOLDEN_DIRNAME = "golden"
GENERATED_DIRNAME = ".generated"

CASE_KINDS: tuple[str, ...] = ("rule", "evidence", "review")

SOURCE_ROLES: tuple[str, ...] = ("rule_document", "business_document")
SOURCE_ORIGINS: tuple[str, ...] = ("synthetic", "redacted_real")
SOURCE_BUILDERS: tuple[str, ...] = ("committed_text", "spec_render")

RENDER_KINDS: tuple[str, ...] = (
    "markdown",
    "native_text",
    "scanned_image",
    "docx",
    "docx_table",
    "xlsx",
    "image",
)
#: 需要真实 CJK 字体渲染的介质（找不到字体 ⇒ 相关 case SKIP）。
FONT_DEPENDENT_RENDERS: tuple[str, ...] = ("scanned_image", "image")

OBLIGATIONS: tuple[str, ...] = (
    "compare",
    "require",
    "prohibit",
    "exist",
    "complete",
    "semantic",
)
QUANTIFIERS: tuple[str, ...] = ("one", "all", "any", "at_least")
GROUP_KINDS: tuple[str, ...] = ("and", "or", "at_least")
EXECUTION_HINTS: tuple[str, ...] = ("deterministic", "semantic", "hybrid")
AGGREGATES: tuple[str, ...] = ("sum", "count", "avg", "min", "max")
#: 通用算子 registry（E2.1："operator 属于通用 registry 或显式 semantic"）。
OPERATORS: tuple[str, ...] = (
    "eq",
    "ne",
    "gt",
    "ge",
    "lt",
    "le",
    "within_tolerance",
    "not_before",
    "not_later_than",
    "contains",
    "not_contains",
    "in",
    "not_in",
    "exists",
    "absent",
    "sum_eq",
    "count_ge",
    "count_le",
    "complete",
    "same_as",
    "distinct_from",
)
SEMANTIC_OPERATOR = "semantic"
TOLERANCE_TYPES: tuple[str, ...] = ("absolute", "relative")

#: 规则缺陷词表：沿用 backend/app/schemas/rule.py 的 DefectItem.type，并补齐重构新增类型。
DEFECT_TYPES: tuple[str, ...] = (
    "ambiguous_reference",
    "incomplete_condition",
    "missing_value",
    "contradiction",
    "uncertainty",
    "format_violation",
    "logical_contradiction",
    "boundary_overlap",
    "redundant",
)
EXTRA_FINDING_TYPES: tuple[str, ...] = (
    "duplicate",
    "conflict",
    "source_uncovered",
    "ontology_collision",
    "evidence_plan_unresolved",
    "executability_violation",
)
FINDING_TYPES: tuple[str, ...] = DEFECT_TYPES + EXTRA_FINDING_TYPES
SEVERITIES: tuple[str, ...] = ("error", "warning", "info")
FINDING_STATUSES: tuple[str, ...] = ("open", "resolved", "waived")

#: E2.2：每个 SourceBlock 的最终去向。
SOURCE_BLOCK_DESTINATIONS: tuple[str, ...] = (
    "rule_candidate",
    "context",
    "non_rule",
    "definition",
    "example",
    "uncovered",
)

PAGE_RENDERS: tuple[str, ...] = ("text_layer", "raster", "embedded_image")
SPAN_KINDS: tuple[str, ...] = ("line", "word", "cell")
FACT_TYPES: tuple[str, ...] = (
    "text",
    "money",
    "number",
    "date",
    "boolean",
    "identifier",
    "quantity",
    "duration",
)
FACT_STATUSES: tuple[str, ...] = (
    "present",
    "absent",
    "not_found",
    "illegible",
    "truncated",
    "conflicting",
    "unprocessed",
)
#: 需要 page + raw 的状态（"看到了但有问题"）。
FACT_STATUSES_WITH_OBSERVATION: tuple[str, ...] = (
    "present",
    "illegible",
    "truncated",
    "conflicting",
)

VERDICTS: tuple[str, ...] = ("pass", "fail", "unverifiable", "escalated")
EVIDENCE_SCENARIOS: tuple[str, ...] = (
    "complete",
    "missing_material",
    "low_legibility",
    "conflicting",
)

MODEL_CLASSES: tuple[str, ...] = ("none", "llm", "vlm", "llm+vlm")

#: coverage 维度 match 允许的键（其余键一律报错，防止维度悄悄失去约束力）。
#: E0.2 必含项的**测试侧冻结清单**：manifest 的 ``coverage.required_keys`` 必须包含这些维度 id。
#:
#: 为什么要冻结：manifest 里的 required_keys 与 dimensions[].key 是同一份数据，
#: 同一次改动可以把两者一起删掉而无人发现；冻结在代码侧的清单让"静默删除必含项"
#: 直接失败。这些键是**维度标识**（领域中立的数据 id），不是业务判定逻辑。
#: 只允许新增（扩展覆盖）与显式评审后的改名，不允许悄悄删除。
FROZEN_REQUIRED_DIMENSIONS: tuple[str, ...] = (
    "kind.rule",
    "kind.evidence",
    "kind.review",
    "render.markdown",
    "render.native_text",
    "render.scanned_image",
    "render.image",
    "render.docx",
    "render.docx_table",
    "render.xlsx",
    "media.pdf",
    "media.image",
    "media.docx",
    "media.xlsx",
    "verdict.pass",
    "verdict.fail",
    "verdict.unverifiable",
    "verdict.escalated",
    "fact_status.present",
    "fact_status.absent",
    "fact_status.not_found",
    "fact_status.illegible",
    "fact_status.truncated",
    "fact_status.conflicting",
    "fact_status.unprocessed",
    "scenario.trade",
    "scenario.expense",
    "scenario.new_business",
    "edge.rule_structures",
    "edge.cross_block_source",
    "edge.group_quantifier",
    "gate.source_coverage",
    "media.multipage_table",
    "e5_5.usd_note",
    "e5_5.legacy_field_absent",
    "e5_3.citation_resolvable",
    "quality.low_legibility",
    "quality.conflicting",
    "quality.missing_material",
    "money.normalization",
    "unit.normalization",
    "bbox.expected",
)

COVERAGE_MATCH_KEYS: tuple[str, ...] = (
    "kind",
    "tag",
    "media_type",
    "render",
    "verdict",
    "fact_status",
)

MEDIA_TYPE_PREFIX_TEXT = "text/"

CASE_ID_RE = re.compile(r"^(rule|evidence|review)\.[a-z0-9_]+(\.[a-z0-9_]+)*$")
SOURCE_ID_RE = re.compile(r"^src\.[a-z0-9_]+(\.[a-z0-9_]+)*$")
ATOMIC_ID_RE = re.compile(r"^atomic\.[a-z0-9_]+(\.[a-z0-9_]+)*$")
NEED_ID_RE = re.compile(r"^need\.[a-z0-9_]+(\.[a-z0-9_]+)*$")
GROUP_ID_RE = re.compile(r"^group\.[a-z0-9_]+(\.[a-z0-9_]+)*$")
BLOCK_ID_RE = re.compile(r"^[A-Za-z0-9_]+(\.[A-Za-z0-9_]+)*$")
REASON_CODE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
SNAKE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
MD_LOCATOR_RE = re.compile(r"^md:L(\d+)-L(\d+)$")
XLSX_LOCATOR_RE = re.compile(r"^xlsx:([^!]+)!([A-Za-z0-9_.]+)$")
SPEC_LOCATOR_RE = re.compile(r"^spec:([A-Za-z0-9_.]+)$")

#: 提交文件 PII 扫描（客户机密/个人信息不得入库；真实样本必须先脱敏）。
#:
#: 说明：lookaround 排除"处于十六进制串内部"的数字串——manifest/spec 里大量出现
#: sha256，其内部可能恰好出现 16~19 位连续数字，不应误报为银行卡号。
_NOT_HEX_BEFORE = r"(?<![0-9a-fA-F])"
_NOT_HEX_AFTER = r"(?![0-9a-fA-F])"
PII_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("cn_mobile", re.compile(_NOT_HEX_BEFORE + r"1[3-9]\d{9}" + _NOT_HEX_AFTER)),
    ("cn_id_card", re.compile(_NOT_HEX_BEFORE + r"\d{17}[\dXx]" + _NOT_HEX_AFTER)),
    ("bank_card", re.compile(_NOT_HEX_BEFORE + r"\d{16,19}" + _NOT_HEX_AFTER)),
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
)

PII_SCAN_SUFFIXES: tuple[str, ...] = (".md", ".yaml", ".yml", ".txt", ".py", ".json")


# ============================================================================
# 路径与加载
# ============================================================================


def repo_root() -> Path:
    """仓库根目录（本文件位于 ``<repo>/tests/golden/``）。"""

    return Path(__file__).resolve().parents[2]


def golden_root(root: Path | str | None = None) -> Path:
    if root is not None:
        return Path(root).resolve()
    return repo_root() / "tests" / GOLDEN_DIRNAME


def manifest_path(root: Path | str | None = None) -> Path:
    return golden_root(root) / "manifest.yaml"


def load_yaml(path: Path | str) -> Any:
    with open(path, "r", encoding="utf-8") as handle:
        return yaml.safe_load(handle)


def load_manifest(
    root: Path | str | None = None, path: Path | str | None = None
) -> dict[str, Any]:
    """加载 ``manifest.yaml``（唯一预期真相源）。"""

    target = Path(path) if path is not None else manifest_path(root)
    data = load_yaml(target)
    if not isinstance(data, dict):
        raise ValueError(f"manifest 顶层必须是映射: {target}")
    return data


def load_spec(root: Path | str | None, spec_file: str) -> dict[str, Any]:
    """加载 spec 文件（相对 ``tests/golden/``）。"""

    target = golden_root(root) / spec_file
    data = load_yaml(target)
    if not isinstance(data, dict):
        raise ValueError(f"spec 顶层必须是映射: {target}")
    return data


def spec_doc(spec: Mapping[str, Any], doc_id: str) -> dict[str, Any]:
    for doc in spec.get("docs") or []:
        if isinstance(doc, Mapping) and str(doc.get("id")) == doc_id:
            return dict(doc)
    raise KeyError(f"spec 中不存在 doc id: {doc_id}")


def lf_normalize(data: bytes | str) -> bytes:
    """把 CRLF/CR 归一为 LF，返回 UTF-8 字节。"""

    if isinstance(data, str):
        text = data
    else:
        text = data.decode("utf-8", errors="surrogateescape")
    return text.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(lf_normalize(text)).hexdigest()


def sha256_file(path: Path | str, *, lf: bool = False) -> str:
    raw = Path(path).read_bytes()
    return sha256_bytes(lf_normalize(raw) if lf else raw)


def canonical_json(obj: Any) -> str:
    """确定性 JSON 序列化（键排序、无多余空白、非 ASCII 原样保留）。"""

    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def canonical_text(text: str) -> str:
    """块文本规范化：CRLF→LF、行尾空白裁剪、去首尾空行。"""

    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).strip("\n")


def canonical_blocks_text(blocks: Sequence[Mapping[str, Any]]) -> str:
    """把结构化内容拍平成规范化文本（用于内容模型哈希的可读性）。"""

    parts: list[str] = []
    for block in blocks:
        kind = str(block.get("kind") or "")
        if kind in ("heading", "paragraph"):
            parts.append(f"{kind}:{canonical_text(str(block.get('text') or ''))}")
        elif kind == "key_value":
            for row in block.get("rows") or []:
                cells = ["" if cell is None else str(cell) for cell in row]
                parts.append("kv:" + " | ".join(cells))
        elif kind == "table":
            headers = ["" if cell is None else str(cell) for cell in block.get("headers") or []]
            parts.append("th:" + " | ".join(headers))
            for row in block.get("body") or []:
                cells = ["" if cell is None else str(cell) for cell in row]
                parts.append("tr:" + " | ".join(cells))
        else:
            parts.append(f"{kind}:{canonical_json(block)}")
    return canonical_text("\n".join(parts))


# ============================================================================
# spec 派生：内容模型、参数模型、哈希
# ============================================================================

CONTENT_KEYS: tuple[str, ...] = ("blocks", "sheets")
PARAM_KEYS: tuple[str, ...] = ("render", "media_type", "pages", "params")


def doc_content_model(doc: Mapping[str, Any]) -> dict[str, Any]:
    model: dict[str, Any] = {}
    for key in CONTENT_KEYS:
        if key in doc:
            model[key] = doc[key]
    return model


def doc_params_model(doc: Mapping[str, Any]) -> dict[str, Any]:
    model: dict[str, Any] = {}
    for key in PARAM_KEYS:
        if key in doc:
            model[key] = doc[key]
    return model


def source_is_spec_driven(source: Mapping[str, Any]) -> bool:
    return str(source.get("builder")) == "spec_render"


def source_spec_doc(source: Mapping[str, Any], root: Path | str | None = None) -> dict[str, Any]:
    ref = source.get("spec_ref") or {}
    spec = load_spec(root, str(ref.get("file")))
    return spec_doc(spec, str(ref.get("doc")))


def source_content_sha256(source: Mapping[str, Any], root: Path | str | None = None) -> str:
    """内容哈希：只取决于"写了什么"，与渲染参数/平台无关。"""

    if not source_is_spec_driven(source):
        text = _committed_text(source, root)
        return sha256_text(canonical_json({"text": canonical_text(text)}))
    doc = source_spec_doc(source, root)
    return sha256_text(canonical_json(doc_content_model(doc)))


def source_params_sha256(source: Mapping[str, Any], root: Path | str | None = None) -> str | None:
    """参数哈希：只取决于"怎么渲染"（字号/模糊/缩放/种子/页数……）。"""

    if not source_is_spec_driven(source):
        return None
    doc = source_spec_doc(source, root)
    return sha256_text(canonical_json(doc_params_model(doc)))


def _committed_path(source: Mapping[str, Any], root: Path | str | None = None) -> Path:
    raw = str(source.get("artifact_path") or "")
    if not raw:
        raise ValueError(f"source {source.get('id')} 缺少 artifact_path")
    path = Path(raw)
    return path if path.is_absolute() else repo_root() / path


def _committed_text(source: Mapping[str, Any], root: Path | str | None = None) -> str:
    return lf_normalize(_committed_path(source, root).read_bytes()).decode("utf-8")


def artifact_relpath(source: Mapping[str, Any]) -> str:
    """生成物的仓库相对路径（同一 spec/doc 复用同一文件）。"""

    ref = source.get("spec_ref") or {}
    spec_file = str(ref.get("file") or "")
    doc_id = str(ref.get("doc") or "")
    stem = Path(spec_file).stem
    render = str(source.get("render") or "")
    if render in ("native_text", "scanned_image"):
        ext = "pdf"
    elif render in ("docx", "docx_table"):
        ext = "docx"
    elif render == "xlsx":
        ext = "xlsx"
    elif render == "image":
        doc = source_spec_doc(source)
        fmt = str((doc.get("params") or {}).get("format") or "PNG").lower()
        ext = "jpg" if fmt in ("jpg", "jpeg") else "png"
    elif render == "markdown":
        ext = "md"
    else:  # pragma: no cover - 枚举已校验
        ext = "bin"
    return f"tests/{GOLDEN_DIRNAME}/{GENERATED_DIRNAME}/{stem}/{doc_id}.{ext}"


def generated_artifact_path(source: Mapping[str, Any], root: Path | str | None = None) -> Path:
    """生成物磁盘路径；committed 的 spec 产物直接用提交路径。"""

    if source.get("committed"):
        return _committed_path(source, root)
    return repo_root() / artifact_relpath(source)


# ============================================================================
# SourceBlock：文本抽取与哈希
# ============================================================================


def block_text(source: Mapping[str, Any], block: Mapping[str, Any], root: Path | str | None = None) -> str:
    """按 locator 抽取 block 原文（规范化文本）。"""

    locator = str(block.get("locator") or "")
    match = MD_LOCATOR_RE.match(locator)
    if match:
        start, end = int(match.group(1)), int(match.group(2))
        if start < 1 or end < start:
            raise ValueError(f"非法 md locator: {locator}")
        lines = _committed_text(source, root).split("\n")
        if end > len(lines):
            raise ValueError(f"md locator 越界: {locator}（文件共 {len(lines)} 行）")
        return canonical_text("\n".join(lines[start - 1 : end]))

    match = XLSX_LOCATOR_RE.match(locator)
    if match:
        sheet_title, row_id = match.group(1), match.group(2)
        doc = source_spec_doc(source, root)
        for sheet in doc.get("sheets") or []:
            if str(sheet.get("title")) != sheet_title:
                continue
            for row in sheet.get("rows") or []:
                if str(row.get("id")) == row_id:
                    cells = ["" if cell is None else str(cell) for cell in row.get("cells") or []]
                    return canonical_text(" | ".join(cells))
        raise ValueError(f"xlsx locator 未命中: {locator}")

    match = SPEC_LOCATOR_RE.match(locator)
    if match:
        block_id = match.group(1)
        doc = source_spec_doc(source, root)
        for candidate in doc.get("blocks") or []:
            if str(candidate.get("id")) == block_id:
                return canonical_text(canonical_blocks_text([candidate]))
        raise ValueError(f"spec locator 未命中: {locator}")

    raise ValueError(f"未知 locator 形式: {locator!r}")


def block_sha256(source: Mapping[str, Any], block: Mapping[str, Any], root: Path | str | None = None) -> str:
    return sha256_text(block_text(source, block, root))


def source_blocks(source: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [dict(item) for item in source.get("blocks") or []]


def source_block_index(source: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(block.get("id")): block for block in source_blocks(source)}


# ============================================================================
# 索引与解析
# ============================================================================


def case_index(manifest: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(case.get("id")): dict(case) for case in manifest.get("cases") or []}


def source_index(case: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(source.get("id")): dict(source) for source in case.get("sources") or []}


def atomic_index(manifest: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    """全局 atomic_id → (case, atomic) 索引（跨 case 引用用 ``case#atomic`` 形式）。"""

    index: dict[str, dict[str, Any]] = {}
    for case in manifest.get("cases") or []:
        for atomic in (case.get("expect") or {}).get("atomic_rules") or []:
            atomic_id = str(atomic.get("atomic_id"))
            index[atomic_id] = {"case": str(case.get("id")), "atomic": dict(atomic)}
    return index


def global_need_index(manifest: Mapping[str, Any]) -> dict[str, str]:
    """need_id → 声明它的 case id。"""

    index: dict[str, str] = {}
    for case in manifest.get("cases") or []:
        for atomic in (case.get("expect") or {}).get("atomic_rules") or []:
            for need in atomic.get("evidence_requirements") or []:
                index.setdefault(str(need.get("need_id")), str(case.get("id")))
    return index


def resolve_atomic_ref(manifest: Mapping[str, Any], ref: str) -> dict[str, Any] | None:
    """解析 ``atomic_ref``：``case_id#atomic_id`` 或同 case 的 ``atomic_id``。"""

    index = atomic_index(manifest)
    text = str(ref)
    if "#" in text:
        case_id, _, atomic_id = text.partition("#")
        hit = index.get(atomic_id)
        if hit and hit["case"] == case_id:
            return hit
        return None
    return index.get(text)


def resolve_target_ref(
    manifest: Mapping[str, Any], case: Mapping[str, Any], ref: str
) -> bool:
    """解析 Finding 的 ``target_ref``。

    支持形式：``atomic:<id>``、``group:<id>``、``source:<sid>#<block>``、
    ``need:<id>``、``case:<id>``、``pair:<id>|<id>``。
    """

    text = str(ref)
    kind, _, rest = text.partition(":")
    if kind == "atomic":
        return resolve_atomic_ref(manifest, rest) is not None
    if kind == "group":
        for candidate in manifest.get("cases") or []:
            for atomic in (candidate.get("expect") or {}).get("atomic_rules") or []:
                if str(atomic.get("group_id")) == rest:
                    return True
        return False
    if kind == "source":
        source_id, _, block_id = rest.partition("#")
        source = source_index(case).get(source_id)
        if source is None:
            return False
        if not block_id:
            return True
        return block_id in source_block_index(source)
    if kind == "need":
        return rest in global_need_index(manifest)
    if kind == "case":
        return rest in case_index(manifest)
    if kind == "pair":
        left, _, right = rest.partition("|")
        if not left or not right or left == right:
            return False
        return resolve_atomic_ref(manifest, left) is not None and resolve_atomic_ref(
            manifest, right
        ) is not None
    return False


# ============================================================================
# 来源覆盖（E2.2）
# ============================================================================


def _rule_document_sources(case: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        source
        for source in (case.get("sources") or [])
        if str(source.get("role")) == "rule_document"
    ]


def compute_source_coverage(
    case: Mapping[str, Any], root: Path | str | None = None
) -> dict[str, Any]:
    """按 E2.2 语义计算来源覆盖。

    规则：
    - 每个 block 必须有**最终去向**（``destination``）；
    - ``destination == "rule_candidate"`` 的 block 必须被至少一条原子规则引用；
    - ``destination == "uncovered"`` 的 block 记入 ``uncovered_allowed``；
    - ``duplicate_of`` 指向的重复 block 随其来源 block 一起计入覆盖（不静默丢弃）。
    """

    covered: set[str] = set()
    uncovered: set[str] = set()
    duplicates: set[str] = set()
    total = 0
    referenced: set[str] = set()
    for atomic in (case.get("expect") or {}).get("atomic_rules") or []:
        for ref in atomic.get("source_refs") or []:
            referenced.add(f"{ref.get('source')}#{ref.get('block')}")

    for source in _rule_document_sources(case):
        source_id = str(source.get("id"))
        blocks = source_block_index(source)
        total += len(blocks)
        for block_id, block in blocks.items():
            key = f"{source_id}#{block_id}"
            destination = str(block.get("destination"))
            duplicate_of = block.get("duplicate_of")
            if duplicate_of:
                duplicates.add(key)
            if destination == "uncovered":
                uncovered.add(key)
                continue
            if destination == "rule_candidate":
                if key in referenced:
                    covered.add(key)
                continue
            covered.add(key)

    # 重复块：其来源块被覆盖则视为已覆盖（同一内容不必重复计规则引用）。
    for source in _rule_document_sources(case):
        source_id = str(source.get("id"))
        for block_id, block in source_block_index(source).items():
            duplicate_of = block.get("duplicate_of")
            if not duplicate_of:
                continue
            origin = f"{source_id}#{duplicate_of}"
            if origin in covered or origin in duplicates:
                covered.add(f"{source_id}#{block_id}")

    ratio = round(len(covered) / total, 6) if total else 1.0
    return {
        "blocks_total": total,
        "blocks_covered": len(covered),
        "uncovered_allowed": sorted(uncovered),
        "duplicate_blocks": sorted(duplicates),
        "ratio": ratio,
    }


# ============================================================================
# 覆盖矩阵
# ============================================================================


def case_matches(case: Mapping[str, Any], match: Mapping[str, Any]) -> bool:
    """case 是否命中 coverage 维度的 match 条件（全部条件取与）。"""

    expect = case.get("expect") or {}
    for key, value in match.items():
        if key == "kind":
            if str(case.get("kind")) != str(value):
                return False
        elif key == "tag":
            if str(value) not in [str(tag) for tag in case.get("tags") or []]:
                return False
        elif key in ("media_type", "render"):
            if not any(
                str(source.get(key)) == str(value) for source in case.get("sources") or []
            ):
                return False
        elif key == "verdict":
            if str(value) not in [
                str(item.get("verdict")) for item in expect.get("verdicts") or []
            ]:
                return False
        elif key == "fact_status":
            if str(value) not in [
                str(item.get("status")) for item in expect.get("facts") or []
            ]:
                return False
        else:
            return False
    return True


def computed_coverage(manifest: Mapping[str, Any]) -> dict[str, list[str]]:
    cases = list(manifest.get("cases") or [])
    result: dict[str, list[str]] = {}
    for dimension in (manifest.get("coverage") or {}).get("dimensions") or []:
        key = str(dimension.get("key"))
        match = dimension.get("match") or {}
        result[key] = sorted(
            str(case.get("id")) for case in cases if case_matches(case, match)
        )
    return result


def validate_coverage(manifest: Mapping[str, Any]) -> list[str]:
    """覆盖矩阵一致性：声明的 covered_by 必须与 match 实际命中完全一致。"""

    problems: list[str] = []
    coverage = manifest.get("coverage") or {}
    dimensions = coverage.get("dimensions") or []
    if not isinstance(dimensions, list) or not dimensions:
        return ["coverage.dimensions 缺失或为空"]

    computed = computed_coverage(manifest)
    seen_keys: set[str] = set()
    cases = case_index(manifest)
    for dimension in dimensions:
        if not isinstance(dimension, Mapping):
            problems.append("coverage.dimensions 存在非映射项")
            continue
        key = str(dimension.get("key") or "")
        if not key or not SNAKE_RE.match(key.replace(".", "_")):
            problems.append(f"coverage 维度 key 非法: {key!r}")
        if key in seen_keys:
            problems.append(f"coverage 维度 key 重复: {key}")
        seen_keys.add(key)
        for field in ("requirement", "owner_task"):
            if not str(dimension.get(field) or "").strip():
                problems.append(f"coverage[{key}].{field} 不能为空")
        min_count = dimension.get("min_count")
        if not isinstance(min_count, int) or min_count < 0:
            problems.append(f"coverage[{key}].min_count 必须是非负整数")
            min_count = 0
        allow_empty = dimension.get("allow_empty")
        if not isinstance(allow_empty, bool):
            problems.append(f"coverage[{key}].allow_empty 必须是布尔值")
            allow_empty = False
        match = dimension.get("match")
        if not isinstance(match, Mapping):
            problems.append(f"coverage[{key}].match 必须是映射")
            match = {}
        for match_key in match:
            if match_key not in COVERAGE_MATCH_KEYS:
                problems.append(f"coverage[{key}].match 含未支持键: {match_key}")
        if not match:
            problems.append(f"coverage[{key}].match 不能为空（无用维度）")
        covered_by = dimension.get("covered_by")
        if not isinstance(covered_by, list) or any(not isinstance(item, str) for item in covered_by):
            problems.append(f"coverage[{key}].covered_by 必须是字符串列表")
            covered_by = []
        for case_id in covered_by:
            if case_id not in cases:
                problems.append(f"coverage[{key}].covered_by 引用了不存在的 case: {case_id}")
        actual = computed.get(key, [])
        if sorted(covered_by) != actual:
            problems.append(
                f"coverage[{key}].covered_by 与实际命中不一致: "
                f"声明={sorted(covered_by)} 实际={actual}"
            )
        if len(actual) < min_count:
            problems.append(
                f"coverage[{key}] 命中数不足: {len(actual)} < min_count={min_count}"
            )
        if not actual and not allow_empty:
            problems.append(f"coverage[{key}] 空覆盖且 allow_empty=false")

    required_keys = coverage.get("required_keys")
    if not isinstance(required_keys, list) or not required_keys:
        problems.append("coverage.required_keys 缺失（E0.2 必含项清单必须是数据）")
    else:
        for key in required_keys:
            if str(key) not in seen_keys:
                problems.append(f"coverage.required_keys 引用了不存在的维度: {key}")
        declared = {str(key) for key in required_keys}
        for frozen_key in FROZEN_REQUIRED_DIMENSIONS:
            if frozen_key not in declared:
                problems.append(
                    f"coverage.required_keys 缺少冻结的 E0.2 必含维度: {frozen_key}"
                )

    # 枚举级覆盖（领域中立）：四态判定 / 全部 fact 状态 / 三类 kind / 全部 render 至少各出现一次。
    for verdict in VERDICTS:
        hits = [
            str(case.get("id"))
            for case in manifest.get("cases") or []
            if case_matches(case, {"kind": "review", "verdict": verdict})
        ]
        if not hits:
            problems.append(f"没有任何 review case 覆盖判定态: {verdict}")
    for status in FACT_STATUSES:
        hits = [
            str(case.get("id"))
            for case in manifest.get("cases") or []
            if case_matches(case, {"kind": "evidence", "fact_status": status})
        ]
        if not hits:
            problems.append(f"没有任何 evidence case 覆盖 fact 状态: {status}")
    for kind in CASE_KINDS:
        if not any(case_matches(case, {"kind": kind}) for case in manifest.get("cases") or []):
            problems.append(f"没有任何 case 覆盖 kind: {kind}")
    return problems


# ============================================================================
# PII 扫描
# ============================================================================


def pii_hits(text: str) -> list[dict[str, str]]:
    hits: list[dict[str, str]] = []
    for name, pattern in PII_PATTERNS:
        for match in pattern.finditer(text):
            hits.append({"pattern": name, "value": match.group(0)})
    return hits


def iter_pii_scan_files(root: Path | str) -> list[Path]:
    """需要扫描的提交文本文件（生成物目录与二进制文件不在其列）。"""

    base = golden_root(root)
    files: list[Path] = []
    for path in sorted(base.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(base)
        if rel.parts and rel.parts[0] == GENERATED_DIRNAME:
            continue
        if path.suffix.lower() in PII_SCAN_SUFFIXES:
            files.append(path)
    return files


def scan_committed_pii(root: Path | str | None = None) -> list[str]:
    problems: list[str] = []
    base = golden_root(root)
    for path in iter_pii_scan_files(root):
        text = lf_normalize(path.read_bytes()).decode("utf-8", errors="replace")
        for hit in pii_hits(text):
            problems.append(
                f"{path.relative_to(base)}: PII 命中 {hit['pattern']} -> {hit['value']}"
            )
    return problems


# ============================================================================
# 校验器
# ============================================================================


def _expect(case: Mapping[str, Any]) -> dict[str, Any]:
    expect = case.get("expect")
    return dict(expect) if isinstance(expect, Mapping) else {}


def _require_mapping(problems: list[str], value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        problems.append(f"{label} 必须是映射")
        return {}
    return dict(value)


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(SHA256_RE.match(value))


def validate_manifest(
    manifest: Mapping[str, Any],
    *,
    root: Path | str | None = None,
    check_files: bool = True,
) -> list[str]:
    """全量结构校验；返回问题列表（空列表 = 全部通过）。"""

    problems: list[str] = []
    problems.extend(_validate_top_level(manifest))

    cases = manifest.get("cases")
    if not isinstance(cases, list):
        return problems + ["cases 必须是列表"]

    ids = [str(case.get("id")) for case in cases if isinstance(case, Mapping)]
    if ids != sorted(ids):
        problems.append("cases 必须按 id 升序排列")
    if len(ids) != len(set(ids)):
        problems.append("case id 必须唯一")
    case_ids = set(ids)

    index = atomic_index(manifest)
    needs = global_need_index(manifest)

    for case in cases:
        if not isinstance(case, Mapping):
            problems.append("cases 存在非映射项")
            continue
        case_id = str(case.get("id") or "<missing>")
        problems.extend(_validate_case(case, index, needs, case_ids, root, check_files))

    problems.extend(validate_coverage(manifest))
    if check_files:
        problems.extend(_validate_shared_artifacts(manifest, root))
    return problems


def _validate_top_level(manifest: Mapping[str, Any]) -> list[str]:
    problems: list[str] = []
    if str(manifest.get("schema_version")) != SCHEMA_VERSION:
        problems.append(
            f"schema_version 必须是 {SCHEMA_VERSION}，实际 {manifest.get('schema_version')!r}"
        )
    generator_version = str(manifest.get("generator_version") or "")
    if not SEMVER_RE.match(generator_version):
        problems.append(f"generator_version 必须是 semver，实际 {generator_version!r}")
    policy = _require_mapping(problems, manifest.get("policy"), "policy")
    if policy.get("contains_pii_allowed") is not False:
        problems.append("policy.contains_pii_allowed 必须为 false")
    if policy.get("redaction_required_for_real") is not True:
        problems.append("policy.redaction_required_for_real 必须为 true")
    if str(policy.get("origin_default")) not in SOURCE_ORIGINS:
        problems.append(f"policy.origin_default 非法: {policy.get('origin_default')!r}")
    if not str(policy.get("license_default") or "").strip():
        problems.append("policy.license_default 不能为空")
    coverage = _require_mapping(problems, manifest.get("coverage"), "coverage")
    if not isinstance(coverage.get("dimensions"), list):
        problems.append("coverage.dimensions 必须是列表")
    return problems


def _validate_case(
    case: Mapping[str, Any],
    atomic_by_id: Mapping[str, Mapping[str, Any]],
    needs: Mapping[str, str],
    case_ids: set[str],
    root: Path | str | None,
    check_files: bool,
) -> list[str]:
    problems: list[str] = []
    case_id = str(case.get("id") or "")
    label = f"case[{case_id}]"
    if not CASE_ID_RE.match(case_id):
        problems.append(f"{label} id 不合规（须 kind.snake_case 形式）")
    kind = str(case.get("kind") or "")
    if kind not in CASE_KINDS:
        problems.append(f"{label} kind 非法: {kind!r}")
    elif not case_id.startswith(kind + "."):
        problems.append(f"{label} kind 与 id 首段不一致: kind={kind}")
    for field in ("title", "scenario"):
        if not str(case.get(field) or "").strip():
            problems.append(f"{label}.{field} 不能为空")
    tags = case.get("tags")
    if not isinstance(tags, list) or not tags:
        problems.append(f"{label}.tags 必须是非空列表")
        tags = []
    for tag in tags:
        if not SNAKE_RE.match(str(tag)):
            problems.append(f"{label}.tags 含非法标签: {tag!r}")
    if len(set(map(str, tags))) != len(tags):
        problems.append(f"{label}.tags 存在重复")

    problems.extend(_validate_live(case, label))

    sources = case.get("sources")
    if not isinstance(sources, list) or not sources:
        problems.append(f"{label}.sources 必须是非空列表")
        return problems
    source_ids: set[str] = set()
    for source in sources:
        if not isinstance(source, Mapping):
            problems.append(f"{label}.sources 存在非映射项")
            continue
        problems.extend(_validate_source(source, label, root, check_files))
        sid = str(source.get("id"))
        if sid in source_ids:
            problems.append(f"{label} source id 重复: {sid}")
        source_ids.add(sid)

    roles = {str(source.get("role")) for source in sources if isinstance(source, Mapping)}
    if kind == "rule":
        if "rule_document" not in roles:
            problems.append(f"{label} rule case 必须包含 rule_document 来源")
    elif roles - {"business_document"}:
        problems.append(f"{label} {kind} case 只允许 business_document 来源: {sorted(roles)}")

    expect = _expect(case)
    if kind == "rule":
        problems.extend(_validate_rule_expect(case, expect, sources, root, label))
    elif kind == "evidence":
        problems.extend(_validate_evidence_expect(expect, sources, root, label, needs))
    elif kind == "review":
        problems.extend(
            _validate_review_expect(expect, sources, atomic_by_id, label, case_id)
        )
    return problems


def _validate_live(case: Mapping[str, Any], label: str) -> list[str]:
    problems: list[str] = []
    live = case.get("live")
    if not isinstance(live, Mapping):
        return [f"{label}.live 必须是映射"]
    if not isinstance(live.get("required"), bool):
        problems.append(f"{label}.live.required 必须是布尔值")
    stages = live.get("stages")
    if not isinstance(stages, list) or not stages:
        problems.append(f"{label}.live.stages 必须是非空列表")
    else:
        for stage in stages:
            if not SNAKE_RE.match(str(stage)):
                problems.append(f"{label}.live.stages 含非法阶段: {stage!r}")
    model_class = str(live.get("model_class") or "")
    if model_class not in MODEL_CLASSES:
        problems.append(f"{label}.live.model_class 非法: {model_class!r}")
    requires = live.get("requires_capabilities")
    if not isinstance(requires, list):
        problems.append(f"{label}.live.requires_capabilities 必须是列表")
    else:
        for cap in requires:
            if not SNAKE_RE.match(str(cap)):
                problems.append(f"{label}.live.requires_capabilities 含非法能力: {cap!r}")
    return problems


def _validate_source(
    source: Mapping[str, Any], label: str, root: Path | str | None, check_files: bool
) -> list[str]:
    problems: list[str] = []
    sid = str(source.get("id") or "")
    tag = f"{label}.source[{sid}]"
    if not SOURCE_ID_RE.match(sid):
        problems.append(f"{tag} id 不合规（须 src.snake_case）")
    if source.get("role") not in SOURCE_ROLES:
        problems.append(f"{tag}.role 非法: {source.get('role')!r}")
    origin = source.get("origin")
    if origin not in SOURCE_ORIGINS:
        problems.append(f"{tag}.origin 非法: {origin!r}")
    if source.get("contains_pii") is not False:
        problems.append(f"{tag}.contains_pii 必须为 false（禁止提交客户机密）")
    if origin == "redacted_real" and source.get("committed") is not False:
        problems.append(f"{tag}.origin=redacted_real 必须 committed=false")
    if not str(source.get("license") or "").strip():
        problems.append(f"{tag}.license 不能为空")
    if str(source.get("media_type") or "").strip() == "":
        problems.append(f"{tag}.media_type 不能为空")
    render = source.get("render")
    if render not in RENDER_KINDS:
        problems.append(f"{tag}.render 非法: {render!r}")
    builder = str(source.get("builder") or "")
    if builder not in SOURCE_BUILDERS:
        problems.append(f"{tag}.builder 非法: {builder!r}")
    if not isinstance(source.get("committed"), bool):
        problems.append(f"{tag}.committed 必须是布尔值")
    if not isinstance(source.get("materialized"), bool):
        problems.append(f"{tag}.materialized 必须是布尔值")

    spec_ref = source.get("spec_ref")
    if not isinstance(spec_ref, Mapping) or not str(spec_ref.get("file") or "").strip():
        problems.append(f"{tag}.spec_ref 必须包含 file")
    else:
        spec_file = str(spec_ref.get("file"))
        if not str(spec_ref.get("doc") or "").strip():
            problems.append(f"{tag}.spec_ref 必须包含 doc")
        if check_files and not (golden_root(root) / spec_file).is_file():
            problems.append(f"{tag}.spec_ref.file 不存在: {spec_file}")

    if not isinstance(source.get("pages"), int) or int(source.get("pages") or 0) < 1:
        problems.append(f"{tag}.pages 必须是 ≥1 的整数")

    requires = source.get("requires")
    if not isinstance(requires, Mapping):
        problems.append(f"{tag}.requires 必须是映射")
    else:
        fonts = requires.get("fonts")
        if not isinstance(fonts, list):
            problems.append(f"{tag}.requires.fonts 必须是列表")
        else:
            for font in fonts:
                if str(font) != "cjk":
                    problems.append(f"{tag}.requires.fonts 只支持 cjk: {font!r}")
            if render in FONT_DEPENDENT_RENDERS and "cjk" not in map(str, fonts):
                problems.append(f"{tag} render={render} 必须声明 requires.fonts=[cjk]")

    if not _is_sha256(source.get("content_sha256")):
        problems.append(f"{tag}.content_sha256 必须是 64 位十六进制")
    params_sha = source.get("params_sha256")
    if params_sha is not None and not _is_sha256(params_sha):
        problems.append(f"{tag}.params_sha256 必须是 64 位十六进制或 null")
    if builder == "spec_render" and params_sha is None:
        problems.append(f"{tag} spec_render 必须提供 params_sha256")
    if builder == "committed_text" and params_sha is not None:
        problems.append(f"{tag} committed_text 不应提供 params_sha256")

    committed = bool(source.get("committed"))
    artifact_sha = source.get("artifact_sha256")
    if committed:
        if not str(source.get("artifact_path") or "").strip():
            problems.append(f"{tag} committed 必须提供 artifact_path")
        if not _is_sha256(artifact_sha):
            problems.append(f"{tag} committed 必须提供 artifact_sha256")
        if source.get("materialized") is not True:
            problems.append(f"{tag} committed 必须 materialized=true")
    elif artifact_sha is not None and not _is_sha256(artifact_sha):
        problems.append(f"{tag}.artifact_sha256 必须是 64 位十六进制或 null")
    if source.get("materialized") is False and artifact_sha is not None:
        problems.append(f"{tag} materialized=false 时 artifact_sha256 必须为 null")
    if render == "image" and int(source.get("pages") or 0) != 1:
        problems.append(f"{tag} render=image 时 pages 必须为 1")

    blocks = source.get("blocks")
    if blocks is not None:
        problems.extend(_validate_blocks(source, tag, root, check_files))
    if source.get("role") == "rule_document" and not blocks:
        problems.append(f"{tag} rule_document 必须声明 blocks（E2.2 来源覆盖门）")
    if source.get("role") == "business_document" and blocks:
        problems.append(f"{tag} business_document 不应声明 blocks")
    return problems


def _validate_blocks(
    source: Mapping[str, Any], tag: str, root: Path | str | None, check_files: bool
) -> list[str]:
    problems: list[str] = []
    blocks = source.get("blocks")
    if not isinstance(blocks, list):
        return [f"{tag}.blocks 必须是列表"]
    seen: set[str] = set()
    ids = {str(block.get("id")) for block in blocks if isinstance(block, Mapping)}
    for block in blocks:
        if not isinstance(block, Mapping):
            problems.append(f"{tag}.blocks 存在非映射项")
            continue
        bid = str(block.get("id") or "")
        if not BLOCK_ID_RE.match(bid):
            problems.append(f"{tag}.blocks id 不合规: {bid!r}")
        if bid in seen:
            problems.append(f"{tag}.blocks id 重复: {bid}")
        seen.add(bid)
        if str(block.get("destination")) not in SOURCE_BLOCK_DESTINATIONS:
            problems.append(f"{tag}.blocks[{bid}].destination 非法: {block.get('destination')!r}")
        if not str(block.get("locator") or "").strip():
            problems.append(f"{tag}.blocks[{bid}].locator 不能为空")
        if not _is_sha256(block.get("text_sha256")):
            problems.append(f"{tag}.blocks[{bid}].text_sha256 必须是 64 位十六进制")
        duplicate_of = block.get("duplicate_of")
        if duplicate_of is not None and str(duplicate_of) not in ids:
            problems.append(f"{tag}.blocks[{bid}].duplicate_of 未命中同源 block: {duplicate_of}")
        if check_files:
            try:
                actual = block_sha256(source, block, root)
            except (OSError, ValueError, KeyError) as exc:
                problems.append(f"{tag}.blocks[{bid}] locator 无法解析: {exc}")
                continue
            if actual != str(block.get("text_sha256")):
                problems.append(
                    f"{tag}.blocks[{bid}].text_sha256 与原文不一致（期望 {actual}）"
                )
    return problems


def _validate_rule_expect(
    case: Mapping[str, Any],
    expect: Mapping[str, Any],
    sources: Sequence[Any],
    root: Path | str | None,
    label: str,
) -> list[str]:
    problems: list[str] = []
    rule_sources = [s for s in sources if isinstance(s, Mapping) and s.get("role") == "rule_document"]
    source_map = {str(s.get("id")): dict(s) for s in sources if isinstance(s, Mapping)}

    coverage = expect.get("source_coverage")
    if not isinstance(coverage, Mapping):
        problems.append(f"{label}.expect.source_coverage 必须是映射")
    else:
        target = coverage.get("target_ratio")
        if not isinstance(target, (int, float)) or not 0 < float(target) <= 1:
            problems.append(f"{label}.source_coverage.target_ratio 必须在 (0,1]")
        computed = compute_source_coverage(case, root)
        for field in ("blocks_total", "blocks_covered"):
            if not isinstance(coverage.get(field), int) or int(coverage[field]) < 0:
                problems.append(f"{label}.source_coverage.{field} 必须是非负整数")
        if coverage.get("blocks_total") != computed["blocks_total"]:
            problems.append(
                f"{label}.source_coverage.blocks_total 与实际不符: "
                f"{coverage.get('blocks_total')} != {computed['blocks_total']}"
            )
        if coverage.get("blocks_covered") != computed["blocks_covered"]:
            problems.append(
                f"{label}.source_coverage.blocks_covered 与实际不符: "
                f"{coverage.get('blocks_covered')} != {computed['blocks_covered']}"
            )
        if sorted(map(str, coverage.get("uncovered_allowed") or [])) != computed["uncovered_allowed"]:
            problems.append(f"{label}.source_coverage.uncovered_allowed 与实际不符")
        if sorted(map(str, coverage.get("duplicate_blocks") or [])) != computed["duplicate_blocks"]:
            problems.append(f"{label}.source_coverage.duplicate_blocks 与实际不符")
        if computed["blocks_covered"] > computed["blocks_total"]:
            problems.append(f"{label} blocks_covered 不能大于 blocks_total")
        if isinstance(target, (int, float)):
            if float(target) == 1.0 and (
                computed["uncovered_allowed"] or computed["blocks_covered"] != computed["blocks_total"]
            ):
                problems.append(f"{label} target_ratio=1.0 时不得存在未覆盖 block")
            if computed["ratio"] + 1e-9 < float(target):
                problems.append(
                    f"{label} 来源覆盖率未达门: {computed['ratio']} < {float(target)}"
                )

    atomics = expect.get("atomic_rules")
    if not isinstance(atomics, list) or not atomics:
        problems.append(f"{label}.expect.atomic_rules 必须是非空列表")
    else:
        seen: set[str] = set()
        for atomic in atomics:
            if not isinstance(atomic, Mapping):
                problems.append(f"{label}.atomic_rules 存在非映射项")
                continue
            problems.extend(
                _validate_atomic(dict(atomic), label, source_map, rule_sources, root)
            )
            aid = str(atomic.get("atomic_id"))
            if aid in seen:
                problems.append(f"{label} atomic_id 重复: {aid}")
            seen.add(aid)

    findings = expect.get("findings")
    if not isinstance(findings, list):
        problems.append(f"{label}.expect.findings 必须是列表")
    else:
        for finding in findings:
            problems.extend(_validate_finding(finding, case, label))

    dedup = expect.get("dedup_conflict")
    if not isinstance(dedup, Mapping):
        problems.append(f"{label}.expect.dedup_conflict 必须是映射")
    else:
        atomic_ids = {
            str(item.get("atomic_id"))
            for item in atomics
            if isinstance(item, Mapping)
        } if isinstance(atomics, list) else set()
        problems.extend(_validate_dedup(dedup, label, atomic_ids))
    return problems


def _validate_atomic(
    atomic: dict[str, Any],
    label: str,
    source_map: Mapping[str, Mapping[str, Any]],
    rule_sources: Sequence[Mapping[str, Any]],
    root: Path | str | None,
) -> list[str]:
    problems: list[str] = []
    aid = str(atomic.get("atomic_id") or "")
    tag = f"{label}.atomic[{aid}]"
    if not ATOMIC_ID_RE.match(aid):
        problems.append(f"{tag} atomic_id 不合规")
    if not str(atomic.get("statement") or "").strip():
        problems.append(f"{tag}.statement 不能为空")

    refs = atomic.get("source_refs")
    if not isinstance(refs, list) or not refs:
        problems.append(f"{tag}.source_refs 不能为空（必须保留原文来源）")
    else:
        for ref in refs:
            if not isinstance(ref, Mapping):
                problems.append(f"{tag}.source_refs 存在非映射项")
                continue
            sid = str(ref.get("source"))
            block_id = str(ref.get("block"))
            source = source_map.get(sid)
            if source is None:
                problems.append(f"{tag}.source_refs.source 未命中 case 内来源: {sid}")
                continue
            blocks = source_block_index(source)
            if block_id not in blocks:
                problems.append(f"{tag}.source_refs.block 未命中: {sid}#{block_id}")
                continue
            if not _is_sha256(ref.get("text_sha256")):
                problems.append(f"{tag}.source_refs[{block_id}].text_sha256 必须是 64 位十六进制")
            elif source.get("materialized") is not False:
                try:
                    actual = block_sha256(source, blocks[block_id], root)
                except (OSError, ValueError, KeyError):
                    actual = None
                if actual and actual != str(ref.get("text_sha256")):
                    problems.append(
                        f"{tag}.source_refs[{block_id}].text_sha256 与原文不一致"
                    )

    subject = atomic.get("subject")
    if not isinstance(subject, Mapping) or not str(subject.get("object_type") or "").strip():
        problems.append(f"{tag}.subject.object_type 不能为空")
        subject = {}
    if subject.get("aggregate") is not None and str(subject.get("aggregate")) not in AGGREGATES:
        problems.append(f"{tag}.subject.aggregate 非法: {subject.get('aggregate')!r}")

    obligation = str(atomic.get("obligation") or "")
    if obligation not in OBLIGATIONS:
        problems.append(f"{tag}.obligation 非法: {obligation!r}")
    operator = atomic.get("operator")
    execution_hint = str(atomic.get("execution_hint") or "")
    if execution_hint not in EXECUTION_HINTS:
        problems.append(f"{tag}.execution_hint 非法: {execution_hint!r}")
    if obligation == "semantic":
        if execution_hint == "deterministic":
            problems.append(f"{tag} semantic obligation 不能是 deterministic")
        if operator not in (None, SEMANTIC_OPERATOR):
            problems.append(f"{tag} semantic obligation 的 operator 只能是 {SEMANTIC_OPERATOR}")
    else:
        if operator is None or str(operator) == "":
            problems.append(f"{tag}.operator 不能为空")
        elif str(operator) != SEMANTIC_OPERATOR and str(operator) not in OPERATORS:
            problems.append(f"{tag}.operator 不在通用 registry: {operator!r}")
        if execution_hint == "deterministic" and str(operator) == SEMANTIC_OPERATOR:
            problems.append(f"{tag} deterministic 不能使用 semantic operator")

    obj = atomic.get("object")
    if not isinstance(obj, Mapping):
        problems.append(f"{tag}.object 必须是映射")
        obj = {}
    if obligation == "compare":
        has_left = bool(str(subject.get("field") or "").strip() or str(subject.get("role") or "").strip())
        has_right = any(
            obj.get(key) not in (None, "", []) for key in ("field", "literal", "object_type", "role")
        )
        if not has_left:
            problems.append(f"{tag} compare 缺少 subject.field/role")
        if not has_right:
            problems.append(f"{tag} compare 缺少 object 侧")
        if str(operator) == SEMANTIC_OPERATOR:
            problems.append(f"{tag} compare 不允许 semantic operator")
    if obj.get("aggregate") is not None and str(obj.get("aggregate")) not in AGGREGATES:
        problems.append(f"{tag}.object.aggregate 非法: {obj.get('aggregate')!r}")

    quantifier = str(atomic.get("quantifier") or "")
    if quantifier not in QUANTIFIERS:
        problems.append(f"{tag}.quantifier 非法: {quantifier!r}")
    at_least_n = atomic.get("at_least_n")
    if quantifier == "at_least":
        if not isinstance(at_least_n, int) or at_least_n < 1:
            problems.append(f"{tag} quantifier=at_least 时必须给出 at_least_n ≥ 1")
    elif at_least_n is not None:
        problems.append(f"{tag} 仅 quantifier=at_least 时允许 at_least_n")

    group_id, group_kind = atomic.get("group_id"), atomic.get("group_kind")
    if (group_id is None) != (group_kind is None):
        problems.append(f"{tag} group_id/group_kind 必须成对出现")
    if group_id is not None and not GROUP_ID_RE.match(str(group_id)):
        problems.append(f"{tag}.group_id 不合规: {group_id!r}")
    if group_kind is not None and str(group_kind) not in GROUP_KINDS:
        problems.append(f"{tag}.group_kind 非法: {group_kind!r}")
    if group_kind == "at_least" and quantifier != "at_least":
        problems.append(f"{tag} group_kind=at_least 时 quantifier 必须是 at_least")

    for field in ("condition", "exceptions"):
        items = atomic.get(field)
        if not isinstance(items, list):
            problems.append(f"{tag}.{field} 必须是列表")
            continue
        for item in items:
            if not isinstance(item, Mapping) or not str(item.get("text") or "").strip():
                problems.append(f"{tag}.{field} 条目缺少 text")
                continue
            item_refs = item.get("source_refs")
            if not isinstance(item_refs, list) or not item_refs:
                problems.append(f"{tag}.{field} 条目必须带 source_refs")
                continue
            for ref in item_refs:
                sid = str(ref.get("source"))
                block_id = str(ref.get("block"))
                source = source_map.get(sid)
                if source is None or block_id not in source_block_index(source):
                    problems.append(f"{tag}.{field} source_refs 未命中: {sid}#{block_id}")
                elif not _is_sha256(ref.get("text_sha256")):
                    problems.append(f"{tag}.{field} source_refs 缺少 text_sha256")

    currency = atomic.get("currency")
    if currency is not None and not CURRENCY_RE.match(str(currency)):
        problems.append(f"{tag}.currency 必须是三字母代码: {currency!r}")
    unit = atomic.get("unit")
    if unit is not None and not str(unit).strip():
        problems.append(f"{tag}.unit 不能为空字符串")
    tolerance = atomic.get("tolerance")
    if tolerance is not None:
        if not isinstance(tolerance, Mapping):
            problems.append(f"{tag}.tolerance 必须是映射")
        else:
            if str(tolerance.get("type")) not in TOLERANCE_TYPES:
                problems.append(f"{tag}.tolerance.type 非法: {tolerance.get('type')!r}")
            value = tolerance.get("value")
            if not isinstance(value, (int, float)) or float(value) < 0:
                problems.append(f"{tag}.tolerance.value 必须是非负数")
            if str(tolerance.get("type")) == "relative" and isinstance(value, (int, float)) and float(value) > 1:
                problems.append(f"{tag}.tolerance.value 相对容差必须在 [0,1]")

    need_objs = atomic.get("evidence_requirements")
    if not isinstance(need_objs, list) or not need_objs:
        problems.append(f"{tag}.evidence_requirements 必须是非空列表")
    else:
        for need in need_objs:
            if not isinstance(need, Mapping):
                problems.append(f"{tag}.evidence_requirements 存在非映射项")
                continue
            if not NEED_ID_RE.match(str(need.get("need_id") or "")):
                problems.append(f"{tag}.evidence_requirements need_id 不合规: {need.get('need_id')!r}")
            if not str(need.get("object_type") or "").strip():
                problems.append(f"{tag}.evidence_requirements 缺少 object_type")
            if not str(need.get("field") or "").strip():
                problems.append(f"{tag}.evidence_requirements 缺少 field")
            if need.get("aggregate") is not None and str(need.get("aggregate")) not in AGGREGATES:
                problems.append(f"{tag}.evidence_requirements aggregate 非法")
    return problems


def _validate_finding(finding: Any, case: Mapping[str, Any], label: str) -> list[str]:
    if not isinstance(finding, Mapping):
        return [f"{label}.findings 存在非映射项"]
    problems: list[str] = []
    ftype = str(finding.get("type") or "")
    if ftype not in FINDING_TYPES:
        problems.append(f"{label}.findings type 不在词表: {ftype!r}")
    if str(finding.get("severity")) not in SEVERITIES:
        problems.append(f"{label}.findings[{ftype}].severity 非法")
    if not isinstance(finding.get("blocking"), bool):
        problems.append(f"{label}.findings[{ftype}].blocking 必须是布尔值")
    if str(finding.get("status")) not in FINDING_STATUSES:
        problems.append(f"{label}.findings[{ftype}].status 非法")
    if not str(finding.get("target_ref") or "").strip():
        problems.append(f"{label}.findings[{ftype}].target_ref 不能为空")
    if not REASON_CODE_RE.match(str(finding.get("reason_code") or "")):
        problems.append(f"{label}.findings[{ftype}].reason_code 必须是 snake_case")
    return problems


def _validate_dedup(
    dedup: Mapping[str, Any], label: str, atomic_ids: set[str]
) -> list[str]:
    problems: list[str] = []
    buckets: dict[str, set[tuple[str, str]]] = {}
    for field in ("duplicate_pairs", "distinct_pairs", "conflict_pairs"):
        pairs = dedup.get(field)
        if not isinstance(pairs, list):
            problems.append(f"{label}.dedup_conflict.{field} 必须是列表")
            continue
        bucket: set[tuple[str, str]] = set()
        for pair in pairs:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                problems.append(f"{label}.dedup_conflict.{field} 元素必须是二元组")
                continue
            left, right = str(pair[0]), str(pair[1])
            if left == right:
                problems.append(f"{label}.dedup_conflict.{field} 出现自反对: {left}")
            for side in (left, right):
                if atomic_ids and side not in atomic_ids:
                    problems.append(f"{label}.dedup_conflict.{field} 引用未知 atomic_id: {side}")
            key = tuple(sorted((left, right)))
            if key in bucket:
                problems.append(f"{label}.dedup_conflict.{field} 出现重复对: {key}")
            bucket.add(key)
        buckets[field] = bucket
    names = ("duplicate_pairs", "distinct_pairs", "conflict_pairs")
    for i, first in enumerate(names):
        for second in names[i + 1 :]:
            overlap = buckets.get(first, set()) & buckets.get(second, set())
            if overlap:
                problems.append(
                    f"{label}.dedup_conflict {first} 与 {second} 交叠: {sorted(overlap)}"
                )
    return problems


def _validate_evidence_expect(
    expect: Mapping[str, Any],
    sources: Sequence[Any],
    root: Path | str | None,
    label: str,
    rule_needs: Mapping[str, str],
) -> list[str]:
    problems: list[str] = []
    source_map = {str(s.get("id")): dict(s) for s in sources if isinstance(s, Mapping)}
    max_pages = max([int(s.get("pages") or 1) for s in source_map.values()] or [1])

    def _check_source_ref(holder: Mapping[str, Any], label2: str) -> None:
        sid = holder.get("source")
        if sid is None:
            return
        if str(sid) not in source_map:
            problems.append(f"{label2}.source 未命中 case 来源: {sid!r}")

    case_needs = expect.get("needs")
    local_needs: set[str] = set()
    if case_needs is not None:
        if not isinstance(case_needs, list):
            problems.append(f"{label}.expect.needs 必须是列表")
        else:
            for need_id in case_needs:
                if not NEED_ID_RE.match(str(need_id)):
                    problems.append(f"{label}.expect.needs 含非法 need_id: {need_id!r}")
                elif str(need_id) in local_needs:
                    problems.append(f"{label}.expect.needs 重复: {need_id}")
                else:
                    local_needs.add(str(need_id))
    known_needs = local_needs | set(rule_needs)
    pages = expect.get("pages")
    if not isinstance(pages, list) or not pages:
        problems.append(f"{label}.expect.pages 必须是非空列表")
    else:
        numbers: dict[str, set[int]] = {}
        for page in pages:
            if not isinstance(page, Mapping):
                problems.append(f"{label}.pages 存在非映射项")
                continue
            _check_source_ref(page, f"{label}.pages[{page.get('page')}]")
            number = page.get("page")
            if not isinstance(number, int) or number < 1:
                problems.append(f"{label}.pages[].page 必须是 ≥1 整数")
                continue
            bucket = numbers.setdefault(str(page.get("source") or "<case>"), set())
            if number in bucket:
                problems.append(
                    f"{label}.pages 同一来源页号重复: {page.get('source')}#{number}"
                )
            bucket.add(number)
            if str(page.get("render")) not in PAGE_RENDERS:
                problems.append(f"{label}.pages[{number}].render 非法")
            if str(page.get("expected")) not in PAGE_RENDERS:
                problems.append(f"{label}.pages[{number}].expected 非法")

    spans = expect.get("spans")
    if not isinstance(spans, list):
        problems.append(f"{label}.expect.spans 必须是列表")
    else:
        for span in spans:
            if not isinstance(span, Mapping):
                problems.append(f"{label}.spans 存在非映射项")
                continue
            _check_source_ref(span, f"{label}.spans[{span.get('text')!r}]")
            if not isinstance(span.get("page"), int) or int(span["page"]) < 1:
                problems.append(f"{label}.spans[].page 必须是 ≥1 整数")
            if str(span.get("kind")) not in SPAN_KINDS:
                problems.append(f"{label}.spans[].kind 非法: {span.get('kind')!r}")
            if not str(span.get("text") or "").strip():
                problems.append(f"{label}.spans[].text 不能为空")
            problems.extend(_validate_bbox(span, f"{label}.spans[{span.get('text')!r}]"))

    facts = expect.get("facts")
    if not isinstance(facts, list) or not facts:
        problems.append(f"{label}.expect.facts 必须是非空列表")
    else:
        for fact in facts:
            if isinstance(fact, Mapping):
                _check_source_ref(fact, f"{label}.facts[{fact.get('need_id')}]")
            problems.extend(_validate_fact(fact, label, max_pages))
            need_id = str((fact or {}).get("need_id") if isinstance(fact, Mapping) else "")
            if need_id and need_id not in known_needs:
                problems.append(
                    f"{label}.facts[{need_id}].need_id 既未在 rule case 声明，"
                    "也不在本 case 的 expect.needs 中"
                )

    tables = expect.get("tables")
    if not isinstance(tables, list):
        problems.append(f"{label}.expect.tables 必须是列表")
    else:
        sheet_catalog = _sheet_catalog(source_map, root)
        for table in tables:
            if not isinstance(table, Mapping):
                problems.append(f"{label}.tables 存在非映射项")
                continue
            _check_source_ref(table, f"{label}.tables")
            has_page = table.get("page") is not None
            has_sheet = table.get("sheet") is not None
            if has_page == has_sheet:
                problems.append(f"{label}.tables 必须且只能给 page 或 sheet 之一")
            if has_page and (not isinstance(table.get("page"), int) or int(table["page"]) < 1):
                problems.append(f"{label}.tables[].page 必须是 ≥1 整数")
            if has_sheet:
                sheet = str(table.get("sheet"))
                if sheet_catalog and sheet not in sheet_catalog:
                    problems.append(f"{label}.tables[].sheet 未在 spec 中定义: {sheet}")
                if not any(str(s.get("render")) == "xlsx" for s in source_map.values()):
                    problems.append(f"{label}.tables[].sheet 要求 case 内存在 xlsx 来源")
            for field in ("rows", "cols"):
                if not isinstance(table.get(field), int) or int(table[field]) < 1:
                    problems.append(f"{label}.tables[].{field} 必须是 ≥1 整数")
            if not isinstance(table.get("merged"), bool):
                problems.append(f"{label}.tables[].merged 必须是布尔值")

    anomalies = expect.get("quality_anomalies")
    if not isinstance(anomalies, list):
        problems.append(f"{label}.expect.quality_anomalies 必须是列表")
    else:
        for anomaly in anomalies:
            if not isinstance(anomaly, Mapping):
                problems.append(f"{label}.quality_anomalies 存在非映射项")
                continue
            if not REASON_CODE_RE.match(str(anomaly.get("code") or "")):
                problems.append(f"{label}.quality_anomalies[].code 必须是 snake_case")
            if anomaly.get("page") is not None and (
                not isinstance(anomaly.get("page"), int) or int(anomaly["page"]) < 1
            ):
                problems.append(f"{label}.quality_anomalies[].page 必须是 ≥1 整数或 null")
            if str(anomaly.get("severity")) not in SEVERITIES:
                problems.append(f"{label}.quality_anomalies[].severity 非法")

    legacy = expect.get("legacy_field_absence")
    if legacy is not None:
        if not isinstance(legacy, Mapping):
            problems.append(f"{label}.expect.legacy_field_absence 必须是映射")
        else:
            preset = legacy.get("document_type_preset_fields")
            absent = str(legacy.get("absent_field") or "")
            if not isinstance(preset, list) or not preset:
                problems.append(f"{label}.legacy_field_absence.document_type_preset_fields 必须是非空列表")
            elif absent in [str(item) for item in preset]:
                problems.append(f"{label}.legacy_field_absence.absent_field 不得出现在预设字段中")
            if not absent:
                problems.append(f"{label}.legacy_field_absence.absent_field 不能为空")
    return problems


def _validate_bbox(holder: Mapping[str, Any], label: str) -> list[str]:
    problems: list[str] = []
    bbox = holder.get("bbox")
    if bbox is not None:
        if (
            not isinstance(bbox, (list, tuple))
            or len(bbox) != 4
            or any(not isinstance(value, (int, float)) for value in bbox)
        ):
            problems.append(f"{label}.bbox 必须是 4 个数字")
        else:
            x0, y0, x1, y1 = (float(value) for value in bbox)
            if not (x0 < x1 and y0 < y1):
                problems.append(f"{label}.bbox 必须满足 x0<x1 且 y0<y1")
    tolerance = holder.get("bbox_tolerance")
    if tolerance is not None and (not isinstance(tolerance, (int, float)) or float(tolerance) < 0):
        problems.append(f"{label}.bbox_tolerance 必须是非负数")
    return problems


def _validate_fact(fact: Any, label: str, max_pages: int) -> list[str]:
    if not isinstance(fact, Mapping):
        return [f"{label}.facts 存在非映射项"]
    problems: list[str] = []
    need_id = str(fact.get("need_id") or "")
    if not NEED_ID_RE.match(need_id):
        problems.append(f"{label}.facts need_id 不合规: {need_id!r}")
    if not str(fact.get("object_type") or "").strip():
        problems.append(f"{label}.facts[{need_id}].object_type 不能为空")
    if not str(fact.get("field") or "").strip():
        problems.append(f"{label}.facts[{need_id}].field 不能为空")
    ftype = str(fact.get("type") or "")
    if ftype not in FACT_TYPES:
        problems.append(f"{label}.facts[{need_id}].type 非法: {ftype!r}")
    status = str(fact.get("status") or "")
    if status not in FACT_STATUSES:
        problems.append(f"{label}.facts[{need_id}].status 非法: {status!r}")
    page = fact.get("page")
    sheet = fact.get("sheet")
    if page is not None and (not isinstance(page, int) or page < 1 or page > max_pages):
        problems.append(f"{label}.facts[{need_id}].page 越界: {page!r}")
    if sheet is not None and not str(sheet).strip():
        problems.append(f"{label}.facts[{need_id}].sheet 不能为空串")
    raw = fact.get("raw")
    normalized = fact.get("normalized")
    if status in FACT_STATUSES_WITH_OBSERVATION:
        if not isinstance(page, int) and sheet is None:
            problems.append(
                f"{label}.facts[{need_id}] status={status} 必须给出 page 或 sheet"
            )
        if not str(raw or "").strip():
            problems.append(f"{label}.facts[{need_id}] status={status} 必须给出 raw")
        if not str(fact.get("span_text") or "").strip():
            problems.append(f"{label}.facts[{need_id}] status={status} 必须给出 span_text")
    if status == "present":
        if normalized in (None, "", {}):
            problems.append(f"{label}.facts[{need_id}] status=present 必须给出 normalized")
    currency = fact.get("currency")
    if ftype == "money":
        if not CURRENCY_RE.match(str(currency or "")):
            problems.append(f"{label}.facts[{need_id}] money 事实必须给出三字母 currency")
        if status == "present":
            problems.extend(_replay_money(fact, label, need_id))
    if ftype == "quantity" and not str(fact.get("unit") or "").strip():
        problems.append(f"{label}.facts[{need_id}] quantity 事实必须给出 unit")
    if currency is not None and not CURRENCY_RE.match(str(currency)):
        problems.append(f"{label}.facts[{need_id}].currency 必须是三字母代码")
    unit = fact.get("unit")
    if unit is not None and not str(unit).strip():
        problems.append(f"{label}.facts[{need_id}].unit 不能为空串")
    return problems


def _replay_money(fact: Mapping[str, Any], label: str, need_id: str) -> list[str]:
    """规范化可重放：raw 中必须能读到 normalized 的金额与币种。"""

    problems: list[str] = []
    normalized = fact.get("normalized")
    if not isinstance(normalized, Mapping):
        return problems
    amount = normalized.get("amount")
    currency = normalized.get("currency")
    raw = str(fact.get("raw") or "").replace(" ", "").replace("，", ",")
    if isinstance(amount, (int, float)):
        candidates = {f"{amount:,.2f}", f"{amount:.2f}", str(amount), f"{amount:,.2f}".rstrip("0").rstrip(".")}
        if not any(candidate in raw for candidate in candidates):
            problems.append(f"{label}.facts[{need_id}] normalized.amount 无法从 raw 重放")
    if currency and str(currency) not in raw.upper():
        problems.append(f"{label}.facts[{need_id}] normalized.currency 无法从 raw 重放")
    return problems


def _sheet_catalog(
    source_map: Mapping[str, Mapping[str, Any]], root: Path | str | None
) -> set[str]:
    catalog: set[str] = set()
    for source in source_map.values():
        if str(source.get("render")) != "xlsx" or not source_is_spec_driven(source):
            continue
        try:
            doc = source_spec_doc(source, root)
        except (OSError, ValueError, KeyError):
            continue
        for sheet in doc.get("sheets") or []:
            catalog.add(str(sheet.get("title")))
    return catalog


def _validate_review_expect(
    expect: Mapping[str, Any],
    sources: Sequence[Any],
    atomic_by_id: Mapping[str, Mapping[str, Any]],
    label: str,
    case_id: str,
) -> list[str]:
    problems: list[str] = []
    scenario = str(expect.get("evidence_scenario") or "")
    if scenario not in EVIDENCE_SCENARIOS:
        problems.append(f"{label}.expect.evidence_scenario 非法: {scenario!r}")

    source_map = {str(s.get("id")): dict(s) for s in sources if isinstance(s, Mapping)}
    documents = expect.get("documents")
    if not isinstance(documents, list) or not documents:
        problems.append(f"{label}.expect.documents 必须是非空列表")
        documents = []
    doc_ids: set[str] = set()
    referenced: set[str] = set()
    for doc in documents:
        if not isinstance(doc, Mapping):
            problems.append(f"{label}.documents 存在非映射项")
            continue
        doc_id = str(doc.get("id") or "")
        if not doc_id or doc_id in doc_ids:
            problems.append(f"{label}.documents id 缺失或重复: {doc_id!r}")
        doc_ids.add(doc_id)
        source_id = str(doc.get("source"))
        if source_id not in source_map:
            problems.append(f"{label}.documents[{doc_id}].source 未命中 case 来源: {source_id}")
        else:
            referenced.add(source_id)
        if not isinstance(doc.get("pages"), int) or int(doc["pages"]) < 1:
            problems.append(f"{label}.documents[{doc_id}].pages 必须是 ≥1 整数")
        if not isinstance(doc.get("present"), bool):
            problems.append(f"{label}.documents[{doc_id}].present 必须是布尔值")
        if str(doc.get("render")) not in RENDER_KINDS:
            problems.append(f"{label}.documents[{doc_id}].render 非法")
    orphans = set(source_map) - referenced
    if orphans:
        problems.append(f"{label} 存在未被 documents 引用的来源: {sorted(orphans)}")

    verdicts = expect.get("verdicts")
    if not isinstance(verdicts, list) or not verdicts:
        problems.append(f"{label}.expect.verdicts 必须是非空列表")
        verdicts = []
    verdict_states: list[str] = []
    required_citations = 0
    resolvable_citations = 0
    for verdict in verdicts:
        if not isinstance(verdict, Mapping):
            problems.append(f"{label}.verdicts 存在非映射项")
            continue
        atomic_ref = str(verdict.get("atomic_ref") or "")
        hit = _resolve_atomic_in(atomic_ref, atomic_by_id, case_id)
        if hit is None:
            problems.append(f"{label}.verdicts atomic_ref 未命中: {atomic_ref}")
        state = str(verdict.get("verdict") or "")
        verdict_states.append(state)
        if state not in VERDICTS:
            problems.append(f"{label}.verdicts[{atomic_ref}].verdict 非法: {state!r}")
        if not REASON_CODE_RE.match(str(verdict.get("reason_code") or "")):
            problems.append(f"{label}.verdicts[{atomic_ref}].reason_code 必须是 snake_case")
        citation = verdict.get("citation")
        if state == "fail":
            if not isinstance(citation, Mapping) or citation.get("required") is not True:
                problems.append(f"{label}.verdicts[{atomic_ref}] fail 必须带 citation.required=true")
        if citation is None:
            continue
        if not isinstance(citation, Mapping):
            problems.append(f"{label}.verdicts[{atomic_ref}].citation 必须是映射")
            continue
        if not isinstance(citation.get("required"), bool):
            problems.append(f"{label}.verdicts[{atomic_ref}].citation.required 必须是布尔值")
        ok = True
        source_id = str(citation.get("source"))
        if source_id not in source_map:
            problems.append(f"{label}.verdicts[{atomic_ref}].citation.source 未命中: {source_id}")
            ok = False
        if not isinstance(citation.get("page"), int) or int(citation["page"]) < 1:
            problems.append(f"{label}.verdicts[{atomic_ref}].citation.page 必须是 ≥1 整数")
            ok = False
        else:
            source = source_map.get(source_id) or {}
            if int(citation["page"]) > int(source.get("pages") or 1):
                problems.append(f"{label}.verdicts[{atomic_ref}].citation.page 超出文档页数")
                ok = False
        if not str(citation.get("span_text_contains") or "").strip():
            problems.append(f"{label}.verdicts[{atomic_ref}].citation 缺少 span_text_contains")
            ok = False
        if not str(citation.get("raw") or "").strip():
            problems.append(f"{label}.verdicts[{atomic_ref}].citation 缺少 raw")
            ok = False
        if str(citation.get("fact_status")) not in FACT_STATUSES:
            problems.append(f"{label}.verdicts[{atomic_ref}].citation.fact_status 非法")
            ok = False
        problems.extend(_validate_bbox(citation, f"{label}.verdicts[{atomic_ref}].citation"))
        if citation.get("required") is True:
            required_citations += 1
            if ok:
                resolvable_citations += 1

    metrics = expect.get("metrics")
    if not isinstance(metrics, Mapping):
        problems.append(f"{label}.expect.metrics 必须是映射")
    else:
        if metrics.get("unexpected_pass") != 0:
            problems.append(f"{label}.metrics.unexpected_pass 必须为 0")
        escalated = metrics.get("escalated_expected")
        if not isinstance(escalated, int) or escalated < 0:
            problems.append(f"{label}.metrics.escalated_expected 必须是非负整数")
        elif escalated != verdict_states.count("escalated"):
            problems.append(
                f"{label}.metrics.escalated_expected 与实际 escalated 数不符: "
                f"{escalated} != {verdict_states.count('escalated')}"
            )
        rate = metrics.get("citation_resolvable_rate")
        if rate != 1.0:
            problems.append(f"{label}.metrics.citation_resolvable_rate 必须为 1.0")
        elif required_citations and resolvable_citations != required_citations:
            problems.append(f"{label} 存在不可解析的必要 citation")
    return problems


def _resolve_atomic_in(
    ref: str, atomic_by_id: Mapping[str, Mapping[str, Any]], case_id: str
) -> dict[str, Any] | None:
    text = str(ref)
    if "#" in text:
        owner, _, atomic_id = text.partition("#")
        hit = atomic_by_id.get(atomic_id)
        if hit and str(hit.get("case")) == owner:
            return dict(hit)
        return None
    hit = atomic_by_id.get(text)
    if hit and str(hit.get("case")) == case_id:
        return dict(hit)
    return None


def _validate_shared_artifacts(manifest: Mapping[str, Any], root: Path | str | None) -> list[str]:
    """同一 (spec_file, doc) 在所有 case 中必须解析到同一份产物与同一组哈希。"""

    problems: list[str] = []
    seen: dict[str, dict[str, Any]] = {}
    for case in manifest.get("cases") or []:
        for source in case.get("sources") or []:
            if not isinstance(source, Mapping) or not source_is_spec_driven(source):
                continue
            ref = source.get("spec_ref") or {}
            key = f"{ref.get('file')}#{ref.get('doc')}"
            fingerprint = {
                "content_sha256": source.get("content_sha256"),
                "params_sha256": source.get("params_sha256"),
                "artifact_sha256": source.get("artifact_sha256"),
                "artifact_path": source.get("artifact_path"),
                "render": source.get("render"),
                "pages": source.get("pages"),
            }
            previous = seen.get(key)
            if previous is None:
                seen[key] = fingerprint
                continue
            for field, value in fingerprint.items():
                if previous.get(field) != value:
                    problems.append(
                        f"同一 spec 产物 {key} 在多处声明不一致: {field} "
                        f"{previous.get(field)!r} != {value!r}"
                    )
    return problems
