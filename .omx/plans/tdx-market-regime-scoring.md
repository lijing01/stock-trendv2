# 纯 TDX 市场环境打分与昨日涨停反馈实施计划

目标是在 `stock-trendv2` 现有五日轮动、M1/M2 双板块共振选股与自动数据体检之上，参考 `stock-trend` 项目的五维市场环境评分框架（`daily-review` / `market_regime.py`），**完全基于本地 `easy_tdx` 协议与 `data/sector_rotation.duckdb` 底座（不引入东财、腾讯、AKShare 等任何外部数据源）**，构建具备 PIT 防前视、盘中/盘后严格隔离、数据体检联动的市场环境打分（0–100）与昨日涨停股今日反馈模块。

> **研究状态声明**：五维权重（大盘趋势 25% / 成交额 20% / 赚钱效应 25% / 涨停情绪 20% / 资金 10%）、涨停情绪修正参数及门控档位（`>=80` 强势、`60–79.9` 中性、`<60` 弱势）均为 **V1 研究默认假设**，未经 M3 独立留出期消融回测验证前，所有输出均保持 **研究观察** 标签，不构成投资建议。

---

## 1. 实测基准与差异诊断（2026-12-10 收盘复核）

以 `stock-trend/reports/lists/daily-review-20261210-112734.html`（11:27 盘中快照）为对照，使用 `easy_tdx` 实测协议与 `data/sector_rotation.duckdb` 16:00 已确认收盘数据复核结果如下：

| 维度（权重） | `daily-review` 11:27 盘中分 | `stock-trendv2` 纯 TDX 16:00 收盘原始观测 | 原公式 TDX 收盘分 | TDX 修正模型分 | 差异根因 |
|---|---:|---|---:|---:|---|
| **大盘趋势 (25%)** | `60.0` | `000001` `3652.71` (>MA20 `3598.70`↓)<br>`000300` `4016.95` (>MA20 `4001.94`↓)<br>`399001` `10795.10` (>MA20 `10672.17`↓) | `60.0` | `60.0` | 三大指数收盘均在 MA20 上方，但 MA20 相对 5 日前仍向下 |
| **成交额 (20%)** | `50.0` *(partial)* | 沪深(`000001`+`399106`) `16,672.8 亿`（20日均 `16,391.1 亿`, `+1.72%`）<br>全A(`880003`/`stock_daily`) `16,786.6 亿`（20日均 `16,518.4 亿`, `+1.62%`） | `52.6` *(全A `52.4`)* | `52.4` | 腾讯源缺历史成交额被迫降级 `50.0`，且盘中线性外推为虚高 `22,145 亿`；TDX 完整 20 日基线确认为温和放量 |
| **赚钱效应 (25%)** | `94.0` | 全A `5,587` 股（有效 `5,583` / 停牌 `4`）：`4,673` 涨 / `787` 跌 / `123` 平（涨跌样本比 `85.6%`）；`HY` 行业 `117/128` 上涨（`91.4%`） | `87.3` *(含平盘 `86.0`)* | `86.0` | 盘中将涨跌家数线性外推为不可能存在的 `10293/814`；TDX 确认为高广度普涨修复 |
| **涨停情绪 (20%)** | `100.0` *(date unknown)* | 非ST `61` 涨停 / 仅 `1` 跌停，连板 `13`，最高 `4` 板（会稽山、西安饮食），前20日非ST均值 `84.5`；*(含ST共 `67` 涨停 / `9` 跌停)*<br>昨涨停反馈（`12-09` 非ST `53` 股）：今日中位数 `+2.29%`、正收益 `62.3%`、晋级 `13` 家、跌停 `1` 家 | `24.8` | `53.5` | 盘中将早盘 `57` 家涨停按 `48.75%` 时长外推成 `117` 家导致满分失真；原公式单看相对 20 日均值易受前期高潮日（如 `12-08` 118 家）抬高基线压低分数 |
| **资金 (10%)** | `84.5` | TDX `0x122B` 全A `FieldBit.MAIN_NET_AMOUNT` 汇总 `+239.83 亿`（服务器时间戳 `20261210 15:33:33`，非零覆盖 `5,161` 股） | `64.4` | `64.4` | 午盘 `+280.6 亿` 被外推为 `+575.6 亿`；午后部分兑现，收盘净流入 `+239.8 亿` |
| **综合总分** | `74.9` *(盘中参考)* | **100% TDX 同源收盘已核验** | **`58.8`** | **`64.6`** | **🟡 中性偏谨慎（普涨修复日，优先关注回踩结构，不宜追高接力）** |

