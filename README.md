# A 股热点轮动（P0）

本项目处于离线验证阶段。当前环境的真实数据接口和依赖安装受网络阻塞，尚未验证生产可用性；历史板块目录不是 point-in-time 数据，排名仅代表当前目录的观察范围，不是完整历史榜单。不同来源的数据相互隔离。

Python 3.10+，安装 `pip install -r requirements.txt`，然后：

```bash
python -m sector_rotation.cli probe --source tdx
streamlit run sector_rotation/dashboard.py
python -m pytest -q
python -m sector_rotation.benchmarks.p0_performance
```

CLI 的 `--source` 当前仅接受 `tdx`（也是默认值），东方财富 `em` 已退出运行入口。探测结果写入 `reports/tdx-p0-时间戳/`。TDX 正式数据源尚未通过 P0 验证，因此 `sync` 和 `snapshot` 暂不可用；`rank` 和 `heat` 需要已有的 TDX 数据。

支持 `--start YYYY-MM-DD --end YYYY-MM-DD` 和重复 `--sector ID` 指定重抓。同步从 AkShare 获取交易日历，不用自然日替代；日历不可用时明确失败。同步为单进程单写入者；不要同时运行多个同步任务或在写入时启动只读页面。配置环境变量 `SECTOR_DB_PATH`、`SECTOR_REQUEST_INTERVAL`、`SECTOR_REQUEST_RETRIES`、`SECTOR_COVERAGE_THRESHOLD`。默认数据库 `data/sector_rotation.duckdb`。异常行情写入 `reports/quarantine.jsonl`，请勿把模拟数据写入生产库。

历史探测记录见 `sector_rotation/reports/provider_probe.md`。实际来源数据更新时间、字段、板块稳定 ID 和历史覆盖未经现场验证时不得宣称完整或生产可用。性能脚本只使用临时合成库，报告首次查询和 20 次热缓存查询，不访问生产数据库。
