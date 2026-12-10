# K 线更新策略优化与修复计划（K-Line Update Optimization Plan）

目标是在保持现有 **PIT（点时防前视偏差）契约、盘中/盘后严格隔离、每次运行自动数据体检（`pass / warn / block`）与报告 SHA256 原子发布回滚** 不变的前提下，系统性解决当前 K 线采集中存在的 **全量重拉耗时长与磁盘膨胀、单股采集无重试易触发阻断、个股不复权（`Adjust.NONE`）除权跳空失真、JSON 文件与 DuckDB `sector_daily` 双轨割裂、缺少内置交易时段值守调度** 五大问题。

---

## 1. 现状问题与核心设计约束

### 1.1 现状五大痛点
1. **全量滚动窗口重拉导致耗时高、写放大和磁盘膨胀**：
   - 板块日线每次刷新（含盘中每 5 分钟）均通过 `benchmarks/tdx_p0_probe.py` 全量串行拉取 HY/GN 全部板块各 65 根日线，并生成独立 `reports/tdx-report-<timestamp>/` JSON 目录，无自动清理机制；
   - 个股日线每日盘后通过 `services/members_sync.py` 对全市场成分股串行拉取 80 根日线，并执行全窗口 `DELETE + INSERT` 覆写 DuckDB `stock_daily`。
2. **个股全链路不复权（`Adjust.NONE`）的除权失真风险**：
   - 个股发生分红送转/配股除权时，不复权历史价格与除权后价格之间产生向下跳空缺口，直接影响 `MA20`、个股 `RS` 相对强度、放量拉升涨幅与回踩回撤比例计算。
3. **双轨架构割裂（JSON 文件产物 vs DuckDB `sector_daily`）**：
   - `storage/schema.sql` 与 `services/sync.py` 已实现增量板块日线同步表结构，但 `providers/__init__.py` 中 `get_provider("tdx")` 仍处于阻断状态，导致主流程 `rotation_runner.py` 绕过 `sector_daily` 直接消费 `tdx_p0_probe` JSON 文件，`cli.py sync/snapshot/rank/heat` 与 `dashboard.py` 无法形成闭环。
4. **个股与成分股采集缺少单点重试与连接自愈**：
   - `members_sync.py` 中 `get_board_members` 与 `get_stock_kline` 无单次重试与断线重连，网络偶发抖动直接累计失败数，易触发 `98%` 数据体检硬阻断。
5. **无内置交易时段调度器**：
   - 盘中轮询与盘后 16:00 收盘同步完全依赖手工触发或外部定时任务。

### 1.2 两个核心量化设计约束（防踩坑原则）
1. **涨跌停判定与趋势计算的复权口径必须分离**：
   - A 股涨跌停价（`0.01` 元四舍五入）与单日真实涨跌幅只能使用**不复权（`Adjust.NONE`）**的当日 `close` 与交易所除权参考 `pre_close` 判定；
   - 跨日均线（`MA10/MA20`）、区间收益率（`RS`、5 日放量涨幅）与最高点回撤幅度必须使用**前复权（`Adjust.QFQ`）**序列计算；
   - **严禁用前复权价格直接覆盖不复权 `open/high/low/close/pre_close`**。
2. **增量拉取必须携带重叠校验（Overlap Guard）以应对除权漂移**：
   - 个股发生除权除息当日，该日之前的全部历史前复权价格均会按除权因子重缩放；
   - 增量拉取不能盲目只追加当日 1 根 K 线，必须携带至少 1 个已收盘重叠日进行价格核对，并在检测到除权事件（`pre_close != prev_raw_close`）或重叠价不一致时，自动对该股回退重拉完整 80 根前复权窗口。

---

## 2. 分阶段实施路线图

