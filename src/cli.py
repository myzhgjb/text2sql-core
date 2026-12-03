"""CLI 演示入口：一条命令展示 Text2SQL 语义网关的完整链路。

用法：
  python -m src.cli demo     # 跑完整演示（注册 → 解析 → 参数化SQL → 安全校验）
  python -m src.cli metrics  # 打印 metrics.yaml 风格的指标定义
"""

from __future__ import annotations

import sys

from .gateway import (
    SQLBuilder,
    SafetyGuard,
    build_demo_gateway,
)


def _banner(title: str) -> None:
    print("\n" + "=" * 68)
    print(title)
    print("=" * 68)


def demo() -> None:
    gw = build_demo_gateway()
    _banner("Text2SQL 语义网关 — 核心能力演示")

    # 1) Schema 与语义层注册情况
    print("\n[1] 已注册 Schema（表名 / 字段 / 类型）")
    print("  sales.orders :", ", ".join(
        f"{c.name}({c.dtype})" for c in gw.registry.get_table("sales.orders").columns
    ))
    print("  dim.regions  :", ", ".join(
        f"{c.name}({c.dtype})" for c in gw.registry.get_table("dim.regions").columns
    ))
    print("  指标定义（metrics.yaml 风格）:")
    for line in gw.registry.metrics_yaml_style().splitlines():
        print("   ", line)

    # 2) 三条自然语言查询 -> 参数化 SQL -> 安全校验
    queries = [
        "查询2025年华东区GMV",
        "按地区统计2025年订单数",
        "查询2025年3月华南地区客单价",
    ]
    print("\n[2] 自然语言 -> 解析 -> 参数化 SQL -> 双重校验")
    for q in queries:
        parsed = gw.parser.parse(q)
        print(f"\n  问句: {q}")
        print(f"  解析: {parsed.describe()}")
        plan = gw.run(q)
        print("  SQL :")
        for line in plan.sql.splitlines():
            print("     ", line)
        print(f"  参数: {plan.params}   (全部用 ? 占位符，无字符串拼接)")
        gw.guard.check(plan)
        problems = gw.validator.validate(plan)
        print(f"  安全校验: 通过    字段校验: {'通过' if not problems else problems}")

    # 3) 安全闸门：危险操作拦截
    print("\n[3] 安全闸门：危险操作与注入拦截")
    from .gateway import SQLPlan

    dangerous = [
        SQLPlan("DROP TABLE sales.orders", [], "gmv", []),
        SQLPlan("DELETE FROM sales.orders", [], "gmv", []),
        SQLPlan("SELECT * FROM sales.orders", [], "gmv", []),
        SQLPlan("SELECT SUM(o.amount) FROM evil.orders AS o", [], "gmv", []),
    ]
    for plan in dangerous:
        try:
            gw.guard.check(plan)
            print(f"  [未拦截] {plan.sql}")
        except PermissionError as exc:
            print(f"  [已拦截] {plan.sql:<48} -> {exc}")

    # 4) 字段校验：未登记字段会被 validator 抓出
    print("\n[4] 字段校验：引用不存在字段")
    bad = SQLPlan(
        "SELECT SUM(o.not_exist) FROM sales.orders AS o", [], "gmv", []
    )
    print("  SQL:", bad.sql)
    print("  校验结果:", gw.validator.validate(bad))

    print("\n演示完成：全部 SQL 均由占位符传参，且通过表白名单 + 字段存在性双重校验。")


def metrics() -> None:
    gw = build_demo_gateway()
    print(gw.registry.metrics_yaml_style())


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else "demo"
    if cmd == "demo":
        demo()
    elif cmd == "metrics":
        metrics()
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
