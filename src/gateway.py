"""Text2SQL 语义网关核心：Schema 注册 / 语义映射 / NL 解析 / 参数化 SQL / 安全校验 / 字段校验。

借鉴 ChatBI、DatI 等数据分析 Agent 的「语义层 + 参数化 SQL + 安全校验」思想：
让大模型/用户只接触业务术语，由语义层翻译成受控的物理字段，再由 SQLBuilder
生成带占位符的参数化 SQL，最后经过 SafetyGuard 与 QueryValidator 双闸门才放行。

全部使用 Python 标准库，逻辑真实可运行，不依赖任何数据库或第三方包。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any


@dataclass
class Column:
    """物理字段定义：名称 / 类型 / 说明 / 可选枚举值。"""

    name: str
    dtype: str
    comment: str = ""
    values: list[str] = field(default_factory=list)


@dataclass
class TableSchema:
    """一张可查询的物理表及其字段。"""

    name: str
    columns: list[Column] = field(default_factory=list)

    def column_names(self) -> set[str]:
        return {c.name for c in self.columns}

    def has_column(self, col: str) -> bool:
        """支持 `字段` 与 `别名.字段` 两种写法。"""
        bare = col.split(".")[-1]
        return bare in self.column_names()


@dataclass
class MetricDef:
    """指标定义，等价于 metrics.yaml 里的一条记录。"""

    name: str
    expr: str                       # 聚合表达式，如 SUM(o.amount)
    table: str                      # 指标所在主表
    description: str = ""


@dataclass
class DimensionSlot:
    """语义槽：业务术语 -> 物理字段 + 可选枚举值 + 触发词。"""

    name: str
    field: str                      # 物理字段（可带表别名）
    values: list[str] = field(default_factory=list)
    hints: list[str] = field(default_factory=list)


@dataclass
class SemanticTerm:
    """业务术语 -> 指标（如 GMV -> sum(order.amount)）。"""

    term: str
    metric: str
    aliases: list[str] = field(default_factory=list)

    def matches(self, text: str) -> bool:
        return any(k and k in text for k in [self.term, *self.aliases])


class SchemaRegistry:
    """Schema 注册表：登记可查询的表、字段与 metrics.yaml 风格指标。

    关键约束：任何未登记的表/字段都不允许出现在最终 SQL 中，
    这是防止 SQL 注入与误查的第一道防线。
    """

    def __init__(self) -> None:
        self._tables: dict[str, TableSchema] = {}
        self._metrics: dict[str, MetricDef] = {}
        self._aliases: dict[str, str] = {}

    def register_table(
        self,
        name: str,
        columns: list[tuple[str, str, str] | Column],
        alias: str | None = None,
    ) -> TableSchema:
        """注册一张表。columns 支持 (名称, 类型, 说明) 元组或 Column 对象。"""
        if not name or not re.fullmatch(r"[a-zA-Z_][\w.]*", name):
            raise ValueError(f"非法表名: {name}")
        col_objs: list[Column] = []
        for c in columns:
            if isinstance(c, Column):
                col_objs.append(c)
            else:
                if len(c) == 3:
                    col_objs.append(Column(c[0], c[1], c[2]))
                elif len(c) == 4:
                    # 支持 4 元组：(名称, 类型, 说明, 枚举值)
                    col_objs.append(Column(c[0], c[1], c[2], list(c[3])))
                else:
                    raise ValueError("字段定义必须是 (名称, 类型, 说明[, 枚举值])")
        if not col_objs:
            raise ValueError(f"表 {name} 至少需要一个字段")
        schema = TableSchema(name, col_objs)
        self._tables[name] = schema
        if alias:
            self._aliases[alias] = name
        return schema

    def register_metric(
        self, name: str, expr: str, table: str, description: str = ""
    ) -> MetricDef:
        if table not in self._tables:
            raise ValueError(f"指标 {name} 引用了未注册表: {table}")
        metric = MetricDef(name, expr, table, description)
        self._metrics[name] = metric
        return metric

    def get_table(self, name: str) -> TableSchema | None:
        resolved = self._aliases.get(name, name)
        return self._tables.get(resolved)

    def get_metric(self, name: str) -> MetricDef | None:
        return self._metrics.get(name)

    def table_names(self) -> set[str]:
        return set(self._tables) | set(self._aliases)

    def metrics_yaml_style(self) -> str:
        """以 metrics.yaml 风格导出指标定义，便于审阅与版本管理。"""
        lines = ["metrics:"]
        for name, m in self._metrics.items():
            lines.append(f"  {name}:")
            lines.append(f"    expr: '{m.expr}'")
            lines.append(f"    table: {m.table}")
            if m.description:
                lines.append(f"    description: '{m.description}'")
        return "\n".join(lines)


class SemanticLayer:
    """语义层：把自然语言术语映射到物理字段/指标，并提供枚举值归一。"""

    def __init__(
        self,
        terms: list[SemanticTerm] | None = None,
        dimensions: list[DimensionSlot] | None = None,
    ) -> None:
        self.terms = terms or []
        self.dimensions = dimensions or []

    def resolve_metric(self, text: str) -> str | None:
        """在输入文本里查找业务术语，返回标准指标名。"""
        for t in self.terms:
            if t.matches(text):
                return t.metric
        return None

    def normalize_value(self, raw: str) -> str | None:
        """把用户写法（如「华东区」「华北地区」）归一为字典枚举值。"""
        cleaned = raw.strip()
        for slot in self.dimensions:
            for val in slot.values:
                if cleaned == val or cleaned == val + "区" or cleaned == val + "地区":
                    return val
        return None

    def find_dimension_value(self, text: str) -> tuple[str | None, str | None]:
        """从文本中找出 (维度槽名, 枚举值)。"""
        for slot in self.dimensions:
            # 提示词或枚举值本身出现在文本里都算命中（如「华东区」只含枚举值「华东」）
            triggers = list(slot.hints) + list(slot.values)
            if not any(h in text for h in triggers):
                continue
            for val in slot.values:
                for cand in (val + "区", val + "地区", val):
                    if cand in text:
                        return slot.name, val
        return None, None


@dataclass
class ParsedQuery:
    """自然语言解析结果：指标 + 维度 + 过滤条件。"""

    metric: str
    dimensions: list[str] = field(default_factory=list)
    filters: dict[str, Any] = field(default_factory=dict)
    raw: str = ""

    def describe(self) -> str:
        return (
            f"指标={self.metric}, 维度={self.dimensions or ['整体']}, "
            f"过滤={self.filters or {}}"
        )


class NLParser:
    """自然语言解析器：识别指标、时间范围、维度与枚举过滤。

    采用确定性的规则匹配而非调用大模型，输出稳定、可断言、可测试。
    """

    def __init__(self, registry: SchemaRegistry, semantic: SemanticLayer) -> None:
        self.registry = registry
        self.semantic = semantic

    def parse(self, text: str) -> ParsedQuery:
        if not text or not text.strip():
            raise ValueError("查询语句不能为空")
        metric = self.semantic.resolve_metric(text)
        if metric is None or self.registry.get_metric(metric) is None:
            raise ValueError(f"无法识别指标，请检查术语。原始输入: {text}")

        parsed = ParsedQuery(metric=metric, raw=text)

        # 时间解析：支持「2025年」「2025年3月」等写法
        m = re.search(r"(20\d{2})年\s*(\d{1,2})月", text)
        if m:
            parsed.filters["year"] = int(m.group(1))
            parsed.filters["month"] = int(m.group(2))
        else:
            m = re.search(r"(20\d{2})年", text)
            if m:
                parsed.filters["year"] = int(m.group(1))

        # 维度/枚举解析：如「华东区」→ region = 华东
        slot, val = self.semantic.find_dimension_value(text)
        if slot and val:
            parsed.filters[slot] = val

        # 显式维度关键词：如「按地区」「分地区」
        if re.search(r"按(地区|区域)|分(地区|区域)|各(地区|区域)", text):
            if "region" not in parsed.dimensions:
                parsed.dimensions.append("region")
        return parsed


@dataclass
class SQLPlan:
    """生成的参数化 SQL 与参数列表。"""

    sql: str
    params: list[Any]
    metric: str
    dimensions: list[str]

    def as_dict(self) -> dict[str, Any]:
        return {
            "sql": self.sql,
            "params": self.params,
            "metric": self.metric,
            "dimensions": self.dimensions,
        }


class SQLBuilder:
    """参数化 SQL 生成器：所有值一律用 `?` 占位符，绝不拼接进 SQL 文本。

    这是防注入的核心——即使用户输入里带引号或 SQL 关键字，也只会作为参数值传给驱动。
    """

    # 语义维度槽名 -> 物理字段
    DIMENSION_FIELD = {
        "region": "r.region_name",
        "category": "o.category",
    }

    # 过滤键 -> (物理字段, 值转换)
    FILTER_FIELD = {
        "region": ("r.region_name", str),
        "category": ("o.category", str),
        "year": ("o.order_year", int),
        "month": ("o.order_month", int),
    }

    def __init__(self, registry: SchemaRegistry) -> None:
        self.registry = registry

    def build(self, parsed: ParsedQuery) -> SQLPlan:
        metric = self.registry.get_metric(parsed.metric)
        if metric is None:
            raise ValueError(f"未登记的指标: {parsed.metric}")

        select_parts = [f"{metric.expr} AS \"{metric.name}\""]
        for dim in parsed.dimensions:
            if dim in self.DIMENSION_FIELD:
                select_parts.append(f"{self.DIMENSION_FIELD[dim]} AS \"{dim}\"")

        sql_parts = [
            f"SELECT {', '.join(select_parts)}",
            "FROM sales.orders AS o",
            "JOIN dim.regions AS r ON o.region_id = r.id",
        ]

        params: list[Any] = []
        conditions: list[str] = []
        for key, val in parsed.filters.items():
            if key not in self.FILTER_FIELD:
                continue  # 未知过滤键直接忽略，避免拼入不可控内容
            col, converter = self.FILTER_FIELD[key]
            conditions.append(f"{col} = ?")
            params.append(converter(val))
        if conditions:
            sql_parts.append("WHERE " + " AND ".join(conditions))

        if parsed.dimensions:
            group_cols = [
                self.DIMENSION_FIELD[d]
                for d in parsed.dimensions
                if d in self.DIMENSION_FIELD
            ]
            if group_cols:
                sql_parts.append("GROUP BY " + ", ".join(group_cols))

        return SQLPlan(
            sql="\n".join(sql_parts),
            params=params,
            metric=metric.name,
            dimensions=list(parsed.dimensions),
        )


class SafetyGuard:
    """安全闸门：阻止危险操作、注入痕迹与无 WHERE 全表扫描，并校验表白名单。"""

    DANGEROUS = re.compile(
        r"\b(DROP|DELETE|TRUNCATE|ALTER|INSERT|UPDATE|GRANT|REVOKE|EXEC)\b",
        re.IGNORECASE,
    )
    COMMENT_PATTERN = re.compile(r"(--|/\*|\*/|#)")
    STACKED_PATTERN = re.compile(r";")
    TABLE_PATTERN = re.compile(r"\b(?:FROM|JOIN)\s+([a-zA-Z_][\w.]*)", re.IGNORECASE)

    def __init__(self, registry: SchemaRegistry, max_rows: int = 10000) -> None:
        self.registry = registry
        self.max_rows = max_rows

    def check(self, plan: SQLPlan) -> None:
        """不通过则抛 PermissionError，通过则无返回值。"""
        sql = plan.sql
        if self.DANGEROUS.search(sql):
            raise PermissionError("危险操作被拦截：检测到 DDL/DML 关键字")
        if self.COMMENT_PATTERN.search(sql):
            raise PermissionError("注入痕迹被拦截：SQL 中出现注释符")
        if self.STACKED_PATTERN.search(sql):
            raise PermissionError("堆叠查询被拦截：禁止多条 SQL 拼接")
        if re.search(r"\bSELECT\s+\*", sql, re.IGNORECASE) and "WHERE" not in sql.upper():
            raise PermissionError("全表扫描被拦截：SELECT * 必须带 WHERE 条件")
        for tbl in self.TABLE_PATTERN.findall(sql):
            if tbl.lower() in {"as", "on"}:
                continue
            if self.registry.get_table(tbl) is None:
                raise PermissionError(f"表不在白名单中: {tbl}")
        if self.max_rows <= 0:
            raise PermissionError("最大返回行数配置非法")


class QueryValidator:
    """查询校验器：检查 SQL 里引用的表/字段是否都已在 Schema 中登记。"""

    def __init__(self, registry: SchemaRegistry) -> None:
        self.registry = registry

    def validate(self, plan: SQLPlan) -> list[str]:
        """返回问题列表；为空表示校验通过。"""
        problems: list[str] = []
        sql = plan.sql
        from_clause = re.search(
            r"\bFROM\s+([a-zA-Z_][\w.]*)(?:\s+AS)?\s+(\w+)", sql, re.IGNORECASE
        )
        alias_to_table: dict[str, str] = {}
        if from_clause:
            alias_to_table[from_clause.group(2).lower()] = from_clause.group(1)
        for m in re.finditer(
            r"\bJOIN\s+([a-zA-Z_][\w.]*)(?:\s+AS)?\s+(\w+)\s+ON",
            sql,
            re.IGNORECASE,
        ):
            alias_to_table[m.group(2).lower()] = m.group(1)

        for tbl in SafetyGuard.TABLE_PATTERN.findall(sql):
            if tbl.lower() in {"as", "on"}:
                continue
            if self.registry.get_table(tbl) is None:
                problems.append(f"未登记表: {tbl}")

        # 校验 `别名.字段` 形式的列引用
        for alias, col in re.findall(r"\b(\w+)\.(\w+)\b", sql):
            if alias.lower() not in alias_to_table:
                continue
            if alias.lower() == "as":
                continue
            table = self.registry.get_table(alias_to_table[alias.lower()])
            if table and not table.has_column(col):
                problems.append(f"字段 {col} 不存在于表 {table.name}")
        return problems


class Text2SQLGateway:
    """端到端语义网关：自然语言 -> 解析 -> 参数化 SQL -> 双重校验。"""

    def __init__(
        self, registry: SchemaRegistry, semantic: SemanticLayer, max_rows: int = 10000
    ) -> None:
        self.registry = registry
        self.semantic = semantic
        self.parser = NLParser(registry, semantic)
        self.builder = SQLBuilder(registry)
        self.guard = SafetyGuard(registry, max_rows)
        self.validator = QueryValidator(registry)

    def run(self, text: str) -> SQLPlan:
        parsed = self.parser.parse(text)
        plan = self.builder.build(parsed)
        self.guard.check(plan)                       # 第一道闸门：安全
        problems = self.validator.validate(plan)     # 第二道闸门：字段/表存在性
        if problems:
            raise ValueError("查询校验失败: " + "; ".join(problems))
        return plan


def build_demo_gateway() -> Text2SQLGateway:
    """构造电商订单场景的 Schema + 语义层（CLI 演示与测试共用）。"""
    registry = SchemaRegistry()
    registry.register_table(
        "sales.orders",
        [
            ("id", "BIGINT", "订单ID"),
            ("amount", "DECIMAL", "订单金额（元）"),
            ("region_id", "INT", "地区ID"),
            ("category", "VARCHAR", "品类"),
            ("order_year", "INT", "订单年份"),
            ("order_month", "INT", "订单月份"),
        ],
        alias="o",
    )
    registry.register_table(
        "dim.regions",
        [
            ("id", "INT", "地区ID"),
            ("region_name", "VARCHAR", "地区名称", ["华东", "华南", "华北"]),
        ],
        alias="r",
    )
    # metrics.yaml 风格指标定义
    registry.register_metric("gmv", "SUM(o.amount)", "sales.orders", "成交总额")
    registry.register_metric("order_cnt", "COUNT(o.id)", "sales.orders", "订单数")
    registry.register_metric("avg_order", "AVG(o.amount)", "sales.orders", "客单价")

    semantic = SemanticLayer(
        terms=[
            SemanticTerm("GMV", "gmv", ["成交总额", "交易额", "销售额", "gmv"]),
            SemanticTerm("订单数", "order_cnt", ["订单量", "单量"]),
            SemanticTerm("客单价", "avg_order", ["平均订单金额"]),
        ],
        dimensions=[
            DimensionSlot(
                "region", "r.region_name", ["华东", "华南", "华北"], ["地区", "区域"]
            )
        ],
    )
    return Text2SQLGateway(registry, semantic)