| 阶段 | 解决的问题 | 核心预期收益 | 风险与复杂度 |
|---|---|---|---|
| **Phase 1：采集韧性与增量同步** | 问题 1（全量重拉/磁盘膨胀）<br>问题 4（无单股重试与断线自愈） | 盘中板块拉取量减少 **~97%**（65 根→2 根）；盘后个股拉取量减少 **90%+**（80 根→3~5 根）；偶发网络抖动自动恢复；旧快照目录受控回收 | 低～中 |
| **Phase 2：个股双口径复权体系（NONE + QFQ）** | 问题 2（除权跳空导致均线/RS/回撤失真） | 涨跌停保持 `0.01` 元精确识别（`NONE`），均线/RS/回撤彻底消除分红送转假缺口（`QFQ`），未除权个股 **零额外请求开销** | 中 |
| **Phase 3：统一 DuckDB `sector_daily` 单轨存储** | 问题 3（JSON 与 DuckDB 双轨割裂） | 落地 `TdxLiveProvider`，打通 `sector_daily` 增量入库，复活 `cli sync/rank/heat/snapshot` 与 Streamlit 看板，消除盘中百级 JSON 文件读写 | 中～高 |
| **Phase 4：内置交易时段守护模式（`--watch`）** | 问题 5（缺少内置值守调度） | 单命令支持盘中 5 分钟轮询、午休休眠、15:00–16:05 结算静默等待、盘后自动同步出报 | 低 |

---

## 3. 各阶段详细改造设计

### Phase 1：采集韧性加固与增量 K 线同步

#### 1.1 有界重试与断线自愈封装
- **涉及文件**：`sector_rotation/services/members_sync.py`、`sector_rotation/benchmarks/tdx_p0_probe.py`、`sector_rotation/config.py`
- **设计细节**：
  - 抽象通用 TDX 调用封装 `_call_tdx_with_retry(client_box, method_name, *args, retries=3, backoff_base=0.4, reconnect_factory=...)`；
  - 对 `get_board_list`、`get_board_members`、`get_stock_kline`、`get_stock_quotes_list` 统一启用有界指数退避重试；
  - 捕获 `TdxConnectionError`、`TimeoutError`、`OSError` 等连接异常时，自动关闭失效连接并通过 `MacClient.from_best_host()` 重新建连后重试；
  - 可选增强：保留 `--concurrency` 参数（默认 `1`，可切 `easy_tdx.AsyncMacClient` 并发 `8~16` 拉取冷启动全市场 K 线）。

#### 1.2 个股日线按库内最新进度增量拉取
- **涉及文件**：`sector_rotation/storage/repository.py`、`sector_rotation/services/members_sync.py`
- **设计细节**：
  1. 在 `SectorRepository` 新增 `stock_sync_watermarks(source, *, before_date)`：单次 SQL 聚合返回每只股票在 `before_date` 之前的 `(max_trade_date, bar_count, last_raw_close, last_qfq_close)`；
  2. 对每只待同步成分股计算交易日历缺口 `gap_days`：
     - **冷启动 / 新进成分股 / 库内 `bar_count < 65` / `gap_days >= bars - 2`**：拉取完整 `count = bars`（默认 80 根）；
     - **常规增量日更**：仅请求 `count = gap_days + 2`（例如隔 1 个交易日仅拉 **3 根**：`T-2`、`T-1`、`T`）；
  3. **重叠一致性门禁（Overlap Guard）**：核对新拉取 `T-1` 的不复权 `close` 与库内已存 `last_raw_close`：若相对误差 `> 1e-4`，自动对该股回退请求完整 `count = bars`（80 根）全窗口覆写；
  4. **广度计算内存合并**：从 DuckDB 批量读取最近 25 个交易日历史 `stock_daily` 与本次增量新 bar 在内存中合并后传入 `compute_sector_breadth`（满足 `MA20` 计算），写库时仅 `upsert` 本次新增或发生回退重刷的记录，显著降低 DuckDB 事务写放大。

