# 数据源探测（2026-12-03）

本机 AkShare 1.18.63。实际 THS/EM 接口请求因网络 DNS/代理解析失败，未获得返回；未验证真实字段、样本、历史覆盖、涨幅单位、限流阈值或稳定 ID。不能以离线模拟结果代替真实探测。

本地签名：`stock_board_concept_name_ths()`、`stock_board_industry_name_ths()`；`stock_board_concept_index_ths(symbol, start_date, end_date)`、`stock_board_industry_index_ths(symbol, start_date, end_date)`。EM 接口签名可执行 `python -m sector_rotation.cli probe --source em` 查看。拟使用的字段映射位于各 provider，尚未验证；交易日历同样依赖远端。

THS 历史以名称查询，代码到历史名称映射未确认，当前标记 name_only 并阻止同步写入，避免不可靠合并。THS 同口径盘中能力未确认，明确不支持；EM 快照实现未经过真实验证。网络恢复后须实际取样确认字段、单位、目录与历史对应关系及请求限制，再解除对应限制并完成 V1 验收。
