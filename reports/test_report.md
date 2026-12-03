# P0 验证记录

2026-12-03，macOS，Python 3.10。执行：

```bash
/Users/jing.li7/personal/stock-trend/.venv/bin/python -m pytest -q sector_rotation/tests
/Users/jing.li7/personal/stock-trend/.venv/bin/python -m compileall -q sector_rotation
git diff --check
```

补充验证：使用项目虚拟环境中的 DuckDB 1.5.6，并从本机已有虚拟环境加载 pytest 和 pandas，运行 `PYTHONPATH=/Users/jing.li7/personal/stock-trend/.venv/lib/python3.10/site-packages .venv/bin/python -m pytest -q sector_rotation/tests`，结果为 23 passed。Python 编译和 diff 格式检查通过。离线测试涵盖接口错误及映射边界、交易日、存储、页面渲染辅助函数及截图 fixture；fixture 不是真实行情验证。

依赖安装受代理 DNS 解析失败阻塞，去掉代理后 pypi.org 同样无法解析；THS 真实探测的失败记录见 `reports/provider_probe.md`。当前 THS、EM 历史 ID 映射均未验证，禁止据此写入正式行情。

尚未完成：Streamlit 启动及浏览器筛选/导出测试；`python -m sector_rotation.benchmarks.p0_performance` 的 300×250 性能测试；真实字段、单位、稳定 ID、覆盖、收盘状态和端到端验收。恢复依赖和网络后必须执行并记录结果。当前不能宣称 P0/V1 验收或生产可用。
