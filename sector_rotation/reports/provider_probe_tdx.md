# easy_tdx P0 真实数据探测报告

探测时间：2026-12-04 13:48—13:51（中国标准时间，交易时段）。版本：easy-tdx 1.20.8。状态：P0 未完成，尚不满足正式接入门槛。

## 已验证

- `easy-tdx ping` 返回 45 个标准服务器和 3 个 MAC 服务器测速结果；最快样本分别为 124.70.199.56（97.0 ms）和 121.36.248.138（87.2 ms）。测速不等于接口稳定；实际行情请求选择的服务器未记录。
- `board-list --type HY --count 2000` 返回 128 个条目和 128 个不同代码；GN 返回 269 个条目和 269 个不同代码。这是单次返回数，未确认全量覆盖、分页或跨时间稳定性。字段包含 market、code、name、price、pre_close 和代表股字段。
- 行业渔业 881116、白色家电 881184，概念种业 880710、水产品 880903：`kline SH CODE --count 65` 分别返回 65 根日线，样本首日 2026-08-28，末日 2026-12-04。目录 market=1 对应 SH 的映射仅验证这四项。
- 日线字段包含 datetime、open、high、low、close、vol、amount、float_shares。当天记录在盘中即存在，close 是当时日内值，不能视为收盘价；datetime 当日 00:00 不是报价时间。float_shares 样本有约 1e-40 的异常值，语义未确认，不应使用。
- `board-ranking --type HY --top 3` 和 GN 均返回排行，字段有 code、name、change_pct、amount、vol、main_net_amount、up_count、down_count、member_count，未见报价时间。种业榜单涨幅 1.61%；之前目录 price 1430.38、pre_close 1407.81 算出约 1.60%。请求不同步，不能据此验证精度。
- `board-members 881001 --count 3` 返回三只股票及报价字段，仅是当前成分样本，未验证历史成分或完整覆盖。
- 渔业 `kline SH 881116 --start 8000 --count 1` 返回空数组；无法确定历史起点，不能排除服务端限制。

## 阻塞及未验证

1. 没有同日收盘后和下一交易日快照，收盘确认和修订语义未知。
2. 历史目录、成分股点时快照未知；历史范围必须标记 `universe_unknown`，不能用当前成分回填历史。
3. 板块全量日线耗时、逐板块请求数、失败率、重试、并发限制及全量覆盖率未测；目录分页、代码长期稳定性和其余板块映射未知。
4. 需要对照交易日历逐日核查缺失/停牌/空值，核实成交量及成交额单位，并与独立通达信行情同一时刻或日期比对涨跌幅和误差。实时榜与日线样本非同步，不能据此断言单位或精度。
5. 直接调用 easy_tdx 命令成功；从受限 Python 进程启动命令时，`MacClient.from_best_host` 尝试写 `~/.easy_tdx/config.tmp` 被拒，批量采样失败。此权限错误不是行情服务器故障。应在允许配置写入的环境复测并记录每次服务器。
6. 本次仅一次盘中采样，不构成 P0 验收。关键单位、稳定 ID、完整映射、收盘状态未确认，暂停正式 provider 接入。

## 可复现命令

```sh
.venv/bin/easy-tdx --version
.venv/bin/easy-tdx ping
.venv/bin/easy-tdx board-list --type HY --count 2000
.venv/bin/easy-tdx board-list --type GN --count 2000
.venv/bin/easy-tdx kline SH 881116 --count 65
.venv/bin/easy-tdx kline SH 881184 --count 65
.venv/bin/easy-tdx kline SH 880710 --count 65
.venv/bin/easy-tdx kline SH 880903 --count 65
.venv/bin/easy-tdx board-ranking --type HY --top 3
.venv/bin/easy-tdx board-ranking --type GN --top 3
.venv/bin/easy-tdx board-members 881001 --count 3
.venv/bin/easy-tdx kline SH 881116 --start 8000 --count 1
```

## 2026-12-04 全目录盘中复测

2026-12-04 14:03:53—14:04:15（北京时间）使用 easy-tdx 1.20.8、MAC 服务器 121.36.248.138:7709，逐板块请求 65 根日线；参数及逐项耗时、原始目录和日线见 `reports/tdx-p0-20261204/summary.json` 和 `raw/`。每个板块最多尝试 2 次。本次行业 128/128、概念 269/269 返回非空日线，失败均为 0；目录代码无重复。每个板块均返回 65 根，未发现重复日期、价格缺失或 OHLC 约束异常。非空响应不能单独证明代码长期稳定或映射语义正确。

以新浪交易日历列出的 2026-09-03 至 2026-12-03 最近 60 个交易日核对：每一天均有行业 128/128、概念 269/269 个板块的收盘字段；其中后 59 天均有相邻交易日收盘字段。完整逐日统计见 `reports/tdx-p0-20261204/calendar_validation.json`。该覆盖率以本次当前目录为分母，并非历史点时目录覆盖率，也不代表数据已通过独立行情核对。

目录中的 `pre_close` 与 12 月 3 日日线收盘逐板块比较，行业和概念差值超过 0.01 的板块均为 0。这是同一来源两个接口的内部一致性检查，并非独立行情验证；盘中行情会持续变化。

本次仍未完成收盘后及次日对照、跨日代码稳定性、目录分页边界、独立行情涨跌幅和量额单位核对、历史目录及历史起点验证。此前批次的失败名单无法还原，本次逐板块失败为 0，不代表此前批次或将来批次没有失败。P0 尚未通过，正式接入门槛不变。

复现：`.venv/bin/python sector_rotation/benchmarks/tdx_p0_probe.py --output reports/tdx-p0-20261204 --type ALL --bars 65`。输出目录应为新目录，以免覆盖既有证据。