---

## 2. 纯 TDX 数据能力映射与核心契约

### 2.1 数据源零外部依赖映射

| 指标维度 | TDX 采集入口 | 存储与历史口径 |
|---|---|---|
| **核心指数趋势** | `MacClient.get_stock_kline` 拉取 `(1,"000001")` 上证、`(1,"000300")` 沪深300、`(0,"399001")` 深成指 | 写入 DuckDB `index_daily`（120 日），`16:00` 后标记 `status='final'` |
| **两市 / 全A 成交额** | `MacClient.get_stock_kline` 同步拉取 `(0,"399106")` 深证综指与 `(1,"880003")` 通达信全A指数 | 默认以全A `880003` 与全A涨跌/涨停同域对齐，同时保留沪深 `000001+399106` 口径对照；与 `SUM(stock_daily.amount)` 交叉核验 |
| **赚钱效应** | 复用 DuckDB `stock_daily`（全A精确涨/跌/平/停牌全集）与 `sector_daily`（`HY` 128 个行业） | 盘后直接读库；盘中复用 `intraday_selection` 内存态全A快照与行业盘中 bar |
| **涨停情绪与昨涨停反馈** | 复用 `stock_daily` 中由 `services/breadth.py::detect_limit_flags` 计算的主板/双创/北交所/ST 精确 `0.01` 元涨跌停标志 | 默认非ST口径（同时披露含ST全口径）；通过相邻交易日 `stock_daily` 左连接自动计算昨日涨停池今日溢价、晋级数与跌停数，零外部涨停池依赖 |
| **全市场主力资金** | `MacClient.get_stock_quotes_list(Category.A, count=6500, fields=PresetField.BASIC + PresetField.VOLUME + FieldBit.MAIN_NET_AMOUNT + FieldBit.SERVER_UPDATE_DATE + FieldBit.SERVER_UPDATE_TIME)` | 单次约 `1.6s` 全A拉取，`main_net_amount`（单位：元）经实测与单股 `0x1218` 协议逐分一致，并自带服务器更新日期与时间戳 |

### 2.2 核心风控与建模契约

1. **模型版本隔离（缺失不静默补 50 分）**
   - TDX `0x122B` 仅提供**当日截面**主力净流入，不支持历史回溯。
   - **完整五因子模型（`market_regime_full_v1`）**：大盘趋势(25%) + 成交额(20%) + 赚钱效应(25%) + 涨停情绪(20%) + 资金(10%)，仅在当日存在已核验 `market_capital_daily` 快照（或盘中实时资金快照）时产出。
   - **四因子轻量模型（`market_regime_light_v1`）**：历史回放无资金快照或当日资金日期核验失败时，按前四项权重 `0.25 / 0.20 / 0.25 / 0.20` 归一化（分母 `0.90` 显式披露），绝不静默用 `50.0` 填充或与 `full_v1` 混排比较。
