# A 股热点轮动系统实施计划（PLAN）

版本：V1.0 | 状态：待实施 | 技术栈：Python / AkShare / DuckDB / Streamlit

## 1. 目标与范围

复刻同花顺「热点轮动」：以交易日为列、涨幅排名为行，每个单元格展示板块名称和涨跌幅；支持概念/行业切换、Top N、历史日期范围、盘中与收盘状态区分。最终将热点作为选股系统的上游过滤器。

实施顺序：V1 历史轮动 → V2 盘中快照 → V3 热点持续性 → V4 选股与回测。V1 必须独立可用；后续阶段不得阻塞 V1。默认最近 20 个交易日、Top 20、同花顺概念板块。默认参数均可配置，不代表已验证最优值。

非目标：复刻同花顺专有 AI 景气度、保证与官方榜单完全一致、自动实盘交易、绕过数据源访问限制。

## 2. Coding Agent 执行约束

- [ ] 首先检查现有仓库、依赖、数据库 schema、数据更新入口和测试约定；输出实际改造文件清单，优先复用现有模块。
- [ ] 在修改代码前完成接口探测，记录 AkShare 版本、真实字段、样例数据、请求限制及失败类型；接口不可用时不得伪造成功。
- [ ] 按下列阶段小步提交，每阶段运行测试；禁止无关重构、删除现有数据或覆盖现有策略。
- [ ] 无现有仓库时按本文建议目录创建独立项目；已有项目时适配现有结构。
- [ ] 所有时间使用 Asia/Shanghai；历史交易日使用交易日历，不用自然日推算。
- [ ] 生产数据和模拟 fixture 严格隔离；缺失数据不得填零或静默前向填充。

## 3. 数据源与探测（P0）

| 来源 | 候选接口 | 用途 |
|---|---|---|
| THS | stock_board_concept_name_ths | 概念板块目录 |
| THS | stock_board_concept_index_ths | 概念历史行情 |
| THS | stock_board_industry_name_ths | 行业目录 |
| THS | stock_board_industry_index_ths | 行业历史行情 |
| EM | stock_board_concept_name_em / stock_board_industry_name_em | 独立实时板块榜单 |
| EM | stock_board_concept_hist_em / stock_board_industry_hist_em | 独立历史行情 |
| EM | stock_board_concept_cons_em / stock_board_industry_cons_em | 成分股快照 |

以上为候选接口，必须以安装版本的文档、签名及实际返回结果验证，不假设所有接口持续可用。文档入口：https://akshare.akfamily.xyz/ 。THS 实时全板块接口未确认；若无法取得同口径快照，THS 页面只显示已收盘历史，EM 页面独立显示盘中数据。不得将 EM 行情冒充 THS 行情。

- [ ] 建立 probe 脚本：每类接口取少量样本，验证代码、名称、日期、收盘价、涨跌幅、成交量/额及单位。
- [ ] 优先使用来源提供的日涨跌幅；无该字段时以相邻有效交易日收盘计算 `100 * (close / prev_close - 1)`，首日缺前收时置 NULL。缺失中间交易日不得跨日计算。
- [ ] 记录涨跌幅来源（reported/calculated）、抓取时刻、单位、数据状态、原始来源。
- [ ] 验证板块稳定 ID；不能仅用名称作为主键。无法确认 ID 时标记映射质量，禁止不可靠的历史合并。
- [ ] 默认单并发、请求间隔 1 秒、最多 3 次重试（指数退避+抖动），遇 429/封禁遵守服务限制并停止批次；参数可配置。
- [ ] 输出 `reports/provider_probe.md`，包含成功/失败、字段映射、历史覆盖、实时能力和实际可用方案。

## 4. 架构与目录

```text
sector_rotation/
  config.py
  providers/{base,ths,em}.py
  storage/{schema.sql,repository.py}
  services/{calendar,sync,ranking,heat,selection}.py
  cli.py
  dashboard.py
  tests/{fixtures,test_provider,test_sync,test_ranking,test_heat,test_no_lookahead}.py
  reports/
  README.md
```

