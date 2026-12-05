# 社媒与黑猫投诉采集

默认公开取证使用 Tavily。在 `config.yaml` 的 `enabled_plugins` 加入 `social-research` 后，`public_signal` 可使用小红书、抖音、微博及黑猫投诉采集。在 `.env` 设置 `APIFY_TOKEN`，通过 `uv run por doctor --config config.yaml` 检查插件清单、Skill 和凭据是否就绪。插件启用时，凭据缺失会使预检报错。执行时，必需的 MCP 服务发现失败会中止工具装配。 [插件清单](../../plugins/social-research/plugin.json) · [MCP 声明](../../plugins/social-research/mcp.json)

## 工具与 Skills

Apify 官方托管 MCP 使用 Streamable HTTP。插件通过 `tools` 选择专属 Actor 和读取工具，SDK 以服务器通过 `tools/list` 返回的名称和原始输入 Schema 装配工具。 [Apify MCP 工具选择](https://docs.apify.com/mcp#tool-selection)

| Skill | Actor | 专属工具 |
| --- | --- | --- |
| [xiaohongshu](../../plugins/social-research/skills/xiaohongshu/SKILL.md) | `zen-studio/rednote-search-scraper` | `zen-studio--rednote-search-scraper` |
| [douyin](../../plugins/social-research/skills/douyin/SKILL.md) | `zen-studio/douyin-search-scraper` | `zen-studio--douyin-search-scraper` |
| [weibo](../../plugins/social-research/skills/weibo/SKILL.md) | `zhorex/weibo-scraper` | `zhorex--weibo-scraper` |
| [heimao](../../plugins/social-research/skills/heimao/SKILL.md) | `zhorex/weibo-scraper` 的 `complaints` 模式 | `zhorex--weibo-scraper` |

1. 用 `load_skill` 加载相应 Skill。根据专属工具的 Schema 直接构造输入，使用原有枚举和数量上限。
2. Actor 返回运行回执。需要等待终态时，用 `get-actor-run` 查询原 `runId`。读取 `storages.datasets.default.id` 后，用 `get-dataset-items` 拉取适量结果。
3. 黑猫投诉按已核实的企业页或 `couid` 查询，读取后再按投诉日期筛选。企业列表按活动时间排序，可能截断。保留投诉原文、对象、日期、状态及采集时间，分别引用消费者主张、企业回应和独立证据。

黑猫模式复用当前 Actor，已发现的 Schema 提供企业筛选、投诉数量上限及可追溯的记录字段。企业回复正文需要从可见原文单独核实。 [黑猫投诉示例](https://apify.com/zhorex/weibo-scraper/examples/black-cat-complaints-monitor) · [Actor 输入](https://apify.com/zhorex/weibo-scraper/input-schema) · [Actor 输出](https://apify.com/zhorex/weibo-scraper/output-schema)

## 成本与恢复

- 账单按供应商事件计费。2026-12-01 核对的价格为每条结果 0.035 美元，每次启动 0.00005 美元。黑猫模式用 `maxResults` 限定采集条数，相关调用受 POR 的工具预算准入。运行前以账户额度和实时价格为准。 [Actor 价格](https://apify.com/zhorex/weibo-scraper/pricing)
- 已提交的 `por.manager_tool` 直接重放。未提交时整个专业 Agent 重新运行，可能再次采集并产生费用。Actor 状态和数据集仍由 Agent 通过明确的业务工具调用查询。
- `por.manager_catalog` 随 Run 保存工具目录。恢复时会校验工具定义及 `load_skill` 中的插件指纹。更新 `social-research` 前，使用对应的旧发行版和插件目录处理已冻结旧目录的活跃 Run。 [工具执行与预算](../architecture/tools.md) · [部署与恢复](../architecture/dbos-deployment.md)

## 只读验证

使用 `mcp.json` 中的连接配置完成 MCP `initialize` 和 `tools/list`，核对专属工具、读取助手及 Schema。仅列表发现无需启动 Actor。获得费用授权后，可选一个已验证黑猫主页的汽车品牌，先取 5 条，再验证原文链接、投诉时间、内容、处理状态和查询覆盖。
