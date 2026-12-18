# A 股热点轮动与双板块共振选股系统

面向 A 股主线识别与板块内强势股筛选的量化研究工具，基于 **Python + DuckDB + easy_tdx** 实现「**概念板块发现机会 + 行业板块验证趋势 + 个股量价决定买卖**」的闭环流水线。

> **研究状态声明**：当前双板块评分权重（概念 60% / 行业 40%）、生命周期确认天数及强势股筛选阈值均为 **V1 初始假设**，未经 M3 独立留出期 V0–V5 消融回测验证前，所有输出均保持 **研究观察** 标签，不构成投资建议。

---

## 1. 功能与里程碑进度

| 阶段 | 核心内容 | 状态 | 主要模块 |
|---|---|---|---|
| **基础轮动与探测（P0–V3）** | `easy_tdx` 隔离探测、五日轮动排名、V3 持续热度评分（`light_v1` / `full_v1`）、盘中缓存与 5 分钟复用 | 已完成 | `benchmarks/tdx_p0_probe.py`, `services/scoring.py`, `services/rotation_runner.py` |
| **热点生命周期与统一单表报告** | 确定性状态机（启动/发酵/高潮/分歧/退潮/未知，含分歧再发酵与首日未知处理）、同源收盘一致性校验、基础观察/启动信号/10 日阶段轨迹单表合并展示 | 已完成 | `services/lifecycle.py`, `services/hotspots.py`, `services/hotspot_validation.py`, `services/rotation_report.py` |
| **M1：点时成分股与真实广度底座** | DuckDB 点时成分股快照（`sector_members`）、全市场个股日线（`stock_daily`）、主板/双创/北交所/ST 精确涨跌停识别、板块真实内部广度聚合（`sector_breadth_daily`） | 已完成 | `storage/schema.sql`, `storage/repository.py`, `services/breadth.py`, `services/members_sync.py` |
| **M2：双板块共振与强势股观察池** | 概念热度 `concept_heat_v1` 与行业强度 `industry_strength_v1` 分轨评分、权重失真门禁、Jaccard 聚类去重、四象限共振与生命周期协同、板块内强势股 Layer-1 筛选、CLI 与报告单表集成 | 已完成 | `services/dual_scoring.py`, `services/clustering.py`, `services/resonance.py`, `services/stock_selector.py`, `cli.py` |
| **M3-A：每日选股验证** | 全量收盘快照、未来收益追踪和同形态对照 | 已接入，样本积累中 | [实施与验收](.omx/plans/m3-a-selection-tracking.md) |
| **M3-B/C/D：交易触发与 V0–V5 消融回测** | 个股缩量回踩/结构突破可插拔触发器、T+1/涨跌停/停牌/滑点执行约束、V0–V5 消融对照与分市场环境评估 | 待实施 | 计划见 `.omx/plans/dual-sector-resonance-stock-selection.md` |

---

## 2. 总体流水线与目录结构

```text
easy_tdx 日终采集（板块日线 + 每日 GN/HY 成分股点时快照 + 个股日线 + 宽基基准 CSV）
  ├─ 概念轨 (GN) ──► concept_heat_v1 (Top 20) ──► 权重失真校验 ──► Jaccard 聚类去重 (≥0.6 合并, 0.3~0.6 关联)
  ├─ 行业轨 (HY) ──► industry_strength_v1 (Top 30%)
  ▼
四象限双板块共振 (S = 0.6 * S_概念 + 0.4 * S_行业) + 生命周期阶段协同 (发酵 / 分歧不破 MA10 优先, 退潮/双高潮规避)
  ▼
板块内强势股初筛 (剔除 ST/退市/停牌/次新<60日/后20%流动性 + 个股 RS 前 20% + [上涨趋势 | 先放量上涨后缩量回踩] + 量价供需健康)
  ▼
机读 JSON (*-hotspots.json / *-selection.json) + 自包含 HTML 报告 (reports/sector-rotation-latest.html)
```

