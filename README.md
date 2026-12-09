# LabPilot · 科研实验执行与证据核验平台

基于 [learn-claude-code](https://github.com/shareAI-lab/learn-claude-code)
的 Harness 设计做业务化实现。代码独立放置，原课程文件不变。

面向课程实验、毕业设计的小规模数值分类实验：创建计划 → 人工确认 →
生成固定数据划分与代码快照 → 并行训练 → 独立核验 → 汇总报告。
内置实验实际运行 CPU 逻辑回归，支持 CSV 导入、不同随机种子、特征标准化和 L2 消融。
默认合成数据不代表真实论文复现。真实模型是可选接入；无密钥模式执行的是确定性工作流。

## 环境与启动

- Python 3.11+。核心、HTTP 服务、测试和训练均无第三方 Python 依赖。
- 使用 Git worktree 时需要 Git；可在控制台取消勾选，或 demo 加 --no-worktrees。
- Windows / Linux / macOS；没有使用课程示例中的 Unix-only fcntl。

PowerShell：

~~~powershell
cd D:\Project\LabPilot
python -m labpilot --home .state demo
python -m labpilot --home .state serve
~~~

或运行 demo.ps1 / start.ps1。打开 http://127.0.0.1:8765，
将终端显示的 API token 粘贴到控制台。服务只监听本机。

默认 demo 会显式确认一个有界计划：3 种设置 × 3 个随机种子，
20 个步骤（准备 1、训练 9、独立核验 9、报告 1），生成：

~~~
.state/
  labpilot.sqlite3
  runs/run_.../
    dataset.json
    environment.json
    source/                 # 冻结的训练程序与实验配置
    worktrees/task_.../     # 可选的 Git working copy
    attempts/task_.../1/    # 每次尝试独立存储
      config.json
      stdout.log
      checkpoint.json
      metrics.json
      predictions.json
    report.json
    report.md
    manifest.json          # export 或 demo 命令生成
~~~

## 常用命令

~~~powershell
python -m labpilot create --spec examples/experiment.json
python -m labpilot list
python -m labpilot approve run_替换成实际ID
python -m labpilot wait run_替换成实际ID
python -m labpilot show run_替换成实际ID
python -m labpilot cancel run_替换成实际ID
python -m labpilot resume run_替换成实际ID
python -m labpilot work --workers 3
python -m labpilot export run_替换成实际ID
python -m labpilot schedule run_替换成实际ID --interval 86400
python -m labpilot schedules
python -m labpilot disable-schedule schedule_替换成实际ID
~~~

approve 仅批准；wait / work / serve 会实际执行。
resume 仅恢复计划；需要保持 work / serve 运行或执行 wait。
定时任务由服务/worker 宿主运行时触发，错过多个周期合并触发一次。
创建 schedule 是对重复执行当前已确认配置的明确授权。

## 导入自己的数据

CSV 需要表头、2–16 个数值特征、末列 label（0/1），100–5000 行，两类均存在。
不接受空值、NaN、无限值；不处理类别字符串或文本任务。
控制台可以直接上传；CLI：

~~~powershell
python -m labpilot import-data my-course-data.csv --name course-experiment
python -m labpilot datasets
~~~

将输出的 dataset_id 加入实验 JSON，创建计划时会使用实际样本数和特征数。
导入文件按内容哈希标识；运行前校验原始数据并按 dataset_seed 固定划分。
默认 75% 训练、25% 测试；标准化参数仅由训练集计算。
baseline=原始特征+L2；standardized=训练集标准化+L2；
no_regularization=训练集标准化、不使用 L2。随机种子改变初始化，不改变数据划分。

## 真实模型

使用 Anthropic Messages 协议，可接兼容服务。没有自动读取原项目的 .env，
避免混用密钥与模型配置；在启动服务的终端显式设置：

~~~powershell
$env:LABPILOT_API_KEY = '你的密钥'
$env:LABPILOT_MODEL = '服务支持的模型ID'
# 可选 $env:LABPILOT_BASE_URL = 'https://你的兼容服务地址'
python -m labpilot serve
python -m labpilot chat run_实际ID '比较实验结果，说明证据与局限'
~~~

Agent 运行真实 tool-use 循环：读取记录、加载 Skills、召回记忆、读取并核验产物、
独立子 Agent 分析、维护 Todo、提出需要用户确认的新实验计划。
模型不能自行批准执行计划，不能运行任意 Shell 或改写冻结的训练程序。
本地实验不需要 LLM；模型分析会产生供应商费用，本次交付未使用用户密钥进行在线调用。

每次调用前原子预留预算，成功后按供应商 usage 结算。
失败或 usage 不明时按预留值保守计费；跨 resume 不重置。
预留是本地估算，不能代替供应商账户硬费用上限；异常进程退出留下的 reserved
额度会保守保留，不假定未发生收费。

## 真实 MCP

实现 MCP 2025-06-18 stdio：initialize → initialized → tools/list → tools/call，
包含请求超时、断连处理、分页和宿主工具白名单。
内置的是实际独立进程实验记录服务，不是进程内 mock：

~~~powershell
python -m labpilot mcp-check
python -m labpilot mcp-check --run-id run_实际ID
~~~

外部服务由宿主管理员写入 JSON 配置，serve --mcp-config 文件路径：

~~~json
{
  "records": {
    "command": ["python", "-m", "labpilot", "--home", "D:/Project/LabPilot/.state", "mcp-serve"],
    "allow_tools": ["experiment_status", "list_artifacts"]
  }
}
~~~

工具描述或 readOnlyHint 不构成授权。只向模型暴露宿主列入 allow_tools 的工具。
当前只实现 stdio，不实现 Streamable HTTP、OAuth、sampling 或 subscriptions。

## 验证

~~~powershell
python -m unittest discover -s tests -v
python -m labpilot --home .state demo
~~~

测试包括实际 CPU 训练、指标重新计算、checkpoint 续跑、结果损坏后的重建、
线程/进程竞争、租约 fencing、审批、取消、预算、定时任务、
真实 HTTP/SSE 和真实 MCP 子进程通信。模型测试使用明确注入的测试 provider；
不把它当作在线模型效果评测。

## 设计边界

- 这是单机研究实验平台：SQLite + 线程队友 + 独立训练进程。
  当前不包含 GPU 集群调度、多租户、远程服务器或容器安全沙箱。
- Git worktree 分离 working copy；它不隔离系统权限或计算资源。
- 当前训练适配器是内置的数值二分类逻辑回归，不执行任意论文仓库。
  接新任务需实现数据准备、执行、checkpoint 与独立验收适配器。
- Goal 使用独立的确定性证据核验器。任务尚在运行时等待；
  已完成任务的产物不满足验收时，允许一次修复反馈，之后明确失败。
  它不依赖模型自称“成功”，也不要求实验方法优于基线。
- 时间调度支持持久化 interval，而非五字段 cron；宿主关闭时不会自动唤醒电脑。
- 上下文压缩支持工具结果归档与预览，保留调用/结果配对；仍超限则明确停止，
  不静默丢失对话，也不声称无限上下文。
- 进程恢复采用租约与 owner+attempt fencing；任务可能至少执行一次。
  原进程已计算而尚未提交结果时，恢复可能重算。没有 exactly-once 承诺。
- 本地控制台有 Bearer token、Host/Origin 校验。它面向可信本机使用，
  不应直接作为公网、多用户认证服务部署。

完整机制对应、数据流与新增贡献见 docs/architecture.md；
接口见 docs/api.md；面试材料见 docs/project-notes.md。
