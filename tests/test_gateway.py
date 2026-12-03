"""Text2SQL 语义网关单元测试：覆盖 schema 注册、语义映射、NL 解析、
参数化 SQL、危险拦截、字段校验等核心环节。

运行：python -m unittest discover -s tests -v
"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from src.gateway import (  # noqa: E402
    Column,
    MetricDef,
    NLParser,
    QueryValidator,
    SQLBuilder,
    SQLPlan,
    SafetyGuard,
    SchemaRegistry,
    SemanticLayer,
    SemanticTerm,
    DimensionSlot,
    build_demo_gateway,
)


class TestSchemaRegistry(unittest.TestCase):
    def setUp(self):
        self.registry = SchemaRegistry()
        self.registry.register_table(
            "sales.orders",
            [("id", "BIGINT", "订单ID"), ("amount", "DECIMAL", "金额")],
            alias="o",
        )

    def test_register_table_and_alias(self):
        self.assertIsNotNone(self.registry.get_table("sales.orders"))
        self.assertIsNotNone(self.registry.get_table("o"))
        self.assertEqual(
            self.registry.get_table("o").column_names(), {"id", "amount"}
        )

    def test_register_metric_yaml_style(self):
        self.registry.register_metric("gmv", "SUM(o.amount)", "sales.orders", "成交总额")
        yaml = self.registry.metrics_yaml_style()
        self.assertIn("metrics:", yaml)
        self.assertIn("SUM(o.amount)", yaml)
        self.assertIsNotNone(self.registry.get_metric("gmv"))

    def test_register_invalid_table(self):
        with self.assertRaises(ValueError):
            self.registry.register_table("bad-table", [("id", "INT", "")])

    def test_metric_unknown_table(self):
        with self.assertRaises(ValueError):
            self.registry.register_metric("x", "SUM(a)", "not.exist")


class TestSemanticLayer(unittest.TestCase):
    def setUp(self):
        self.semantic = SemanticLayer(
            terms=[SemanticTerm("GMV", "gmv", ["成交总额", "gmv"])],
            dimensions=[
                DimensionSlot("region", "r.region_name", ["华东", "华南"], ["地区"])
            ],
        )

    def test_resolve_metric_alias(self):
        self.assertEqual(self.semantic.resolve_metric("查询成交总额"), "gmv")
        self.assertEqual(self.semantic.resolve_metric("统计GMV"), "gmv")

    def test_normalize_value(self):
        self.assertEqual(self.semantic.normalize_value("华东区"), "华东")
        self.assertEqual(self.semantic.normalize_value("华南地区"), "华南")
        self.assertIsNone(self.semantic.normalize_value("火星"))

    def test_find_dimension_value(self):
        self.assertEqual(
            self.semantic.find_dimension_value("华东区GMV"), ("region", "华东")
        )


class TestNLParser(unittest.TestCase):
    def setUp(self):
        self.gw = build_demo_gateway()

    def test_parse_year_and_metric(self):
        parsed = self.gw.parser.parse("查询2025年订单数")
        self.assertEqual(parsed.metric, "order_cnt")
        self.assertEqual(parsed.filters["year"], 2025)

    def test_parse_year_month_region(self):
        parsed = self.gw.parser.parse("查询2025年3月华东区GMV")
        self.assertEqual(parsed.metric, "gmv")
        self.assertEqual(parsed.filters["year"], 2025)
        self.assertEqual(parsed.filters["month"], 3)
        self.assertEqual(parsed.filters["region"], "华东")

    def test_parse_dimension_keyword(self):
        parsed = self.gw.parser.parse("按地区统计GMV")
        self.assertIn("region", parsed.dimensions)

    def test_parse_empty_or_unknown(self):
        with self.assertRaises(ValueError):
            self.gw.parser.parse("")
        with self.assertRaises(ValueError):
            self.gw.parser.parse("查询天气怎么样")


class TestSQLBuilder(unittest.TestCase):
    def setUp(self):
        self.gw = build_demo_gateway()

    def test_parameterized_sql(self):
        plan = self.gw.run("查询2025年华东区GMV")
        self.assertIn("?", plan.sql)
        self.assertIn(2025, plan.params)
        self.assertIn("华东", plan.params)
        self.assertNotIn("2025", plan.sql.split("--")[0])  # 年份未硬编码进 SQL
        self.assertIn("SUM(o.amount)", plan.sql)

    def test_group_by_dimension(self):
        plan = self.gw.run("按地区统计2025年订单数")
        self.assertIn("GROUP BY", plan.sql)
        self.assertIn("r.region_name", plan.sql)

    def test_no_params_when_no_filter(self):
        parsed = self.gw.parser.parse("查询GMV")
        plan = SQLBuilder(self.gw.registry).build(parsed)
        self.assertEqual(plan.params, [])
        self.assertNotIn("WHERE", plan.sql)


class TestSafetyGuard(unittest.TestCase):
    def setUp(self):
        self.gw = build_demo_gateway()

    def _assert_blocked(self, sql: str):
        with self.assertRaises(PermissionError):
            self.gw.guard.check(SQLPlan(sql, [], "gmv", []))

    def test_block_drop_and_delete(self):
        self._assert_blocked("DROP TABLE sales.orders")
        self._assert_blocked("DELETE FROM sales.orders WHERE id = 1")

    def test_block_comment_injection(self):
        self._assert_blocked("SELECT 1 -- malicious")

    def test_block_stacked_query(self):
        self._assert_blocked("SELECT 1; DROP TABLE sales.orders")

    def test_block_full_table_scan(self):
        self._assert_blocked("SELECT * FROM sales.orders")

    def test_block_table_not_whitelisted(self):
        self._assert_blocked("SELECT SUM(amount) FROM secret.users")

    def test_valid_plan_passes(self):
        plan = self.gw.run("查询2025年GMV")
        self.gw.guard.check(plan)  # 不抛异常即通过


class TestQueryValidator(unittest.TestCase):
    def setUp(self):
        self.gw = build_demo_gateway()

    def test_valid_sql(self):
        plan = self.gw.run("查询2025年华东区GMV")
        self.assertEqual(self.gw.validator.validate(plan), [])

    def test_invalid_column(self):
        bad = SQLPlan(
            "SELECT SUM(o.not_exist) FROM sales.orders AS o", [], "gmv", []
        )
        problems = self.gw.validator.validate(bad)
        self.assertTrue(any("not_exist" in p for p in problems))

    def test_invalid_table(self):
        bad = SQLPlan(
            "SELECT SUM(o.amount) FROM sales.ghost AS o", [], "gmv", []
        )
        problems = self.gw.validator.validate(bad)
        self.assertTrue(any("ghost" in p for p in problems))


class TestEndToEnd(unittest.TestCase):
    def test_gateway_pipeline(self):
        gw = build_demo_gateway()
        plan = gw.run("查询2025年华北地区客单价")
        self.assertIn("avg_order", plan.sql)
        self.assertEqual(plan.params, [2025, "华北"])
        self.assertEqual(gw.validator.validate(plan), [])

    def test_dataclass_types(self):
        self.assertIsInstance(Column("a", "INT"), Column)
        self.assertIsInstance(MetricDef("m", "SUM(a)", "t"), MetricDef)
        self.assertIsInstance(SQLPlan("SELECT 1", [], "m", []), SQLPlan)


if __name__ == "__main__":
    unittest.main()