```text
sector_rotation/
├── config.py                    # 统一配置与环境变量（含研究默认阈值声明）
├── cli.py                       # CLI 入口（probe/sync/rank/snapshot/heat/members-sync/select）
├── dashboard.py / ui.py         # Streamlit 只读交互看板
├── providers/                   # 数据源适配与归一化（tdx 为当前唯一运行入口）
├── storage/
│   ├── schema.sql               # DuckDB 表结构（含 PIT sector_members / stock_daily / sector_breadth_daily）
│   └── repository.py            # 原子读写、时间点截断与旧库只读兼容
├── services/
│   ├── calendar.py              # 交易所交易日历（Asia/Shanghai，16:00 收盘确认）
│   ├── scoring.py               # V3 持续热度与基础观察纯计算
│   ├── lifecycle.py             # 生命周期确认状态机与阶段统计
│   ├── hotspots.py              # 热点候选榜、质量门禁、盘中隔离与同源校验
│   ├── breadth.py               # A 股涨跌停判定与板块真实内部广度计算（M1）
│   ├── members_sync.py          # 盘后 PIT 成分股与个股日线采集器（M1）
│   ├── dual_scoring.py          # 概念/行业独立评分与权重失真门禁（M2）
│   ├── clustering.py            # 概念 Jaccard 聚类去重与 20 日收益相关性（M2）
│   ├── resonance.py             # 四象限双板块共振与生命周期协同（M2）
│   ├── stock_selector.py        # 板块内强势股筛选与报告选股解析器（M2）
│   ├── rotation_report.py       # 静态 HTML 报告生成器（含热点单表与选股观察池单表）
│   └── rotation_runner.py       # 按交易时段自动生成/复用最新报告与原子发布
├── benchmarks/                  # TDX P0 探测与本地性能基准脚本
├── reports/                     # 历史探测记录（provider_probe*.md / p2_intraday.md）
└── tests/                       # 离线单元测试与防前视测试（当前 94 passed）
```

---

## 3. 快速开始与常用命令

环境要求：Python 3.10+，安装依赖 `pip install -r requirements.txt`。

### 3.1 生成 / 刷新五日热点轮动与选股报告（推荐统一入口）

```bash
# 一键执行：盘后自动完成 ① 沪深300基准CSV更新 → ② 点时成分股与个股日线采集(members-sync) → ③ 报告生成与原子发布
python -m sector_rotation.services.rotation_runner
```

常用可选参数：
- `--force`：忽略当日缓存，强制重新生成报告（已写入 DuckDB 的当日 `pit_exact` 快照默认直接复用）
- `--force-members-sync`：强制重跑当日 `members-sync`
- `--skip-close-sync`：跳过盘后自动基准与成分股同步
- `--benchmark <csv>` / `--benchmark-name CSI300` / `--db data/sector_rotation.duckdb`：自定义基准或数据库路径（默认已指向沪深 300 与 `data/sector_rotation.duckdb`）

交易时段行为：
- **交易日 9:30–15:00（盘中）**：
  - 生成带「盘中」标识的五日榜（5 分钟内直接复用缓存）；
  - **盘中实时双板块共振选股池（研究观察）**：基于 DuckDB 最近已确认收盘成分股/个股日线底座 + 全市场 A 股实时快照（~1.6s）+ 沪深 300 实时价格，在**内存态**按已开盘分钟数折算全天成交额（`240 / max(elapsed, 15)`，避免早盘放量与权重失真误杀，`09:30–09:45` 额外展示早盘高波动提示），页面提供**胶囊按钮一键切换「盘中实时 / 昨收确认」两个 Tab**，且绝不污染 DuckDB 正式收盘库。