#### 1.3 盘中板块增量拼接与快照目录生命周期回收
- **涉及文件**：`sector_rotation/benchmarks/tdx_p0_probe.py`、`sector_rotation/services/rotation_runner.py`、`sector_rotation/config.py`
- **设计细节**：
  1. **盘中基于昨收底座增量拉取**：当 `report_status == "intraday"` 且存在有效上一收盘日 `prev_close_raw_dir` 时，`probe()` 对已存在于昨收目录的板块仅拉取 `count = 2`（`T-1` 与今日 `T` 盘中 bar）：
     - 若新拉 `T-1` 收盘价与昨收目录中 `T-1` 收盘价一致（相对误差 `<= 1e-4`），直接将今日盘中 bar 拼入昨收 64 根历史序列；
     - 若为当日新上线板块或 `T-1` 价格存在修正，仅对该板块单点 fallback 拉取完整 `count = 65`。
  2. **原始快照目录自动清理（Retention）**：
     - 在 `Config` 新增 `RAW_RETAIN_INTRADAY_BATCHES=3`（仅保留最近 3 次盘中原始目录）与 `RAW_RETAIN_CLOSE_DAYS=7`（保留最近 7 个交易日盘后目录）；
     - 在 `rotation_runner._publish_bundle` 原子发布成功后执行清理，**强制豁免**当前 `sector-rotation-latest.json`、`*-hotspots-close.json`、`*-selection-close.json` 正在引用的目录。

---

### Phase 2：个股双口径复权体系（`NONE` + `QFQ`）

> 宽基指数（`000300`）与通达信板块指数（`880xxx`）本身为连续指数序列，保持 `Adjust.NONE`；双口径仅针对个股 `stock_daily`。

#### 2.1 DuckDB 表结构与模型向后兼容扩展
- **涉及文件**：`sector_rotation/storage/schema.sql`、`sector_rotation/storage/repository.py`、`sector_rotation/services/breadth.py`
- **设计细节**：
  - 在 `schema.sql` 对 `stock_daily` 增加幂等列扩展：
    ```sql
    ALTER TABLE stock_daily ADD COLUMN IF NOT EXISTS qfq_open DOUBLE;
    ALTER TABLE stock_daily ADD COLUMN IF NOT EXISTS qfq_high DOUBLE;
    ALTER TABLE stock_daily ADD COLUMN IF NOT EXISTS qfq_low DOUBLE;
    ALTER TABLE stock_daily ADD COLUMN IF NOT EXISTS qfq_close DOUBLE;
    ALTER TABLE stock_daily ADD COLUMN IF NOT EXISTS adj_factor DOUBLE;
    ```
  - `StockDailyBar` 新增可选属性 `qfq_open / qfq_high / qfq_low / qfq_close / adj_factor`（默认为 `None`），提供辅助读取属性（如 `bar.eff_close` 优先取 `qfq_close`，为 `None` 时回退 `close`），保证旧库与既有 90+ 单元测试平滑兼容。

#### 2.2 零冗余除权检测与按需 QFQ 刷新
- **涉及文件**：`sector_rotation/services/members_sync.py`
- **设计细节**：
  - **冷启动个股（拉取 80 根时）**：同时获取 `Adjust.NONE` 与 `Adjust.QFQ`（利用 `easy_tdx` 内置服务端 `QFQ` + 负价 `NONE + XDXR` 本地重算兜底），对齐日期后写入不复权列与 `qfq_*` 列，`adj_factor = qfq_close / close`；
  - **常规增量日更个股（拉取 `gap_days + 2` 根 `Adjust.NONE` 时）**：
    - 检查增量窗口内每一日 `bar[t].pre_close` 与前一交易日不复权收盘价 `bar[t-1].close`：
    - 若全部满足 `|pre_close - prev_close| < 0.01`（**未发生除权除息，占每日 ~99.8% 个股**）：前复权锚定最新价不动，增量日的 `qfq_open/high/low/close` 直接等于不复权 `open/high/low/close`（`adj_factor = 1.0`），**零额外 QFQ 请求**；
    - 若任意一日出现 `|pre_close - prev_close| >= 0.01`（**检测到除权除息事件**）：自动对该股发起一次 `get_stock_kline(..., count=bars, adjust=Adjust.QFQ)`（以及需要时的 `NONE` 全窗口），整段刷新该股在 DuckDB 中最近 80 日的 `qfq_*` 与 `adj_factor`。

