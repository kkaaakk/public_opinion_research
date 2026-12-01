# 企查查公开企业信息取证

在 `.env` 填写 `QCC_API_KEY`，在正式 `config.yaml` 启用插件。

```yaml
enabled_plugins:
  - social-research
  - enterprise-research
```

`enterprise-research` 仅授予 `public_signal`。`por doctor --config config.yaml` 会核对清单、Skill 和凭据。启用后，缺少 Key 会在预检报错，必需服务连接失败会在工具发现阶段报错。 [插件清单](../../plugins/enterprise-research/plugin.json) · [MCP 声明](../../plugins/enterprise-research/mcp.json)

## 官方 MCP

| 服务 | Streamable HTTP 端点 | 公开目录中的工具示例 |
| --- | --- | --- |
| `qcc-company` | `https://agent.qcc.com/mcp/company/stream` | `get_company_by_query`、`get_company_registration_info`、`get_shareholder_info`、`get_external_investments` |
| `qcc-risk` | `https://agent.qcc.com/mcp/risk/stream` | `get_business_exception`、`get_administrative_penalty`、`get_judgment_debtor_info` |

两项服务均使用 `Authorization: Bearer ${QCC_API_KEY}`。调用使用已认证的 `tools/list` 返回的实际工具及 Schema，重名时沿用现有服务名前缀规则。Agent 先确认企业全名和主体标识，再选取相关股权或风险记录。 [qichacha Skill](../../plugins/enterprise-research/skills/qichacha/SKILL.md) · [企查查接入指南](https://agent.qcc.com/guide) · [公开数据目录](https://agent.qcc.com/data)

企查查查询可能消耗积分。两项服务的工具均属 `enterprise_information`，按 `protected` 走统一预算、调用账本和 operations。专业 Step 提交后可重放结果。Step 尚未提交时，已返回或结果未知的查询均需核对回执。工具结果沿用角色 Session 与压缩后的原文引用，Manager 可回查已接收的研究产物。 [企查查积分说明](https://agent.qcc.com/credits) · [工具与回执](../architecture/tools.md)

## 人工验收

1. 先运行凭据预检，再通过 MCP 客户端完成两个官方端点的 `initialize` 和 `tools/list`。保存工具名及 Schema 核对结果，凭据留在环境中。
2. 获得费用授权后，对单个汽车企业查询一次工商登记，再查一个与事件有关的风险类别。核对主体、日期、状态、原文链接或记录标识，以及本次查询覆盖。
3. 两个插件均启用并获得取证与模型费用授权后，用正式配置执行 `uv run por run "<汽车品牌、明确事件和时间窗>"`。核对并批准 Brief，随后用 `por inspect` 和 `por report` 检查工具调用、证据引用和交付。报告应分别呈现投诉陈述、企业回应、公开记录及分析判断。 [CLI 验收与恢复](../architecture/dbos-deployment.md#人工验收)