- **交易日 15:00–16:00**：收盘待确认窗口，保留最近有效盘中或盘后报告。
- **交易日 16:00 后（盘后）**：缺少当日完整 `pit_exact` 盘后报告时，自动串行执行 `benchmark-sync`（沪深 300）、`members-sync`（当日尚未同步时）与板块采集，原子发布 HTML、`*-hotspots.json`、`*-selection.json` 及 SHA256 校验元数据；刷新失败自动保留上一份有效报告。
- 默认输出：`reports/sector-rotation-latest.html`（及同名 `.json`、`-hotspots.json`、`-selection.json`）。
- 共振观察池（`candidate_stocks`）保留双板块共振、生命周期和个股强度筛选。没有共振股时，报告会说明筛选原因。独立强势股观察池（`independent_candidate_stocks`）单列通过个股量价筛选但未形成双板块共振的股票，按个股 RS、5 日收益率降序排列，默认最多展示 50 只，不计入共振池。

#### M3-A 每日快照和选股有效性回顾

沿用上述轮动命令。收盘通过校验后，DuckDB 在 `selection_run` 和 `selection_snapshot` 保存可选股票、排除原因、量价形态、象限、截断前排名和实际展示标记。只有正式发布的首个合格批次进入当日统计。相同输入重跑复用批次，修订批次留档。旧 Top50、静态成分股回放和外部选股 JSON 不作正式样本。

后续收盘按交易日更新 T+1、3、5、10 的前复权收益、窗口最大有利及不利变动和基准收益。查询 `selection_outcome_latest` 可获得各版本中的最新标签，百分数字段 5 表示 5%。停牌、缺行情、复权不足及未到期分别处理。无可用样本时不补零。

HTML 的「选股有效性回顾」和同批次 `reports/sector-rotation-latest-selection-review.json` 展示最近 60 个已确认收盘批次。主指标为同日同形态双强组与未共振组的 5 日平均收益差。先按双强有效人数加权各形态差值，再对有配对的日期等权。盘中复用已发布回顾。快照异常时查看命令输出和元数据中的 `selection_tracking`，原报告仍可发布。

### 3.2 离线基于已有原始批次生成报告

```bash
python -m sector_rotation.services.rotation_report \
  --raw reports/tdx-report-20261207-close/raw \
  --calendar <calendar.json> \
  --as-of 2026-12-07 \
  --report-status close \
  --benchmark <宽基基准.csv> \
  --db data/sector_rotation.duckdb \
  --output reports/sector-rotation-20261207-close.html
```

也可以直接传入 `cli.py select` 已生成的收盘选股文件：`--selection reports/selection.json`。

### 3.3 M1 盘后点时成分股与个股日线采集

```bash
# 每日 16:00 收盘确认后执行，写入 DuckDB 并即时聚合 sector_breadth_daily
python -m sector_rotation.cli members-sync \
  --date 2026-12-08 \
  --bars 80 \
  --raw-dir reports/members-20261208
```

### 3.4 M2 双板块共振选股（CLI 独立运行）

```bash
python -m sector_rotation.cli select \
  --end 2026-12-08 \
  --calendar <calendar.csv> \
  --benchmark <宽基基准.csv> \
  --output reports/selection-20261208.json
```

> 历史日期缺失当日成分股快照时，命令会**明确拒绝执行**；仅在研究回放时可显式传入 `--allow-static-members-replay`，结果会强制标注 `static_members_replay` 警告，不得作为策略有效证据。

### 3.5 其他 CLI 与测试命令

```bash
# 隔离探测 TDX 数据源（结果写入 reports/tdx-p0-时间戳/）
python -m sector_rotation.cli probe --source tdx

# 查看 DuckDB 历史排名 / 计算 V3 热度（需已有 TDX 收盘数据）
python -m sector_rotation.cli rank --type concept --days 20 --top 20
python -m sector_rotation.cli heat --type concept --calendar <calendar.csv> --benchmark <benchmark.csv> --benchmark-name CSI300 --model light_v1

# 启动只读交互看板
streamlit run sector_rotation/dashboard.py

# 运行全量离线测试与性能基准
python -m pytest -q sector_rotation/tests
python -m sector_rotation.benchmarks.p0_performance
```

---

