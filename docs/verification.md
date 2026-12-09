# 本次交付验证记录

验证日期：2026-10-19（Asia/Shanghai）

环境：Windows、Python 3.11.9、Git；无第三方 Python 运行依赖。
验证在最终目录 D:/Project/LabPilot 执行。

## 自动化测试

命令：python -m unittest discover -s tests -v

- 43 个测试，42 个通过，1 个跳过，0 失败/错误。
- 本次耗时：25.051 秒；不作为稳定性能指标。
- 跳过项：符号链接越界测试，当前 Windows 账号未授予创建 symlink 权限。
- 覆盖：真实训练、运行中取消、checkpoint 续跑、独立指标重算、
  产物损坏恢复、Goal 自动反馈、旧验收结果 fencing、
  多线程/多进程领取、过期 worker 结果与产物隔离、
  审批、预算、CSV、调度、HTTP/SSE 和 MCP 子进程。
- Agent 测试注入测试 provider；未调用真实模型供应商。

## 实际业务链路

命令：python -m labpilot --home .state demo

- Run ID：run_f5fddf44825c4c4b
- 3 种设置 × 3 个随机种子，9 次实际 CPU 实验。
- 20 个步骤全部完成，9 次实验通过独立验收。
- 产物：.state/runs/run_f5fddf44825c4c4b/report.md、report.json、manifest.json。
- 数据：内置合成二分类数据；360 行、6 个特征、固定 75/25 划分。
- 结果仅用于验证平台执行与证据链，不构成真实论文复现或普遍效果证明。

## 浏览器检查

本地控制台连接、实验列表、详情、20/20 完成状态、9 次核验、验收通过、
事件流与产物入口均已检查。列表刷新保留稳定节点与键盘可访问性。
界面截图见 preview.png。用于验证的临时预览服务已停止；
运行 python -m labpilot serve 可使用随机访问令牌重新启动。
