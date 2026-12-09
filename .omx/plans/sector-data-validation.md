# 板块与成分股每次运行自动数据体检（Data Health Check）实施计划

目标是在现有 `tdx_p0_probe` 采集校验、热点 23 日窗口覆盖率门禁、同源收盘校验及发布 SHA256 原子回滚之上，补齐 **`members-sync` 入库前硬门禁、跨批次板块目录漂移校验、板块指数 vs 成分股涨跌幅交叉验算、多表日期对齐校验** 四项自动体检，做到每次运行（盘中/盘后）均产出结构化体检结论：**致命脏数据硬阻断回滚、良性微漂移软告警披露、正常通过零干扰**。

---

## 1. 分级处置原则

| 级别 | 触发场景 | 系统动作 |
|---|---|---|
| **`pass`（通过）** | 所有覆盖率、目录一致性、指股交叉核验与日期对齐均在阈值内 | 正常发布报告；HTML 摘要栏仅展示紧凑状态项，不增加页面篇幅 |
| **`warn`（软告警）** | TDX 正常新增/下线少量板块、个别板块因权重股涨跌停导致指数与等权均值偏离、`98%~100%` 零星接口失败、盘中实时基准回退昨收 | **不阻断发布**；在 HTML 报告渲染提示条并在折叠明细列出告警原因与异常样本 |
| **`block`（硬阻断）** | 成分股/个股大面积漏抓、板块目录骤降、板块指数与个股行情日期错位、盘后基准或个股日线日期落后 | **拒绝写入 DuckDB 或发布报告**；将体检诊断写入 `<probe_dir>/validation.json`，抛错触发旧报告保留与回滚 |

---

## 2. 四项自动校验规则与默认阈值

> 本地实测参考（`2026-12-08` 盘后与 `2026-12-09` 盘中）：Top 20 概念板块 `|板块指数涨幅 - 成分涨幅中位数|` 中位数为 `0.16% ~ 0.35%`，最大值 `1.05% ~ 1.76%`。所有阈值统一放入 `sector_rotation/config.py` 支持环境变量覆盖。

### 2.1 `members-sync` 成分股与个股采集覆盖率门禁（防残缺快照入库）
- **触发时机**：`services/members_sync.py` 写入 DuckDB（`sector_members` / `stock_daily` / `sector_breadth_daily`）**之前**校验，并在 `services/rotation_runner.py` 复核。
- **硬阻断（`block`）**：
  - `GN` 或 `HY` 获取到非空成分股的板块占比 `< 98%`（`VALIDATION_MIN_MEMBER_SECTOR_RATE=0.98`）；
  - 去重后成分股日线拉取成功率 `stocks_succeeded / stocks_requested < 98%`（`VALIDATION_MIN_STOCK_SYNC_RATE=0.98`）；
  - 满足 `breadth_coverage >= 90%` 的有效广度板块占比 `< 95%`（`VALIDATION_MIN_BREADTH_VALID_RATE=0.95`）。
- **软告警（`warn`）**：上述成功率在 `98% ~ 100%` 之间（存在个别失败板块/个股），记录并披露具体失败代码。

### 2.2 板块目录漂移与数量突变校验（Catalog Drift Check）
- **对比基准**：每次运行将当前 `catalog_GN.json` / `catalog_HY.json` 与上一份已确认收盘基准（`sector-rotation-latest-hotspots-close.json` 关联的 `raw_dir`）对比。
- **硬阻断（`block`）**：
  - 任一类别板块总数较上一收盘日单日减少 `> 5%`（`VALIDATION_MAX_CATALOG_DROP_RATIO=0.05`）；
  - 或低于安全下限：`GN < 200`（`VALIDATION_MIN_GN_CATALOG=200`）、`HY < 100`（`VALIDATION_MIN_HY_CATALOG=100`）。
- **软告警（`warn`）**：目录指纹发生变化且单日减少幅度 `<= 5%`，自动提取并披露 `added_sectors`（新增）、`removed_sectors`（移除）、`renamed_sectors`（改名）清单。

### 2.3 板块指数 vs 成分股涨跌幅交叉验算（Index–Constituent Cross-Check）
- **目标**：盘中与盘后每次运行均核对「板块指数当日涨跌幅 $R_{\text{idx}}$」与「板块内有效成分股等权平均涨跌幅 $\bar{R}_{\text{mem}}$」，直接拦截**指数与个股日期错位、停牌/死价污染、成分映射错乱**。
- **硬阻断（`block`）**：
  - 全板块（`GN + HY`）截面 Pearson 相关系数 $\text{corr}(R_{\text{idx}}, \bar{R}_{\text{mem}}) < 0.80$（`VALIDATION_MIN_INDEX_MEMBER_CORR=0.80`）；
  - **或** 超过 `15%`（`VALIDATION_MAX_DIVERGENT_SECTOR_RATIO=0.15`）的板块同时出现 $|R_{\text{idx}} - \bar{R}_{\text{mem}}| > 3.0\%$（盘中放宽至 `4.0%`，对应 `VALIDATION_MAX_SPREAD_CLOSE=0.03`、`VALIDATION_MAX_SPREAD_INTRADAY=0.04`）；
  - **或** 当日全市场有效个股报价覆盖率 `< 90%`（`VALIDATION_MIN_LIVE_QUOTE_COVERAGE=0.90`）。