## 4. 核心数据与量化风控契约

- **时区与交易日历**：全链路统一 `Asia/Shanghai`，日线收盘最终确认时点为 `16:00`；交易日历取自交易所日历，严禁用自然日推算。
- **点时（PIT）防前视偏差**：所有查询严格满足 `available_at <= known_at`；历史日期缺失点时成分股时严禁静默使用当前成分股回填。
- **盘中与盘后严格隔离**：盘中批次仅更新五日涨跌榜；热点候选、生命周期确认与双板块选股池只使用已确认收盘数据。
- **缺失不静默补零 / 不动态重配权重**：任何必需因子缺失或成分广度覆盖率不足时，完整版模型得分返回 `NULL`；降级轻量版（`light_v1` / `concept_light_v1` / `industry_light_v1`）与完整版通过 `model_version` 严格隔离、禁止混排。
- **数据源与写入隔离**：CLI 当前 `--source` 仅接受 `tdx`（东方财富 `em` 已退出运行入口）；DuckDB 为单进程单写入者，异常行情写入 `reports/quarantine.jsonl`，请勿将模拟数据写入生产库。

---

## 5. 环境变量配置

| 变量 | 默认值 | 说明 |
|---|---|---|
| `SECTOR_DB_PATH` | `data/sector_rotation.duckdb` | DuckDB 数据库路径 |
| `SECTOR_COVERAGE_THRESHOLD` | `0.95` | 板块日线覆盖率门禁阈值 |
| `SECTOR_BREADTH_COVERAGE_THRESHOLD` | `0.90` | 成分股广度覆盖率门禁阈值 |
| `SECTOR_BENCHMARK_CSV` / `SECTOR_BENCHMARK_NAME` | 空 / `configured_benchmark` | 默认宽基基准 CSV 与名称 |
| `SECTOR_MIN_UP_RATIO` / `SECTOR_MIN_MEDIAN_PCT` / `SECTOR_MIN_VOL_UP_RATIO` | `0.50` / `0.0` / `0.25` | 少数权重股拉升失真门禁阈值 |
| `SECTOR_CONCEPT_TOP_N` / `SECTOR_INDUSTRY_TOP_RATIO` | `20` / `0.30` | 概念热度初筛 Top N 与行业强度初筛比例 |
| `SECTOR_JACCARD_CLUSTER_THRESHOLD` / `SECTOR_JACCARD_LINKED_THRESHOLD` | `0.60` / `0.30` | 概念 Jaccard 聚类合并与关联标记阈值 |
| `STOCK_RS_MIN_PERCENTILE` / `STOCK_MIN_LISTING_BARS` / `STOCK_MIN_LIQUIDITY_QUANTILE` | `80.0` / `60` / `0.20` | 板块内强势股 RS、次新天数与流动性过滤阈值 |

完整环境变量定义见 `sector_rotation/config.py`。

---

## 6. 项目文档索引

- **规划与实施文档**：
  - `.omx/plans/dual-sector-resonance-stock-selection.md`：双板块共振选股与 V0–V5 消融回测计划（M3-A 已接入，M3-B/C/D 待实施）
  - `.omx/plans/m3-ablation-validation.md`：M3 每日候选追踪、权重与阈值验证、交易回测及独立留出期验收（分阶段实施）
  - [M3-A 每日候选快照与选股有效性验证](.omx/plans/m3-a-selection-tracking.md)（P0，已接入）
  - `.omx/plans/sector-hotspots-lifecycle.md`：热点候选榜与生命周期追踪方案（已落地）
  - `.omx/plans/easy-tdx-sector-rotation.md`、`sector_rotation_plan.md`：早期系统与 TDX 轮动设计文档
- **探测与验证报告**：
  - `sector_rotation/reports/provider_probe_tdx.md`：`easy_tdx` 数据源 P0 探测记录
  - `sector_rotation/reports/provider_probe.md`、`sector_rotation/reports/p2_intraday.md`：历史数据源与盘中采集评估记录
