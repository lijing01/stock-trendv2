# 弱转强观察榜 v1 实施计划

[测试与上线验收方案](weak-turn-test-spec.md)

**目标**　在每日轮动报告回答三个问题。昨天为什么弱，今天靠什么转强，次日还有没有观察价值。默认研究 A 股短线日线修复，T 收盘生成，T+1 观察，跟踪至 T+5。允许空榜。竞价反包、盘中推送、自动下单不在首版。以下数值是待验证假设，分数不代表胜率。

## 决策与依据

优先保证时间可追溯、与原策略可比较、失败不影响原报告。沿用原双强榜成本低，但 services/stock_selector.py 的 screen_strong_stocks 默认 RS 门槛 80，且已有放量拉升缩量回调形态，会提前筛掉部分修复股。纯全市场反弹榜方便回放，却不能回答板块是否同步。选用独立全市场信号加板块确认，保留纯信号对照，代价是单独存档与等待新样本。暂缓竞价模型，日线无法还原竞价过程。

2026-12-21 只读核查 stock_daily 有 222 个交易日，sector_members 仅 12-18、12-21 为 pit_exact，sector_heat_daily 为空，market_regime_daily 和 selection_run 各 2 行。禁止用当前成分回填历史。今天 validation 为 warn，即使个股同步完整也只显示诊断。

## 可直接编码的规则

所有日期按项目交易日历偏移。收盘决策时刻记为 K，拒绝任何晚于 K 的输入。价格比较用同一批次同一基准前复权 OHLC，成交量用原量，交易状态用原行情。未能确认复权连续性、窗口缺值或分母非正均排除并计数。收益率用小数，MA 包含截止日。

1. 基础池 U。复用 stock_selector 的基础可交易判定至流动性过滤为止，至少 60 根有效日线，去 ST、退市、停牌及成交额后 20%，不继承强股形态和 RS。要求最近 21 日连续有效，T 涨跌停、一字板仅记录，排除出 U。
2. 昨弱 W。T−1 收盘低于当日 MA5，且 C[T−1]/C[T−4]−1 在 [−8%,−2%]，C[T−1] ≥ 当日 MA20 × 0.97。限定短期回撤，避免把持续大跌都当作修复。
3. 今强 S。W 同时满足 T 收益 [2%,7%]、收盘高于昨日最高且站上今日 MA5、量比 V[T]/前五日均量 ≥1.3、收盘位置 L=(C−最低)/(最高−最低) ≥0.7。收盘恰等于昨高或均线不算。例，昨收 9.70、三日前 10、昨 MA5 为 9.85、昨 MA20 为 9.90、昨高 9.90，今收 10、MA5 为 9.84、高低 10.05/9.65、量比 1.6，满足 W 和 S。
4. 板块确认 B。只用当日截至 K 的精确行业成分，按行业去重，计算有效成分中 T 上涨家数占比 b 和收益中位数 m，剔除目标股自身；有效样本至少 10 且覆盖其余成员 ≥80%。要求 b≥55%、m>0、个股收益>m。多行业取有效覆盖率最高者再按 ID 升序，先定行业再判断。概念热点、生命周期、市场环境仅同批次展示，缺失标未知。行业缺失单列未知，不当成确认失败。
5. 排名。令 f(x)=min(1,max(0,x))。基础分 A=30f((C/昨高−1)/0.04)+25f((量比−1)/1.5)+25L。总分 A+20b。S 且 B 通过者按总分降序、代码升序，每行业最多 2，只取前 5。其余保留原因。卡片列昨弱、突破幅度、量比、行业广度、分项、原双强榜是否重合、昨高与 T 低点。T+1 开盘回落至昨高（T−1 高点）或以下标修复失效，高于 T 收盘 3% 以上标高开跳过。次日标签独立写入，不能改写原榜。

## 实施顺序与交付物