Provider → Normalize → Validate → DuckDB → Ranking/Heat → Streamlit / Stock Selector。

Provider 约定：`list_sectors(type)`、`fetch_daily(sector_id,start,end)`、`fetch_snapshot(type)`、`fetch_members(sector_id)`；不支持的能力显式返回 UnsupportedCapability。业务层不依赖中文原始字段。DuckDB 单写入者，UI 只读或通过统一服务读取；避免多个进程同时写同一数据库。

## 5. 数据库（P0）

```sql
CREATE TABLE IF NOT EXISTS sector_info (
  source VARCHAR NOT NULL, sector_type VARCHAR NOT NULL,
  sector_id VARCHAR NOT NULL, sector_name VARCHAR NOT NULL,
  first_seen DATE, last_seen DATE,
  PRIMARY KEY(source, sector_type, sector_id)
);
CREATE TABLE IF NOT EXISTS sector_daily (
  source VARCHAR NOT NULL, sector_type VARCHAR NOT NULL,
  sector_id VARCHAR NOT NULL, trade_date DATE NOT NULL,
  sector_name VARCHAR NOT NULL,
  open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
  pct_change DOUBLE, pct_method VARCHAR,
  volume DOUBLE, amount DOUBLE,
  fetched_at TIMESTAMPTZ NOT NULL, available_at TIMESTAMPTZ,
  status VARCHAR NOT NULL,
  PRIMARY KEY(source, sector_type, sector_id, trade_date)
);
CREATE TABLE IF NOT EXISTS sector_snapshot (
  source VARCHAR, sector_type VARCHAR, batch_id VARCHAR,
  sector_id VARCHAR, sector_name VARCHAR, trade_date DATE,
  quote_at TIMESTAMPTZ, fetched_at TIMESTAMPTZ,
  pct_change DOUBLE, amount DOUBLE, status VARCHAR,
  PRIMARY KEY(source, sector_type, batch_id, sector_id)
);
CREATE TABLE IF NOT EXISTS sync_batch (
  batch_id VARCHAR PRIMARY KEY, source VARCHAR, sector_type VARCHAR,
  trade_date DATE, started_at TIMESTAMPTZ, finished_at TIMESTAMPTZ,
  expected_count INTEGER, valid_count INTEGER, failed_count INTEGER,
  status VARCHAR, error_summary VARCHAR
);
CREATE TABLE IF NOT EXISTS sector_members (
  source VARCHAR, sector_type VARCHAR, sector_id VARCHAR,
  stock_code VARCHAR, observed_at TIMESTAMPTZ,
  PRIMARY KEY(source, sector_type, sector_id, stock_code, observed_at)
);
CREATE TABLE IF NOT EXISTS sector_heat_daily (
  source VARCHAR, sector_type VARCHAR, sector_id VARCHAR,
  trade_date DATE, model_version VARCHAR, score DOUBLE,
  rs_score DOUBLE, persistence_score DOUBLE, amount_score DOUBLE,
  trend_score DOUBLE, breadth_score DOUBLE, stage VARCHAR,
  available_at TIMESTAMPTZ,
  PRIMARY KEY(source, sector_type, sector_id, trade_date, model_version)
);
```

增量写入采用事务及幂等 upsert；失败不覆盖历史有效记录。日线与盘中分表，只有已确认收盘数据进入正式日线排名。批次保留完整性状态。历史目录未覆盖时标记 universe_unknown，禁止宣称完整历史榜单。生产迁移前备份，先检查现有表冲突。

## 6. V1：历史热点轮动（P0）

### 6.1 数据同步

