---
name: public-opinion-triage
description: 对舆情事件进行分级研判，依据负面声量、谣言核实情况和官方回应状态给出升级建议。
license: MIT
---

# 舆情分级研判 Skill

## 适用场景

当用户要求对一条舆情事件进行风险分级、升级判断或研判建议时使用本 Skill。

## 执行步骤

1. 读取 `references/escalation-matrix.md`，以其中的阈值和结论码为准。
2. 核对输入中的负面声量占比、谣言核实数量、官方回应状态。
3. 按矩阵给出等级，并在结论中写出对应的结论码。
4. 如果关键输入缺失，明确列出缺失项，不要自行补造数据。

本 Skill 正文校验标记：SKILL-BODY-MARKER-552。