|阶段|任务与文件（相对 sector_rotation/）|完成条件|
|---|---|---|
|P0 1天|先为 services/stock_selector.py 基础池补特征测试，再提取共用函数。核查 storage/repository.py 日期、复权、成交额单位及可用时间|旧榜、剔除计数不变，输出分日覆盖表|
|P1 2天|新增 services/weak_turn.py 纯函数 evaluate(bars, calendar, members, as_of, known_at, config)，config.py 固化版本。新增 benchmarks/weak_turn_replay.py 只读回放|输出 U→W→S→B→Top5 数量、失败原因和对照，历史缺成分只算 A|
|P2 2天|新增 services/weak_turn_tracking.py、storage/schema.sql 独立表及 repository 方法，接入 services/rotation_runner.py 同批收盘内存输入|可重跑、可追溯，旧 selection_snapshot 与分组不变|
|P3 1天|services/rotation_report.py 增加独立折叠区，runner 将 sector-rotation-latest-weak-turn.json 纳入 _publish_bundle 和缓存校验|展示观察榜、诊断、空榜和数据日期，旧报告兼容|
|P4 2天加样本等待|新增 services/weak_turn_review.py，每日收盘更新成熟结果，报告展示配对比较、覆盖和风险|通过配套测试及前向门槛后才允许改称推荐榜|

估计单人 8 个开发日，不含等待数据。P1 后可并行开发存档与页面模拟数据。先开 shadow 仅存档，再开 observe 展示实验榜。关闭开关停止生成、忽略旧文件并保留历史。

## 发布与存档

沿用 selection_tracking.py 的校验语义，独立于原榜是否有候选。仅 tdx、同日 close、pit_exact、validation=pass 且输入时间可证时冻结。warn/error 或缺整批数据返回 unavailable 和原因，盘中只读最近已发布合格收盘榜并醒目标日期。合格零命中为 empty，不能沿用旧名单。新增 JSON 含 schema_version、strategy_version、run_id、trade_date、known_at、status、funnel、items、reasons。HTML 与 JSON 同源，元数据记录摘要，缓存要求版本与摘要匹配。

独立 weak_turn_run 存输入、代码和参数摘要、状态与首次发布标识；weak_turn_snapshot 按 run_id+code 保存全 U 的因子、分组、行业、排序、展示标志和当日基准价格；weak_turn_outcome 按 run_id+code+horizon+评估版本存后验。相同输入幂等，变更生成新版本，首个成功发布为主样本。先暂存，再发布，核对文件摘要后确认；中断按摘要恢复，未发布不计入回顾。计算异常降级并清除新模块引用，整包写失败沿用旧包并报警，禁止混批。首发升级缓存键，防止当天旧缓存漏掉新模块。

## 接入细节与初筛证据

- 复用 services/sector_capital_judge.py 现有 TAG_WEAK_TO_STRONG（前日走弱或退潮、今日修复），按同批行业 ID 展示「股板同步修复」，与个股信号分列并做分层统计。历史不足标未知，不重复加分。行业广度复用 breadth.py 有效性口径，聚合表无法扣除自身，需从成分明细算。
- 12-21 本地只读 SQL 按股票最近若干行粗筛，1397 只满足昨弱价格条件，70 只再满足今强价量条件。未校验连续交易日、基础池与行业，仅确认规则有样本，非正式名单或收益证据。
- 既有 selection_outcomes.py 持有期为 1/3/5/10，基准价格须另算。开盘标签仅供事后分层，禁止看到开盘价再假设按同价成交。所有跨日价格比较须把两端换算到同一基准，保存当期因子，不能混用两次拉取的前复权绝对价。
- P0 共享函数只返回基础池与诊断，保持旧结果结构、原因文本和排序。outcome 必存次日前复权开盘、实际退出日、延期天数、成本版本和成交判定原因。配置持久化 shadow → observe → recommend，推荐状态须绑定策略版本和通过的评审记录，版本变化退回 shadow。

## 状态及例外合同（优先于阶段表简写）

- P1 无点时行业成分时只按 A 降序、代码升序输出 stock_signal_top5 诊断榜，不限行业，B=unknown，正式 Top5=null，不计入推荐门槛。完整漏斗由构造的精确成分用例验收。
- storage/schema.sql 新增 weak_turn_policy_review 追加式表，以 review_id 为主键，保存 strategy_version、code_digest、params_digest、state、metrics_json、reviewed_at、verdict、review_digest。精确匹配版本及两种摘要的最新记录决定状态，无匹配或摘要异常退回 shadow。通过技术验收且至少一次合格影子发布后写 observe。只有指标达标且人工评审通过的记录允许 recommend。测试旧审批、篡改、参数变化、无成分回放。