- [ ] 初次同步最近 60 个交易日，额外抓取前一交易日及指标所需预热窗口；支持 start/end 指定范围。
- [ ] 对每个板块识别缺失日期，增量补齐；支持失败断点重跑、指定板块重抓、重跑无重复。
- [ ] 收盘后默认 16:00 更新（北京时间），若来源尚未完成收盘更新则记录 incomplete，后续重试；非交易日不创建虚假行情。
- [ ] 每个日期独立记录已知板块覆盖率；默认覆盖率 ≥95% 才允许显示正式排名，否则显示不完整及缺失数量。历史板块总数未知时仅标记观察范围内排名。
- [ ] 校验主键唯一、数值有限、OHLC 合法（若提供）、涨幅单位一致；异常值进入隔离报告而非直接删除。

### 6.2 排名引擎

```sql
WITH ranked AS (
  SELECT trade_date, sector_id, sector_name, pct_change,
    ROW_NUMBER() OVER (
      PARTITION BY trade_date
      ORDER BY pct_change DESC, sector_id ASC
    ) AS rank
  FROM sector_daily
  WHERE source = ? AND sector_type = ?
    AND trade_date BETWEEN ? AND ?
    AND status = 'final' AND pct_change IS NOT NULL
)
SELECT * FROM ranked WHERE rank <= ?
ORDER BY trade_date DESC, rank ASC;
```

先对当日全部合格板块排名，再取 Top N；不允许先过滤 Top N 个板块再算排名。相同涨幅用稳定 ID 打破平局。涨幅全为负也正常排名；Top N 大于有效数量时保留空单元格。排名结果附 coverage、数据来源、状态和 as_of。

### 6.3 Streamlit 页面

- [ ] 页面名称：热点轮动。顶部筛选：数据源、行业/概念、Top 5/10/20/50、最近 5/10/20/60 交易日及日期区间。
- [ ] 行为排名，列为日期（最新在左），单元格两行显示板块名及带符号百分比（2 位小数）；上涨红色，下跌绿色，平盘灰色；固定排名列、横向滚动。
- [ ] 点击板块或使用独立板块选择器展示历史排名、日涨幅、5/10/20 日收益；V1 不依赖成分股接口。
- [ ] 显示最后更新时间、覆盖率、数据源、收盘/不完整状态；无数据、接口失败和非交易日均有明确提示。
- [ ] 支持导出长表 CSV（日期、排名、板块 ID、名称、涨幅、数据源、状态），UTF-8 BOM。
- [ ] 可使用 Streamlit dataframe 或经转义的 HTML 表格；不得为了交互引入不必要的独立前端。

### 6.4 V1 验收

使用用户截图作为离线 UI fixture（非真实行情验证）：12-03 盘中民爆 5.50、氟化工 4.35、环氧丙烷 4.33、中船系 4.23；12-02 华为昇腾 6.56、MLOps 6.04、华为盘古 5.78、华为欧拉 5.75；12-01 稀土永磁 5.03、MLCC 2.17、兵装重组 1.97、金属钴 1.89。截图数值按百分数保存；12-03 不进入正式历史收盘排名。测试可使用独立的 snapshot fixture 展示。

- [ ] 排名与人工排序样本 100% 一致，日期倒序正确，平局确定性一致。
- [ ] 同一批次重复运行无重复记录，模拟失败后重跑可恢复。
- [ ] 数据源及板块类型隔离；缺失值不参与排名；不足 N 时不补假数据。
- [ ] 本地 300 板块 × 250 日合成数据，排名查询及页面数据准备 P95 ≤2 秒（记录机器、缓存状态，不含网络与浏览器渲染）。
- [ ] UI 可启动，筛选项、导出功能正常，全部单测通过。

## 7. V2：盘中热点（P1）

