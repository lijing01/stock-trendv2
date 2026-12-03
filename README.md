# A 股热点轮动（P0）

本项目处于离线验证阶段。当前环境的真实数据接口和依赖安装受网络阻塞，尚未验证生产可用性；历史板块目录不是 point-in-time 数据，排名仅代表当前目录的观察范围，不是完整历史榜单。不同来源的数据相互隔离。

Python 3.10+，安装 `pip install -r requirements.txt`，然后：

```bash
python -m sector_rotation.cli probe --source ths
python -m sector_rotation.cli sync --source ths --type concept --days 60
python -m sector_rotation.cli sync --source ths --type industry --days 60
python -m sector_rotation.cli rank --source ths --type concept --days 20 --top 20
streamlit run sector_rotation/dashboard.py
python -m pytest -q
python -m sector_rotation.benchmarks.p0_performance
```

支持 `--start YYYY-MM-DD --end YYYY-MM-DD` 和重复 `--sector ID` 指定重抓。同步从 AkShare 获取交易日历，不用自然日替代；日历不可用时明确失败。同步为单进程单写入者；不要同时运行多个同步任务或在写入时启动只读页面。配置环境变量 `SECTOR_DB_PATH`、`SECTOR_REQUEST_INTERVAL`、`SECTOR_REQUEST_RETRIES`、`SECTOR_COVERAGE_THRESHOLD`。默认数据库 `data/sector_rotation.duckdb`。异常行情写入 `reports/quarantine.jsonl`，请勿把模拟数据写入生产库。

详见 `reports/provider_probe.md`。P1 盘中快照与 P2 选股/回测尚未实现。实际来源数据更新时间、字段、板块稳定 ID 和历史覆盖未经现场验证时不得宣称完整或生产可用；THS 与 EM 的历史映射均须验证后才可同步。性能脚本只使用临时合成库，报告首次查询和 20 次热缓存查询，不访问生产数据库。