2. **盘中禁外推离散计数与存储零污染**
   - 盘中所有市场打分均**仅在内存态完成**，严禁写入 `index_daily` / `market_capital_daily` / `market_regime_daily`。
   - **严格区分可外推流指标与不可外推状态指标**：
     - 成交额、全市场主力净流入：复用 `services/intraday_selection.py` 的 `240 / max(elapsed_minutes, 15)` 折算系数，并在 `09:30–09:45` 显示早盘高波动提示；
     - 涨跌家数、涨停/跌停/连板家数、三大指数价格：直接使用实时观测值，**严禁按已过交易时长线性翻倍外推**。
   - 盘中报告分采用「昨收确认锚分 + 盘中分」按时间进度混合（复用 `stock-trend` 渐进混合思想，并在页面显式分列**原始观测 / 折算输入 / 昨收锚分 / 盘中混合分**）；盘中混合分不与上一确认收盘分做涨跌方向比较。
3. **涨停情绪双口径兼容（`zt_emotion_tdx_v1` vs 原公式对照）**
   - 原公式 `50 + (count - avg20) * 1.5 + streak_bonus` 易在前期高潮抬高 `avg20` 后误判温和修复日。
   - 默认采用 `zt_emotion_tdx_v1`（非 ST 口径）：
     - 涨停活跃度（50%）：`clamp(50 + (zt_count - avg20_zt) * 1.2, 0, 100)`；
     - 连板高度（20%）：最高连板 `>=5` 得 `100`，`>=4` 得 `80`，`>=3` 得 `65`，`>=2` 得 `45`，否则 `20`；
     - 承接反馈与亏钱保护（30%）：昨日非 ST 涨停池今日正收益占比与中位数收益加分、叠加今日非 ST 跌停家数惩罚（如跌停 `<=3` 无惩罚，超过按比例扣分）。
   - 同时在 `raw_observations` 中保留原公式得分用于对照与 M3 消融回测。

---

## 3. 模块改造设计

### 3.1 DuckDB 存储扩展（`sector_rotation/storage/schema.sql` & `repository.py`）
- 新增三张表（全链路 `source='tdx'`、统一 `Asia/Shanghai` `16:00` 收盘确认契约）：
  1. `index_daily (source, index_code, trade_date, index_name, market, open, high, low, close, pct_change, volume, amount, fetched_at, available_at, status, PRIMARY KEY(source, index_code, trade_date))`
  2. `market_capital_daily (source, trade_date, main_net_amount, main_buy_net_amount, total_amount, covered_stocks, non_zero_stocks, server_update_date, server_update_time, fetched_at, available_at, status, PRIMARY KEY(source, trade_date))`
  3. `market_regime_daily (source, trade_date, model_version, total_score, regime_label, advice, index_trend_score, volume_score, breadth_score, zt_emotion_score, capital_score, raw_observations JSON, zt_feedback JSON, available_at, data_status, PRIMARY KEY(source, trade_date, model_version))`
- `repository.py` 新增 PIT 安全的读写方法：
  - `upsert_index_daily` / `query_index_daily(codes, end_date, known_at, limit)`
  - `upsert_market_capital_daily` / `query_market_capital_daily(trade_date, known_at)`
  - `upsert_market_regime_daily` / `query_market_regime_daily(trade_date, model_version, known_at)` / `query_latest_close_regime(before_date, model_version)`
  - `query_market_breadth_history(end_date, known_at, limit=25)`（直接聚合 `stock_daily` 涨/跌/平/停牌/非ST涨跌停/全A成交额）
  - `query_zt_streak_and_feedback(trade_date, prev_trade_date, known_at)`（计算当日连板梯队及昨日非ST涨停池今日表现）

### 3.2 核心指数与资金同会话采集（`services/benchmark_sync.py`、`services/members_sync.py`、`services/intraday_selection.py`）
- **`services/benchmark_sync.py`**：
  - 定义 `CORE_INDICES = [(1, "000001", "上证指数"), (1, "000300", "沪深300"), (0, "399001", "深证成指"), (0, "399106", "深证综指"), (1, "880003", "通达信全A")]`。
  - 新增 `sync_core_indices(db_path, benchmark_csv_path, *, bars=120, now=None, client=None)`：单次 `MacClient` 会话完成 5 只指数日线写入 `index_daily`，同时原子导出 `data/benchmark_csi300.csv` 保持全链路向后兼容。