- [ ] 交易时段 09:30–11:30、13:00–15:00，默认每 5 分钟抓取一批全板块快照；只在交易日运行，接口限制优先。
- [ ] 使用同一 batch_id 排名，不拼接不同批次；有报价时间时检查时间跨度（默认 ≤120 秒），无报价时间则明确标注仅有抓取时间。
- [ ] 最新有效批次显示为「今日盘中」列；过期（默认 >10 分钟，仅交易时段）或不完整显示警告；保留上次有效批次，不冒充最新。
- [ ] THS 不能获取同口径实时数据时禁用对应功能并解释；EM 可独立运行。
- [ ] 收盘正式日线独立更新，不能将盘中涨幅直接覆盖收盘值。
- [ ] 增加排名历史热力图：每板块最近 N 日排名，缺失灰色；支持按持续性排序。

## 8. V3：持续性热点评分（P1）

### 8.1 特征定义（仅已收盘数据）

设 P(x) 为当日同来源、同类型合格板块的百分位得分（0–100，值越大越强；平局平均秩，单样本不给分）。R(k)=close[t]/close[t-k]-1；使用交易日对齐。

| 因子 | 权重 | V1 明确算法 |
|---|---:|---|
| RS | 25% | 0.5×P(R5−市场R5)+0.5×P(R10−市场R10)；市场基准默认全 A 股可用宽基指数，需配置并记录 |
| 持续性 | 25% | 最近5个完整交易日进入Top20次数/5×100 |
| 成交额扩张 | 20% | P(最近3日平均成交额/此前20日平均成交额)，分母不含最近3日 |
| 趋势 | 15% | 25×满足项数：close>MA5、close>MA10、MA5>前日MA5、MA10>前日MA10 |
| 广度 | 15% | 50×上涨成分股占比 + 50×收盘站上MA10成分股占比，占比取0–1 |

总分为加权和。任一必需因子缺失则 full_v1 分数为 NULL，不动态重分配权重。可单独实现 light_v1（RS 40%、持续性 35%、趋势 25%），明确显示模型版本，禁止混排。使用同一时点可见的成分股，广度覆盖不足（默认90%）置 NULL。RS 的同日横截面排名在减去同一基准时与绝对收益排名相同，另保留超额收益原值供解释。

### 8.2 热点阶段（启发式标签，不是预测）

按优先级评估：退潮 → 分歧 → 高潮 → 发酵 → 启动 → 普通。

| 标签 | 初始规则 |
|---|---|
| 退潮 | 前5日至少2次Top20，当前排名>50，且R3<0 |
| 分歧 | 前5日至少2次Top20，当日涨幅<0，且收盘≥MA10 |
| 高潮 | 当前Top5，成交额比≥1.8（采用上文定义），上涨家数占比≥0.8 |
| 发酵 | 近5日≥3次Top20，RS得分≥70，且趋势得分≥75 |
| 启动 | 当前Top20，前3日均未进Top20，且当日涨幅>0 |
| 普通 | 其余有效样本；关键字段缺失时显示未知而非普通 |

- [ ] 输出每个标签触发依据、因子原值与得分。
- [ ] 同类概念去重作为独立可选功能：使用当时可见成分股 Jaccard 相似度≥0.6 聚类；按得分最高选代表；无历史成分股时不做历史去重。
- [ ] 评分模型及阶段阈值版本化，可配置但不得用留出集调参。

## 9. V4：连接选股系统与回测（P2）

