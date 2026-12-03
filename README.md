# text2sql-core — Text2SQL 语义网关（核心功能精简实现）

> 用 Python 标准库实现一套「语义层 + 参数化 SQL + 双重校验」的 Text2SQL 网关。
> 零第三方依赖、零数据库、开箱即跑。

## 一、它解决什么问题

直接让大模型把自然语言翻译成 SQL 有三大风险：**业务术语对不上物理字段**、**值被拼接进 SQL 造成注入**、**生成的 SQL 引用了不存在的表/字段**。

本项目借鉴 **ChatBI / DatI 等数据分析 Agent 的语义层思想**（也参考了各主流 Text2SQL 方案的「受控生成」路线），把生成过程拆成可审计的六段流水线：

| 痛点 | 本项目的解法 |
| --- | --- |
| "GMV" 不知道对应哪个字段 | `SemanticLayer` 把业务术语映射到 `SUM(o.amount)` |
| 用户输的值拼进 SQL 有注入风险 | `SQLBuilder` 全部用 `?` 占位符 + 参数列表 |
| 模型可能 DROP/DELETE 或全表扫描 | `SafetyGuard` 危险关键字 / 注释 / 堆叠查询 / 全表扫描拦截 |
| 模型幻觉出不存在的表字段 | `QueryValidator` 按 Schema 注册表校验表白名单与字段存在性 |

## 二、核心架构

```
 自然语言问句（"查询2025年华东区GMV"）
        │
        ▼
  SchemaRegistry ──► SemanticLayer ──► NLParser
  (表/字段/指标)     (术语→物理字段)   (指标+维度+过滤)
        │
        ▼
     SQLBuilder ──── SQLPlan(sql + params)
        │
        ├──► SafetyGuard   （第 1 道闸门：安全）
        └──► QueryValidator（第 2 道闸门：表/字段存在性）
        │
        ▼
   受控的参数化 SQL，可安全交给数据库执行
```

关键设计：

- **语义层是唯一翻译入口**：用户只说业务术语，物理字段名、聚合表达式、枚举值归一都由语义层决定，模型/用户无法直接指定 SQL。
- **参数化而非字符串拼接**：所有 `WHERE` 条件值进入 `params` 列表，SQL 文本里只有 `?`，因此引号注入天然失效。
- **双闸门串联**：`SafetyGuard` 管「能不能执行」，`QueryValidator` 管「引用是否真实存在」，任一不通过就抛异常。
- **Schema 即白名单**：未注册的表和字段一律拒绝，指标定义以 `metrics.yaml` 风格导出，便于人工审阅与版本管理。

## 三、目录结构

```
text2sql/
├── src/
│   ├── __init__.py
│   ├── gateway.py          # 核心：SchemaRegistry / SemanticLayer / NLParser /
│   │                       # SQLBuilder / SafetyGuard / QueryValidator / Gateway
│   └── cli.py              # 命令行演示入口
├── tests/
│   ├── test_gateway.py     # 25 项单元测试
│   └── make_screenshots.py # 截图生成脚本
├── screenshots/
│   ├── 01-cli-demo.png
│   └── 02-unit-tests.png
└── README.md
```

## 四、运行过程（本人实测，Windows + Python 3.13）

### 环境要求

仅 Python 3.8+，无需 pip 安装任何包。生成截图时才需要 Pillow（可选）。

### 步骤 1：运行核心能力演示

```bash
cd text2sql
python -m src.cli demo
```

实际输出见截图 `screenshots/01-cli-demo.png`：

![CLI 演示](screenshots/01-cli-demo.png)

演示依次验证四件事：

1. **注册电商订单 Schema**：`sales.orders`（金额/地区/品类/年月）+ `dim.regions`（地区名），并登记 GMV、订单数、客单价三个指标（metrics.yaml 风格）
2. **三条自然语言查询**：`查询2025年华东区GMV` / `按地区统计2025年订单数` / `查询2025年3月华南地区客单价`，逐条输出解析结果、SQL、参数列表
3. **参数化验证**：如 `WHERE o.order_year = ? AND r.region_name = ?`，参数为 `[2025, '华东']`，值没有硬编码进 SQL
4. **安全拦截演示**：`DROP TABLE` / `DELETE FROM` / `SELECT *` 无 WHERE / 非白名单表全部被拦截，未登记字段被字段校验抓出

### 步骤 2：运行单元测试

```bash
python -m unittest discover -s tests -v
```

实际输出见截图 `screenshots/02-unit-tests.png`：

![单元测试](screenshots/02-unit-tests.png)

25 项测试覆盖 schema 注册与别名、metrics 导出、语义映射与枚举归一、NL 解析（年份/月份/地区/维度）、参数化 SQL、GROUP BY、危险操作拦截（DROP/DELETE/注释/堆叠/全表扫描/非白名单表）、字段与表校验、端到端流水线，全部通过。

### 步骤 3：查看指标定义

```bash
python -m src.cli metrics
```

输出 metrics.yaml 风格定义：

```yaml
metrics:
  gmv:
    expr: 'SUM(o.amount)'
    table: sales.orders
    description: '成交总额'
```

### 步骤 4：重新生成截图（可选）

```bash
pip install pillow
python tests/make_screenshots.py
```

## 五、接入真实数据库

本项目只生成 SQL 与参数，不执行查询。接真实库时用标准库 `sqlite3` 执行即可（占位符需按驱动调整，sqlite3 同样用 `?`）：

```python
import sqlite3
from src.gateway import build_demo_gateway

plan = build_demo_gateway().run("查询2025年华东区GMV")
conn = sqlite3.connect("warehouse.db")
rows = conn.execute(plan.sql, plan.params).fetchall()
```

生产环境还需在 `SafetyGuard` 之上叠加数据库账号的只读权限与查询超时，纵深防御。

## 六、与原版 ChatBI / DatI 的差距

这是教学向精简实现，刻意省略：真实大模型调用（改为确定性规则解析）、向量检索的指标召回、多表自动 JOIN 推理、权限体系（行级/列级）、SQL 执行与结果可视化、查询缓存。保留的是最核心的设计思想——**语义层隔离业务术语 + 参数化防注入 + 双闸门校验**。核心代码约 470 行，适合作为理解 Text2SQL 网关类项目的入口。

## 七、许可

MIT — 可自由使用、修改、商用。