- **`services/members_sync.py`**：
  - 盘后（`16:00` 后）在现有 TDX 会话中顺带拉取一次全A `0x122B` 快照（携带 `FieldBit.MAIN_NET_AMOUNT | FieldBit.MAIN_BUY_NET_AMOUNT | FieldBit.SERVER_UPDATE_DATE | FieldBit.SERVER_UPDATE_TIME`）；校验 `server_update_date == target_date` 且有效覆盖率达标后写入 `market_capital_daily`。
- **`services/intraday_selection.py`**：
  - 扩展 `fetch_intraday_market_snapshot`：在同一会话内将 `get_stock_quotes_list(Category.A)` 的字段扩展包含 `MAIN_NET_AMOUNT`、`SERVER_UPDATE_DATE`、`SERVER_UPDATE_TIME`，并拉取 5 只核心指数最近 `count=3` 条 K 线（用于盘中实时 MA20、全A成交额折算与主力净流入汇总），全内存态返回，零落盘污染。

### 3.3 数据体检联动（`services/data_validation.py` & `config.py`）
- 衔接 `.omx/plans/sector-data-validation.md` 四项自动体检，新增市场级校验项：
  1. **核心指数日期对齐**：盘后 `close` 模式下，5 只核心指数最新确认日必须全部等于 `target_date`，滞后即 `block`；
  2. **全市场成交额交叉核验**：核对 `880003`（通达信全A成交额）与 `SUM(stock_daily.amount)` 的相对偏差，偏差 `> 2%` 触发 `warn`、`> 10%` 触发 `block`；
  3. **主力资金快照日期核验**：若 `server_update_date != target_date` 或非零覆盖率 `< 80%`，拒绝写入 `market_capital_daily`，触发 `warn` 并自动切换 `market_regime_light_v1`。

### 3.4 市场环境评分纯计算服务（新建 `sector_rotation/services/market_regime.py` & `config.py`）
- **`config.py`**：新增 `regime_*` 权重、门控档位、情绪参数与成交额校验阈值，暴露至 `regime_parameters()`。
- **`services/market_regime.py`**（纯计算 + 编排解耦）：
  - `compute_index_trend_score(index_series_map, target_date)`：计算三大指数 `close`、`MA20`、`MA20[-5]` 及 `100 / 60 / 40 / 0` 分值与均值。
  - `compute_volume_score(today_amount_yi, prev20_amounts_yi, *, hs_today_yi=None, hs_prev20_yi=None)`：`clamp(50 + (ratio - 1.0) * 150, 0, 100)`，不足 5 日历史标记 `partial`。
  - `compute_breadth_score(up_count, down_count, flat_count, suspended_count, hy_up_count, hy_total_count)`：输出含平盘与不含平盘双口径占比，默认 `70 * (up / active) + 30 * (hy_up / hy_total)`。
  - `compute_zt_feedback(prev_zt_stocks, today_bars_by_code)`：统计昨日非ST涨停池今日有效样本数、中位数涨跌幅、均值涨跌幅、正收益占比、连板晋级数、跌停数与最差涨跌幅（停牌/缺价单列，不删样本）。
  - `compute_zt_emotion_score(today_zt_nonst, prev20_zt_nonst, max_streak, streak_count, today_dt_nonst, feedback, *, mode="tdx_v1")`：支持 `tdx_v1` 与 `legacy` 双模式输出。
  - `compute_capital_score(main_net_yi)`：`clamp(50 + main_net_yi * 0.06, 0, 100)`；缺失时返回 `None` 触发 `market_regime_light_v1`。
  - `build_close_market_regime(repo, target_date, *, known_at, config)`：从 DuckDB 组装完整盘后市场环境评分 payload，并对比紧邻上一确认收盘日计算总分与各维度分差。
  - `build_intraday_market_regime(repo, intraday_snapshot, intraday_hy_series, *, target_date, projection, close_anchor, config)`：内存态组装盘中市场评分、原始观测与昨收确认锚分。