- [ ] 热点板块池：同一来源、同一类型、同一模型中按分数 Top20；持续性过滤默认近5日≥2次Top20、RS得分≥70。
- [ ] 使用有效日期对应的成分股映射，个股去重并保留所属热点及最高板块分数；个股 RS 采用可交易股票池5/10日收益百分位，初始阈值前20%。
- [ ] 接入已有 MA10 向上 + 缩量回踩 + 放量收复 MA5 策略，保持原有买卖规则和仓位不变；仅增加候选池过滤，避免混淆增益归因。
- [ ] 收盘信号最早下一交易日执行；涨跌停不可成交、停牌、T+1、费用、滑点及流动性约束沿用并核验现有回测引擎。
- [ ] 历史板块目录和成分股必须具备 point-in-time 数据，不能以当前成分回填；仅有现时快照时从真实采集日开始前向验证，历史相关实验标注不可用，不发布误导性回测收益。
- [ ] 对照实验 A 原策略；B +当日涨幅Top20；C +持续性热点；D +持续性热点+个股RS。统一测试期间、交易成本、执行规则、资金、仓位限制和基准。
- [ ] 按时间滚动训练/验证，保留最后独立留出期；比较净收益、年化、最大回撤、胜率、盈亏比、交易数、换手、板块集中度。对 Top N（10/20/30）、持续天数（2/3/4）、RS阈值（60/70/80）做局部敏感性测试。
- [ ] 初始上线门槛：留出期扣费收益优于基线且为正、最大回撤不劣于基线、多数局部参数场景改善且具足够交易样本（默认≥50笔）。不满足则保留研究功能，不认定策略有效；门槛需在测试前锁定。

## 10. CLI、配置及运行合同

以下为需要实现的命令，不是当前已可运行的程序。安装后应在 README 中提供实际运行方式。

```bash
python -m sector_rotation.cli probe --source ths
python -m sector_rotation.cli sync --source ths --type concept --days 60
python -m sector_rotation.cli sync --source ths --type industry --days 60
python -m sector_rotation.cli rank --source ths --type concept --days 20 --top 20
streamlit run sector_rotation/dashboard.py
pytest -q
# V2+
python -m sector_rotation.cli snapshot --source em --type concept
python -m sector_rotation.cli schedule
# V3+
python -m sector_rotation.cli heat --source ths --type concept --model light_v1
```

配置项：DB 路径、时区、来源、板块类型、请求并发/间隔/重试、日期范围、Top N、数据覆盖率阈值、刷新周期、基准、模型版本。使用配置文件及环境变量，不提交密钥；依赖锁定版本。日志记录 batch_id、耗时、请求数、失败和覆盖率。

## 11. 测试矩阵

| 测试 | 必须覆盖 |
|---|---|
| Provider | 字段变化、空返回、限流、超时、单位换算 |
| Storage | 幂等写入、事务回滚、断点恢复、来源隔离 |
| Ranking | 平局、负涨幅、空值、不完整批次、跨日期、Top N |
| Calendar | 周末、节假日、盘中/收盘、跨日时区 |
| Heat | 手算样本、预热不足、缺失因子、边界值 |
| Bias | 未来数据变化不影响过去信号，成分股可见时间校验 |
| UI | 日期列、颜色、状态提示、CSV 导出 |

网络集成测试单独标记，默认单元测试使用离线 fixture；不得以 mock 成功代替真实接口探测。交付时记录通过/失败/跳过及原因。

## 12. 交付与阶段门禁

- [ ] P0：接口探测报告、schema 迁移、V1 同步与排名、轮动页面、README、测试报告。
- [ ] P1：盘中能力报告、定时任务、热力图、热度模型和阶段解释。
- [ ] P2：点时成分股、选股接口、对照回测报告及参数敏感性结论。
- [ ] 每阶段提交实际变更文件、运行命令、测试结果、未解决问题及下一阶段依赖。

**当前执行指令：只启动 P0，完成 V1 验收后再扩展。** 不要求一次性实现全部阶段；数据源无法获取时先交付离线 fixture 验证的功能，并明确标注真实数据接入阻塞，不宣称生产可用。

## 13. 已知假设与限制

本计划基于用户截图及前述设计，尚未读取实际项目仓库，也未现场调用 AkShare 接口验证可用性。技术栈、初始参数、阶段门禁均为实施建议。截图为盘中观察样例，不能作为官方收盘基准；不同供应商的指数口径、历史目录、成分股及价格精度均可能不同。优先保证数据可追溯和排名正确，而非强求与同花顺完全一致。