#### 2.3 下游计算口径精确解耦
- **涉及文件**：`sector_rotation/services/breadth.py`、`sector_rotation/services/stock_selector.py`、`sector_rotation/services/intraday_selection.py`
- **口径矩阵**：

| 计算场景 | 所在模块 | 使用价格口径 | 原因 |
|---|---|---|---|
| 主板/双创/北交所/ST 涨跌停精确识别 | `breadth.detect_limit_flags` | 不复权 `close` vs `pre_close` | 交易所涨跌停按当日除权基准价 `0.01` 元四舍五入 |
| 单日涨跌幅 `pct_change` | `breadth.enrich_stock_bar` / `data_validation` | 不复权 `close / pre_close - 1` | 除权日 `pre_close` 已由交易所调整为除权参考价，单日涨幅天然真实 |
| 板块内部站上 20 日均线占比 (`above_ma20_up_ratio`) | `breadth.compute_sector_breadth` | 前复权 `qfq_close`（缺失回退 `close`） | 跨除权日计算移动平均线必须连续 |
| 个股 RS 相对强度、MA10/MA20 趋势、5 日放量拉升涨幅、高点回撤比例 | `stock_selector.py` | 前复权 `qfq_open/high/low/close` | 避免 `10送10` 或大额分红被误判为暴跌破位或深度回撤 |
| 盘中实时个股合成（恰逢今日除权） | `intraday_selection.merge_intraday_stock_bars` | 若实时快照 `|quote.pre_close - prev_bar.close| >= 0.01`，在内存按 `quote.pre_close / prev_bar.close` 同比缩放历史 `qfq_*` | 保证除权股在盘中早盘即拥有连续无跳空的均线与 RS |

---

### Phase 3：打通 DuckDB `sector_daily` 单轨存储

#### 3.1 落地 `TdxLiveProvider` 并对齐 16:00 收盘入库契约
- **涉及文件**：`sector_rotation/providers/tdx.py`、`sector_rotation/providers/__init__.py`、`sector_rotation/services/sync.py`
- **设计细节**：
  1. 在 `providers/tdx.py` 实现 `TdxLiveProvider(SectorProvider)`：
     - `list_sectors(sector_type)`：调用 `MacClient.get_board_list`，去重校验后返回 `mapping_quality="stable_id"`；
     - `fetch_daily(sector_type, sector_id, start, end)`：根据交易日历与 `(start, end)` 计算最小请求 `count`（避免固定拉 800 根），对满足 `is_final_date(day, fetched_at)` 的日期设置 `status="final"`、`available_at=收盘确认时点`，对未过 16:00 的当日 bar 设置 `status="incomplete"`；
     - `fetch_snapshot(sector_type)`：直接利用 `get_board_list` 返回的板块实时 `price` 与 `pre_close` 生成 `Snapshot(status="realtime")`（单次分页请求完成全板块快照，无需额外调板块排行接口）。
  2. 更新 `services/sync.py`：将 `final_dates` 判定从 `day < started.date() and is_final_date(day, started)` 统一为 `is_final_date(day, started)`，使交易日 `16:00` 之后执行 `sync` 能正常写入当日正式收盘板块日线，与 `members_sync` / `benchmark_sync` / `cli heat` / `cli select` 完全一致。
  3. 在 `providers/__init__.py` 的 `get_provider("tdx")` 中返回 `TdxLiveProvider`，正式打通 `cli sync`、`cli snapshot`、`cli rank`、`cli heat` 与 `dashboard.py`。