### 3.5 流水线编排、CLI 与 HTML 报告集成（`rotation_runner.py`、`rotation_report.py`、`cli.py`）
- **`services/rotation_runner.py`**：
  - 盘后收盘流程顺序更新为：`sync_core_indices` → `members-sync`（含主力资金快照）→ 板块采集 → `build_close_market_regime`（持久化至 `market_regime_daily`）→ `build_hotspots` / `build_selection` → `data_validation` 门禁 → 原子发布 HTML 与 `sector-rotation-latest-regime.json`（及 `*-regime-close.json`）。
  - 盘中流程利用 `intraday_snapshot` 生成内存态盘中市场评分（附带 `close_baseline`），绝不覆盖 `*-regime-close.json` 或写入 DuckDB。
- **`services/rotation_report.py`**：
  - 在五日轮动表上方新增紧凑 **「市场环境评分（研究观察）」卡片**：
    - 顶栏展示：总分、分档徽章（`强势 / 中性 / 弱势`）、模型版本（`full_v1` / `light_v1`）、较上一收盘分差（仅盘后可比时展示）；盘中支持胶囊切换「盘中实时 / 昨收确认」。
    - 中部展示：五维得分紧凑卡片（大盘趋势、全A成交额、赚钱效应、涨停情绪、主力资金）+ 一行「昨日涨停股今日反馈」摘要（中位数、正收益比、晋级数、跌停数）。
    - 底部 `<details>` 折叠明细：三大指数收盘与 MA20、全A与沪深成交额及 20 日均额、涨/跌/平/停牌全集家数、最高连板标的清单、主力净流入覆盖数与服务器更新时间戳。
  - 在「双板块共振与强势候选股观察池」摘要栏注入当前市场环境风险提示（弱势提醒控仓观察、中性提醒优先关注缩量回踩）。
- **`cli.py`**：
  - 新增 `python -m sector_rotation.cli regime --date YYYY-MM-DD [--db ...] [--json]` 命令，支持单日计算与历史 PIT 回放。

---

## 4. 测试与验收标准

新增 `sector_rotation/tests/test_market_regime.py`，覆盖以下离线测试场景：
1. **五维纯计算边界**：三大指数 `100/60/40/0` 组合、成交额 20 日基线与 `<5` 日历史 `partial` 保护、涨跌停与平盘/停牌分母口径、`zt_emotion_tdx_v1` 与原公式双口径一致性、资金净流入正负截断 `[0, 100]`。
2. **模型版本与 PIT 隔离**：历史日期缺失 `market_capital_daily` 时严格输出 `market_regime_light_v1`（分母 `0.90`）且不静默补 `50.0`；`known_at` 早于收盘确认时点时不泄露未来 K 线或未来涨停结果。
3. **盘中禁外推与零污染**：盘中运行仅折算成交额与主力资金，涨跌家数与涨停家数保持实测值；运行后 DuckDB `index_daily` / `market_capital_daily` / `market_regime_daily` 与 `*-regime-close.json` 均无变更。
4. **昨日涨停反馈完整性**：验证 `T-1` 非 ST 涨停股左连接 `T` 日行情时，下跌/停牌/缺价样本全部保留，中位数与正收益占比以有效样本为分母计算。
5. **数据体检门禁与报告渲染**：核心指数日期滞后或 `880003` vs `stock_daily` 成交额偏差 `>10%` 触发 `block` 并保留旧报告；资金快照日期错位自动降级 `light_v1` + `warn`；HTML 卡片（盘后单视图 / 盘中双 Tab 切换 / 折叠原始观测）渲染正确。
