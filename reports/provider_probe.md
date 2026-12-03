# 数据源探测报告

探测时间：`2026-12-03T11:30:50+0800`；来源：`ths`；AkShare：`1.18.63`。
串行请求，间隔 1.0 秒，每项最多 3 次。成功/已观察 0 项，失败 2 项。

真实请求失败会原样记为失败；本报告不以 fixture 或本地签名代替网络成功。样本最多保留两行，仅用于核对字段与单位。

## 结果

### concept.signatures

状态：`local`。

```json
{
  "status": "local",
  "functions": {
    "stock_board_concept_name_ths": "() -> pandas.core.frame.DataFrame",
    "stock_board_concept_index_ths": "(symbol: str = '阿里巴巴概念', start_date: str = '20200101', end_date: str = '20250228') -> pandas.core.frame.DataFrame"
  }
}
```

### concept.catalog

状态：`failed`。

```json
{
  "status": "failed",
  "error_type": "ConnectionError",
  "error": "HTTPSConnectionPool(host='q.10jqka.com.cn', port=443): Max retries exceeded with url: /gn/detail/code/307822/ (Caused by NameResolutionError(\"HTTPSConnection(host='q.10jqka.com.cn', port=443): Failed to resolve 'q.10jqka.com.cn' ([Errno 8] nodename nor servname provided, or not known)\"))",
  "attempts": 3,
  "elapsed_seconds": 6.47
}
```

### industry.signatures

状态：`local`。

```json
{
  "status": "local",
  "functions": {
    "stock_board_industry_name_ths": "() -> pandas.core.frame.DataFrame",
    "stock_board_industry_index_ths": "(symbol: str = '元件', start_date: str = '20200101', end_date: str = '20240108') -> pandas.core.frame.DataFrame"
  }
}
```

### industry.catalog

状态：`failed`。

```json
{
  "status": "failed",
  "error_type": "ConnectionError",
  "error": "HTTPSConnectionPool(host='q.10jqka.com.cn', port=443): Max retries exceeded with url: /thshy/detail/code/881272/ (Caused by NameResolutionError(\"HTTPSConnection(host='q.10jqka.com.cn', port=443): Failed to resolve 'q.10jqka.com.cn' ([Errno 8] nodename nor servname provided, or not known)\"))",
  "attempts": 3,
  "elapsed_seconds": 6.522
}
```

## 判定边界

THS 历史接口以板块名称查询。一次目录和历史样本成功只能证明该名称在本次探测时可查询，不能证明代码与名称的历史稳定映射；在另有证据前维持 `name_only` 并禁止不可靠历史合并。EM 代码仅标为稳定 ID 候选，需结合多次探测及来源文档确认。

只有目录、历史字段、涨跌幅单位、收盘状态和 ID 映射均获得证据后，才可认定对应真实数据链路通过 P0。