#### 3.2 `rotation_runner` 切换至 DuckDB 主存储
- **涉及文件**：`sector_rotation/services/rotation_runner.py`、`sector_rotation/services/hotspots.py`、`sector_rotation/services/stock_selector.py`
- **设计细节**：
  - **盘后（`close`）**：`rotation_runner` 自动增量同步 `benchmark_csi300.csv` → DuckDB `sector_daily`（GN/HY 缺失日补齐）→ DuckDB `members_sync`（当日未同步时增量补齐），随后统一从 DuckDB 读取板块序列、成分股与个股序列构建热点与选股报告；
  - **盘中（`intraday`）**：从 DuckDB 只读加载截至 `T-1` 的已确认 `sector_daily`，仅通过 `TdxLiveProvider` 拉取今日盘中实时板块快照/当日 bar 在内存叠加，彻底移除盘中每 5 分钟落盘数百个 `bars_*.json` 文件的开销（保留 `--dump-raw` 可选调试开关以兼容离线归档需求）。

---

### Phase 4：轻量内置交易时段守护模式（`--watch`）

- **涉及文件**：`sector_rotation/services/rotation_runner.py`
- **设计细节**：
  - 在 `rotation_runner.py` CLI 新增 `--watch`、`--interval 300`、`--close-sync-time 16:05` 参数：
    - **连续竞价时段（`09:30–11:30`、`13:00–15:00`）**：按 `--interval`（默认 5 分钟）循环执行盘中刷新；
    - **午间休市（`11:30–13:00`）**：精准休眠至 `13:00`；
    - **收盘待结算窗口（`15:00–16:05`）**：不发起任何写库采集，休眠至 `16:05`；
    - **盘后确认（`>= 16:05`）**：自动触发一次完整盘后增量同步与 `close` 报告原子发布；生成成功后默认退出（或传入 `--daemon` 休眠至下一交易日 `09:30`）。
  - **单写者锁纪律**：每次循环迭代内按需短连接打开 DuckDB，写入提交后立即 `close()`，休眠期间绝不持有 DuckDB 文件写锁，保障 Streamlit `dashboard.py` 与 CLI 只读查询随时可用。

---

## 4. 测试与验收标准

1. **重试与增量同步测试（`sector_rotation/tests/test_incremental_kline_sync.py`）**：
   - 库内已有 `T-79 ~ T-1` 共 79 根日线时，`T` 日执行 `members-sync` 仅请求 `count=3`，最终库内 80 日数据及板块广度与全量 `count=80` 结果逐字段一致；
   - 模拟 `T-1` 重叠日收盘价偏差 `> 1e-4`，验证自动触发单股 `count=80` 全量回退重刷；
   - 模拟首次 `TdxConnectionError` 断线、二次重连成功，验证采集无损通过且不误触发 `data_validation` `block`。
2. **双口径除权除息测试（`sector_rotation/tests/test_stock_qfq_adjustment.py`）**：
   - 构造 `10 送 10` 除权样本（不复权价从 `20.00` 变为 `10.00`，交易所 `pre_close=10.00`，当日收 `10.50`）：
     - 验证单日 `pct_change = +5.0%`，`is_limit_down == False`（未被误判为 `-47.5%` 暴跌或跌停）；
     - 验证触发按需 `QFQ` 80 日重刷后，除权前 `qfq_close` 自动折算为 `10.00`，跨除权日的 `MA20`、`RS` 与回撤比例平滑连续；
   - 验证未发生除权的普通个股在增量日更时不会发起任何 `Adjust.QFQ` 请求。
3. **DuckDB 单轨与 PIT 防前视回归测试（`sector_rotation/tests/test_tdx_live_provider.py`）**：
   - 验证 `15:30` 执行板块 `sync` 不会写入当日 `status='final'` 记录，`16:05` 执行可正常写入并通过 `scoring_history(as_of=...)` 时间点截断检查；
   - 验证历史快照目录清理逻辑绝不会误删 `sector-rotation-latest.json` 及 `*-close.json` 正在引用的目录；
   - 全量既有离线测试（`python -m pytest -q sector_rotation/tests`）保持 100% 通过。
