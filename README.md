# Quant Manual MCP

提供研报候选查询、证据复核和手动沙盒任务的 MCP 服务。Windows 宿主启动 stdio 服务并管理本机任务状态，研究命令由 WSL2 中的 Codex CLI 执行。

现役部署保留 `strategy_research_pipeline/manual_mcp/` 布局，供 Commander 和 Antigravity 使用。依赖安装、配置模板和测试入口见 [MCP 接入说明](strategy_research_pipeline/manual_mcp/README.md)。

本机队列、任务记录和数据路径通过部署环境提供。
