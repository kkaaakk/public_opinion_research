# Public Opinion Research 专项量化评测

[完整报告](REPORT.md) · [逐次结果](results/raw/) · [统计汇总](results/summary.json) · [运行索引](results/run-log.txt)

生产基线为 GitHub `main` 的 `bfa0f17db5745b77026f151af6fc1be0c42becd4`。评测以独立入口调用生产执行组件。工具数据来自 [固定案例](case.json)，公开链接使用 `.test` 域名，企业材料同样为虚构资料。[模型和预算配置](live_config.json) 可通过 `--config` 指定。每行原始数据记录配置、Git 树、实验时间、环境和状态。

这些记录使用 v9 的报告 Agent 与审核边界。复现时使用包含同版脚本与依赖锁的 [v9 源码快照](https://github.com/kkaaakk/public_opinion_research/tree/b36a75ee611a77a7e2aa44fd0c10e2004b3988b3)。

## 初始化

在仓库根目录使用 PowerShell。Compose 复用仓库 PostgreSQL 17.6 镜像和测试约定，每个评测批次使用临时数据库。恢复实验为每个样本独立建库。默认地址仅绑定本机，可通过 `--postgres-port` 改端口，或把 `TEST_DBOS_DATABASE_URL` 指向有建库权限的本地 PostgreSQL。测试数据库名称由脚本生成并在退出时清理。

```powershell
uv sync --extra dev --locked --python 3.11
$env:DBOS_POSTGRES_PORT = '15491'
$env:COMPOSE_DISABLE_ENV_FILE = '1'
docker compose -p por-research-benchmark -f compose.dbos.yaml up -d --wait
$py = '.venv/Scripts/python.exe'
$out = '.tmp/research-benchmark-repro'
```

## 实验 03 · 预算准入和结算

```powershell
& $py -m evaluation.research_benchmark.budget --output "$out/03-budget.jsonl"
& $py -m evaluation.research_benchmark.budget --concurrency 100 --admission-slots 10 --output "$out/03-budget-diagnostic.jsonl"
```

第一条使用生产连接池，同时释放 10、50、100 个请求。第二条在相同请求到达之后将同时进入数据库的准入调用限制为 10 个，用于定位连接池超时。两条命令都写入每个调用的决定、PostgreSQL 锁采样、已结算账本以及重复结算的结果。第一条如重现数据库准入错误会返回非零退出码，逐次结果仍会落盘。

## 实验 02 · DBOS 真实进程中断恢复

```powershell
& $py -m evaluation.research_benchmark.recovery --output "$out/02-recovery.jsonl" --logs "$out/recovery-private"
```

默认串行执行 9 个故障边界各 3 次，以及一个无中断控制样本。复现发布时的三路共享宿主机条件，可在三个终端分别运行下列命令，以 `1`、`2`、`3` 替换 `$rep`。每路使用独立 PostgreSQL 数据库和独立 Executor 进程。

```powershell
& $py -m evaluation.research_benchmark.recovery --repetitions 1 --first-repetition $rep --output "$out/02-recovery-$rep.jsonl" --logs "$out/recovery-private"
```

脚本以快照和同步屏障确定故障位置，校验实际 Executor 进程身份，再强制终止进程并以同一 Executor ID 启动新进程。原始行保留两代进程的调用统计、原生 Step 摘要、收据和终态。私有日志目录供复现诊断使用。

## 实验 01 · L1 与 L2

真实模型凭据从同名环境变量或项目本地 `.env` 加载。DeepSeek 运行 Plan、专业研究和 Report，火山方舟运行滚动摘要。正式对照固定 Manager 派工、候选读页和提交决定，生产 SDK 和 DBOS 仍执行这些步骤及完整正文、版本和交付校验。A 通过实验模块旁路 L1，B、C 使用生产外部化路径。A、B 通过正式配置关闭 L2，C 调低压缩触发阈值。方案和真实模型版本写入样本。

```powershell
& $py -m evaluation.research_benchmark.compression --arms C --repetitions 1 --pilot --output "$out/01-compression-pilot.jsonl"
& $py -m evaluation.research_benchmark.compression --output "$out/01-compression.jsonl"
```

发布数据采用交错顺序，可用三个独立终端复现。以 `1`、`2`、`3` 替换 `$rep`。两条首轮探索记录由 `--real-manager` 复现配置，其中 DeepSeek 摘要变体附加 `--summary-model deepseek:deepseek-flash`。

```powershell
& $py -m evaluation.research_benchmark.compression --repetitions 1 --first-repetition $rep --output "$out/01-compression-$rep.jsonl"
```

## 实验 04 · 专业 Agent 串行与并行

```powershell
& $py -m evaluation.research_benchmark.parallel --repetitions 5 --output "$out/04-parallel.jsonl"
```

逐对交替调度顺序。每个样本固定读 3 份公开记录和 3 份企业知识记录，通过生产角色提示词、SDK Agent Tool、Harness、ToolExecutor 及原生专业 Step 运行。实验终点是专业成果齐备。数据库中的普通根任务保留在本批次的隔离队列，专用 Workflow 承载实测阶段。

## 汇总与检查

```powershell
& $py -m evaluation.research_benchmark.summarize --raw "$out" --output "$out/summary.json" --log "$out/run-log.txt"
& $py -m ruff check --select E,F,I --ignore E501 src/open_deep_research evaluation/research_benchmark tests/dbos_support.py tests/test_research_benchmark.py
& $py -m compileall -q src/open_deep_research evaluation/research_benchmark tests/dbos_support.py tests/test_research_benchmark.py
git diff --check
```

汇总脚本以文件名中的 `pilot` 和 `diagnostic` 标记试跑和额外诊断；其余文件进入正式汇总。对照用量来自供应商物理回执，包含已触发的摘要和回查后的模型轮次。全部真实调用的公开费率估算包含试跑和失败，缺失实际 Usage 的调用单独记录。