- **软告警（`warn`）**：截面相关性正常（`>= 0.80`），但有少量板块（`<= 15%`）偏离超阈值（通常为大市值权重股单边涨跌停），列出偏离最大的 Top 5 板块供核查。

### 2.4 宽基基准与多表日期对齐校验（Date Alignment Check）
- **硬阻断（`block`，盘后 `close`）**：宽基基准 CSV、板块日线、DuckDB 个股日线三者的最新确认交易日必须全部等于 `target_date`，任一滞后即阻断，避免 R5/R20 超额收益静默错位。
- **软告警（`warn`，盘中 `intraday`）**：沪深 300 实时价格拉取失败回退昨收，或全 A 实时快照降级为纯指数模式时记录告警。

---

## 3. 模块改造设计

### 3.1 `sector_rotation/config.py`
- 新增上述可配置体检阈值字段，并暴露至 `validation_parameters()`。

### 3.2 `sector_rotation/services/data_validation.py`（新建）
- `validate_members_sync_result(summary, breadth_by_type, *, config)` -> 单项体检结果（含 `status`、覆盖率指标、`warnings`、`errors`）。
- `validate_catalog_drift(current_raw_dir, prev_close_raw_dir, *, config)` -> 目录增减/改名与骤降检查。
- `validate_index_constituent_consistency(concept_series, industry_series, concept_members, industry_members, stock_bars_by_code, *, as_of, report_status, config)` -> 全板块截面相关性与偏离样本检查。
- `validate_date_alignment(*, target_date, report_status, benchmark_latest_date, sector_latest_date, stock_latest_date, intraday_meta)` -> 多表日期对齐检查。
- `build_run_validation_report(checks, *, target_date, report_status, checked_at)` -> 聚合为统一 schema（`schema_version=1`、`status`、`summary`、`checks`、`warnings`、`errors`）。

### 3.3 `sector_rotation/services/members_sync.py`
- 在调用 `repo.upsert_sector_members_snapshot` / `repo.upsert_stock_daily` / `repo.upsert_sector_breadth` **前**执行 `validate_members_sync_result`；
- 当 `status == "block"` 时（除非显式传入 `skip_validation=True` 仅用于局部抽样调试 `max_sectors`），拒绝写入 DuckDB 并抛出 `ValueError` 附带失败摘要。

### 3.4 `sector_rotation/services/rotation_runner.py`
- 在 `_build_hotspots` / `_build_selection` 完成后、`_publish_bundle` 之前执行 `build_run_validation_report`：
  - 将体检 JSON 写入 `<probe_dir>/validation.json` 留痕；
  - 若 `status == "block"`，抛出异常中止发布并自动保留上一份有效报告；
  - 若 `status in ("pass", "warn")`，将体检摘要注入 `selection["data_validation"]`（或顶层报告参数）与 `sector-rotation-latest.json` 元数据。

### 3.5 `sector_rotation/services/rotation_report.py`
- 在报告中渲染体检状态：
  - **`pass`**：在摘要栏显示紧凑胶囊 `数据体检 通过 (目录397 · 成分100% · 指股相关0.98)`；
  - **`warn`**：渲染提示条列出告警项，并在折叠明细里展示新增/移除板块与指股偏离 Top 5 样本。

---

## 4. 测试与验收

- 新增 `sector_rotation/tests/test_data_validation.py`：
  1. `members-sync` 成分股或个股失败率超 2% 时拒绝写库并抛错，DuckDB 原数据不受污染；
  2. 目录单日骤降 `> 5%` 触发 `block`，正常新增/改名 1~2 个板块触发 `warn` 并准确列出变更名称；
  3. 板块指数与个股行情错位一天（低相关性或大面积偏离）触发 `block`；个别板块权重股拉升导致单一偏离触发 `warn`；
  4. 盘后宽基基准 CSV 滞后一天触发 `block`；盘中基准回退昨收触发 `warn`；
  5. 端到端 `rotation_runner` 在 `block` 时写入 `validation.json` 并保留旧报告，在 `pass`/`warn` 时正确渲染 HTML 体检状态。
