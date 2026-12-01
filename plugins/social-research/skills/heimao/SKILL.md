---
name: heimao
title: 黑猫投诉调研
description: 通过 Apify MCP 采集黑猫投诉公开记录，核对品牌与投诉对象，定位企业主页，按时间筛选并保留投诉原文和处理进度。
---

# 黑猫投诉调研

## 适用场景与工具可见性

调查品牌、产品或服务的公开消费投诉、常见问题和处理进展。开始前确认角色工具列表里有 `zhorex--weibo-scraper`、`get-actor-run` 和 `get-dataset-items`。缺少工具时记录黑猫取证缺口和已知原因。

## 定位主体

1. 明确品牌、产品或车型、目标投诉对象以及北京时间的起止日期。区分品牌运营方、制造商、经销商、门店和售后服务方。
2. 优先使用用户提供或已核实的黑猫企业主页。也可以用可用的公开搜索工具，以“品牌全称／运营主体 + 黑猫投诉”定位 `tousu.sina.com.cn` 的企业页。用页面显示的投诉对象与目标主体交叉核对，同名或代理主体分别记录。
3. 保留 `https://tousu.sina.com.cn/company/view/?couid=…` 企业页或其中的数字 `couid`。品牌名和工商信用代码用于查证主体，Actor 的公司参数使用核实过的黑猫企业页或 `couid`。主体无法确认时，记录候选及缺口。空列表会读取全国公开动态流，仅在任务明确需要跨主体样本时使用。

## Actor 输入与采集

直接调用 `zhorex--weibo-scraper`，以当前工具 Schema 为准。

| 字段 | 用法 |
| --- | --- |
| `mode` | 固定传英文枚举 `complaints` |
| `complaintCompanyIds` | 字符串数组，元素为核实的数字 `couid` 或企业页 URL |
| `maxResults` | 正整数，整个运行共享的投诉结果数上限，Actor 默认 100。小样本先取 5–10 条，多主体按输入顺序共用上限 |
| `waitSecs` | 0–45 的整数，默认 30，控制 MCP 等待终态的时间 |

1. 为明确的调研问题启动一次 Actor，小样本优先选一个主体。Apify 按事件计费，采集条数与启动次数影响费用。调用前查看 [Actor 价格](https://apify.com/zhorex/weibo-scraper/pricing)，按需要设置 `maxResults`，把追加运行留给明确的取证缺口。
2. 使用 Actor 返回的 `runId`，在到达终态前通过 `get-actor-run` 有限轮询。失败、超时或取消时记录状态和原因。缺少可查询 ID 时记录取证缺口，并根据任务需要和剩余预算决定是否重新采集。
3. 在 `SUCCEEDED` 后取 `storages.datasets.default.id`，用 `get-dataset-items` 的 `datasetId`、`limit` 读取；需要时按返回的 `fields` 缩小字段，并用 `offset` 读同一数据集。仅引用实际返回的 `items`。
4. 黑猫企业列表按近期活动排列。使用 `createdAt`、`createdAtIso` 或 Unix 秒 `createdAtTimestamp` 在结果端筛选投诉日期。保留抓取时间、命中数和时间覆盖。当前 Actor 声明匿名企业列表每家最多 500 条，标记达上限、主体未交付、空结果和正文截断等缺口。

## 证据与输出

| 证据 | 优先保留 |
| --- | --- |
| 定位 | `complaintId`、原文 `url`、投诉时间、`companyName`、`companyId` |
| 投诉 | `title`、`summary`、`issue`、`appeal`、`amountInvolvedCny`。用 `isTruncated` 区分摘要和全文 |
| 进度与回应 | `status`、`statusCode`、`statusEn`。企业回复正文仅在返回内容或独立核对的原文中可见时引用，附回复来源及时间 |
| 来源与采集 | 黑猫投诉、`source`（企业列表或公开动态流）、`scrapedAt`、对应的 run 和 dataset ID |

- 按 `complaintId` 去重，缺 ID 时按原文链接去重。相似内容可归类，保留可追溯的独立记录。
- 缺失值写“未提供”，保留 0 金额与缺失值的区别。回复状态仅说明平台显示的进度，未见回复正文时写明缺失。
- 代表性证据包括原文链接、日期、对象、简短摘录和处理进度。对照企业回复、官方公告和监管记录，分别陈述消费者主张、企业陈述与独立证据可确认的事实。未经核实的投诉保持为投诉方主张，样本数量只描述本次采集覆盖。
- 输出主体与时间窗、Actor 输入要点和数量上限、实际状态、代表性证据、已知缺口。保留必要的原始字段和引用，省略与调研无关的个人信息。
