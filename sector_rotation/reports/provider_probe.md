# Provider probe report

Probe time: 2026-12-03 (Asia/Shanghai)  
Runtime: Python 3, AkShare 1.18.63  
Scope: P0 catalog and daily-history candidates, plus capability discovery for snapshots and members.

## Result

All live calls failed before an HTTP response because the execution environment could not resolve the THS and East Money host names. This is a real failed probe, not a mocked success. No live sample rows, coverage range, rate limit, or final update timing could therefore be verified here. Unit and UI work must use isolated fixtures until the probe is rerun in a network-enabled environment.

| Source | Interface | Installed signature | Live result |
|---|---|---|---|
| THS | `stock_board_concept_name_ths` | `()` | DNS failure: `q.10jqka.com.cn` |
| THS | `stock_board_industry_name_ths` | `()` | DNS failure: `q.10jqka.com.cn` |
| THS | `stock_board_concept_index_ths` | `(symbol, start_date, end_date)` | Blocked because catalog/name resolution failed |
| THS | `stock_board_industry_index_ths` | `(symbol, start_date, end_date)` | Blocked because catalog/name resolution failed |
| EM | `stock_board_concept_name_em` | `()` | DNS failure: `79.push2.eastmoney.com` |
| EM | `stock_board_industry_name_em` | `()` | DNS failure: `17.push2.eastmoney.com` |
| EM | `stock_board_concept_hist_em` | `(symbol, period='daily', start_date, end_date, adjust='')` | Blocked by DNS failure |
| EM | `stock_board_industry_hist_em` | `(symbol, start_date, end_date, period='日k', adjust='')` | Blocked by DNS failure |
| EM | `stock_board_concept_cons_em` | `(symbol)` | Signature verified; live request blocked by DNS |
| EM | `stock_board_industry_cons_em` | `(symbol)` | Signature verified; live request blocked by DNS |

Observed failure type was `requests.exceptions.ConnectionError` wrapping `urllib3.exceptions.NameResolutionError`. The EM catalog calls each took about five seconds due to the upstream client's own connection behavior; THS failed immediately. HTTP 429 behavior was not observable.

## Field mapping from installed implementation

These mappings were inspected from the installed AkShare 1.18.63 implementation. They describe what that version attempts to return; they are not evidence of a successful live response.

| Normalized field | THS catalog/history | EM catalog/history | Unit/handling |
|---|---|---|---|
| sector ID | `code` | `板块代码` | String; used as stable provider-local ID |
| sector name | `name` | `板块名称` | Display name only; never a primary key |
| trade date | `日期` | `日期` | Date in Asia/Shanghai market context |
| OHLC | `开盘价/最高价/最低价/收盘价` | `开盘/最高/最低/收盘` | Index points |
| daily change | absent | `涨跌幅` | Percent number, e.g. `4.35` means 4.35% |
| volume | `成交量` | `成交量` | Upstream numeric unit retained; live unit unverified |
| amount | `成交额` | `成交额` | Upstream numeric unit retained; live unit unverified |

THS daily history has no reported percent-change field in this installed implementation. The adapter leaves change null. The sync layer must request the preceding trading day as warm-up and calculate change only after a trading-calendar check, so a missing expected session is never crossed.

EM history supplies `涨跌幅`, which the adapter records as `reported`. EM catalog responses also contain current `涨跌幅`, but no quote timestamp or amount. The adapter exposes these as an independent EM snapshot with `quote_at = NULL`; the caller must label freshness using fetch time. THS has no verified same-basis all-sector snapshot interface and explicitly returns `UnsupportedCapability`.

## Stable IDs and capabilities

- THS catalog code and EM `BK...` code are retained as candidate provider-local stable IDs and exposed with `stable_id` mapping quality for storage isolation. Their stability is not verified: production use requires live samples and repeated observations across catalog refreshes; until then historical mapping completeness must be labeled unknown.
- THS history accepts a name, so the adapter resolves ID to the current catalog name before calling AkShare. This prevents names from becoming storage keys.
- EM history and member interfaces accept the `BK...` ID directly.
- EM members are a current observation only. They must not be backfilled as historical point-in-time membership.

## Request policy

The provider base class serializes calls, defaults to a one-second interval, retries at most three times with exponential backoff and jitter, and raises `RateLimited` immediately for HTTP 429 or recognizable blocking messages so the batch can stop. Other exhausted failures become `ProviderError`; unsupported capabilities raise `UnsupportedCapability`.

## Required rerun before production use

Run the CLI probe in a network-enabled environment and record: sample rows for all four catalogs and four histories, earliest/latest dates, actual volume and amount units, duplicate/missing IDs, OHLC validity, response duration, empty-result behavior, rate-limit behavior, and whether the current-day history is final after 16:00 Asia/Shanghai. Until then the real-data connection remains blocked and the implementation is suitable only for fixture-backed acceptance testing.
