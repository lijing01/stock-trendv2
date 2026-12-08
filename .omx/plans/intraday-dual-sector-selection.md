# 盘中双板块共振簇 & 强势候选股观察池实施计划

目标是在现有五日轮动与盘后 M1/M2 双板块选股底座之上，解锁**盘中实时双板块共振簇 & 强势候选股观察池（研究观察）**，同时在 HTML 报告中提供**胶囊按钮一键切换「盘中实时 / 昨收确认」两个 Tab**，并保持 DuckDB 正式收盘底座零污染。

---

## 1. 核心量化与风控契约

1. **存储零污染与双轨分离**
   - 盘中所有行情拼接、成交额折算与基准追加均**仅在内存态完成**，绝不写入 `data/sector_rotation.duckdb` 或覆盖 `data/benchmark_csi300.csv`。
   - `sector-rotation-latest-selection-close.json` 严格只保存 `16:00` 盘后确认结果；盘中生成的 `sector-rotation-latest-selection.json` 显式标记 `report_status: "intraday"`，并内嵌最近收盘快照 `close_baseline` 供 Tab 切换与新晋对比。
2. **盘中成交额全天折算（避免早盘放量分与权重失真误杀）**
   - A 股全天交易 `240` 分钟（`09:30–11:30` 120 分钟 + `13:00–15:00` 120 分钟）。
   - 已开盘分钟数 `elapsed_minutes` 设 `15` 分钟保护下限：`effective_minutes = max(elapsed_minutes, 15)`，折算系数 `projection_factor = 240.0 / effective_minutes`（最高 `16.0x`）。
   - 当日盘中板块与个股的 `amount` 按 `projected_amount = raw_amount * projection_factor` 参与放量比、权重失真 `vol_up_ratio` 及个股量价供需健康计算。
   - **早盘高波动提示**：`09:30 <= 当前时间 < 09:45`（即 `elapsed_minutes < 15`）时，允许正常生成并在页面显著提示：**「开盘前15分钟量能折算波动较大」**。
3. **生命周期确认防抖**
   - 板块已确认生命周期阶段（`confirmed_stage`）锚定截至 `T-1` 已确认收盘日计算，避免盘中脉冲篡改连续确认状态机；盘中当日原始信号作为 `intraday_signal` 辅助披露。
4. **优雅降级**
   - 若盘中实时全 A 快照或实时基准拉取异常（如离线环境），不阻断盘中五日榜发布，自动回退展示昨日收盘确认 Tab 并在盘中 Tab 明确披露降级原因。

---

## 2. 模块改动设计

### 2.1 `sector_rotation/services/intraday_selection.py`（新建）
- `intraday_elapsed_minutes(now)` / `intraday_projection_factor(now)`：计算上海时区盘中已开盘分钟数、折算系数及 `early_open_warning`（`09:30–09:45` 为 `True`）。
- `fetch_intraday_market_snapshot(...)`：单次 `MacClient` 会话拉取：
  1. `get_stock_quotes_list(Category.A, count=6000)` 全市场 ~5,585 只 A 股实时报价（约 1.6s）；
  2. `get_stock_kline(market=1, code="000300", count=2)` 沪深 300 当日实时价格。
- `project_intraday_sector_series(...)` / `merge_intraday_stock_bars(...)` / `append_intraday_benchmark(...)`：内存态拼接 `T-1` DuckDB 历史与 `T` 盘中折算 bar。
- `annotate_vs_close_baseline(...)`：对比 `T-1` 收盘选股池，给盘中候选股标注 `较昨收变化`（`新晋共振` / `维持共振` 及排名升降）。

### 2.2 `sector_rotation/services/stock_selector.py`
- `build_dual_sector_selection` 支持 `report_status in ("close", "intraday")`，支持传入锚定 `T-1` 的 `concept_lifecycles` / `industry_lifecycles` 与 `intraday_meta`（` CLI select` 仍默认且严格用于 `close` 收盘分析）。
- `resolve_selection_for_report` 新增可选参数 `close_selection_path`、`intraday_fetcher`：
  - `report_status == "close"`：保持原有收盘 `pit_exact` 逻辑不变；
  - `report_status == "intraday"`：加载 `T-1` DuckDB 成分股（`pit_status = "intraday_prev_close_members"`）与近 65 日个股日线 + 实时全 A 快照 + 实时沪深 300 bar，产出盘中实时选股 payload，并挂载 `close_baseline`（来自 `close_selection_path` 或同库 `T-1` 收盘计算）。

### 2.3 `sector_rotation/services/rotation_runner.py`
- `_build_selection` 在 `report_status == "intraday"` 时调用 `resolve_selection_for_report(..., close_selection_path=close_selection_path)` 生成盘中实时 payload（内含 `close_baseline`），且盘中发布时**绝不覆盖** `close_selection_path`。

### 2.4 `sector_rotation/services/rotation_report.py`
- `_render_selection_section` 升级为双 Tab 胶囊切换视图（复用页面现有 `.model-switch` + `.model-view` 交互机制）：
  - `盘中实时 (N)`（盘中报告默认激活）：展示盘中快照时间、已开盘分钟与量能折算倍数、`09:45` 前早盘波动提示、盘中四象限与去重簇摘要、以及带「新晋/维持」徽章的盘中候选股表；
  - `昨收确认 (M)`（盘中报告第二胶囊按钮，可一键切换对照）：完整渲染 `T-1` 已确认收盘共振簇与候选股表；
  - 盘后报告（`report_status == "close"`）：直接展示当日盘后确认单表，保持简洁。

---

## 3. 测试与验收

- 新增 `sector_rotation/tests/test_intraday_selection.py`：
  1. 交易时段分钟数与折算系数边界（`09:35` 早盘保护 `16.0x` + 早盘提示、`10:00` `8.0x`、午休 `12:00` `2.0x`、`14:30` `1.14x`）；
  2. 盘中全链路合成：权重失真不因早盘低绝对成交额误杀、生命周期确认阶段锚定 `T-1`、较昨收「新晋/维持」打标正确；
  3. DuckDB 与 `benchmark_csi300.csv`、`*-selection-close.json` 盘中运行零污染；
  4. HTML 双胶囊 Tab（`盘中实时` / `昨收确认`）与 `09:45` 前早盘提示渲染正确；
  5. 实时快照离线失败时优雅回退至昨收确认 Tab。
