# Wails + MCP 混合模式桌面托盘监控程序（Go）
# 基于会议 20261217-095918-meeting_workflow.json 定案：
# 后台经 Workflow MCP（/mcp，Streamable HTTP）轮询多台服务器并弹原生通知，点击通知按客户端配置基址派生链接打开现有 Web 页面。
# 启动时请覆盖 Go 验收与返工角色：roles={"QA_ENGINEER": "QA_ENGINEER_GO", "ENGINEER": "ENGINEER_GO", "ARCHITECT_GLM": "REVIEWER_GPT"}
# 建议加 confirm_after=["架构设计"]，先审架构再进入实现。
# 参数：project?
用包 workflow
设 content = 用Go和Wails(v2)做一个WorkflowMCP多服务器桌面托盘监控程序（混合模式MVP）：(1)MCP客户端只用标准库net/http调/mcp(StreamableHTTPJSON-RPC)，请求头Authorization:Bearer传个人口令，维护Mcp-Session-Id，仅调用runs和status(detail=False)两个只读工具，按四类失败分流：鉴权失败停止高频轮询标异常且只提示一次直至更新口令、会话失效(404)自动重新initialize重试一次、网络超时或5xx指数退避且单服不阻塞他服、单个run的status报ControlError时跳过该run继续；(2)后台轮询与通知引擎：每轮仅对waiting项补调status(detail=False)，待办去重键为(serverID,run,step,phase,attempt)确保同一步before到after切换及attempt递增都能再提醒，error/interrupted/done按(serverID,run,status,step)去重，首次启动或新增服务器静默建基线不对历史弹窗，默认轮询间隔不低于10秒并设请求超时；(3)配置与凭据：多服务器配置独立存tray.json(不碰config.json)，URL校验仅允许http/https，点击通知跳转链接由配置基址去掉末尾/mcp后拼/#run=<URL编码文件名>(不依赖viewer工具)，口令通过SecretStore接口存系统凭据库(Windows用CredentialManager，非Windows及测试用内存或文件stub)，不明文落盘，提供清除凭据入口；(4)Wails(v2)桌面壳与纯原生HTML/CSS/JS前端(embed.FS内嵌、无Node构建依赖)：提供多服管理、口令设置与清除、各服运行状态总览与手动刷新、点击运行用系统浏览器打开对应页面，以及Windows托盘常驻与原生通知(Windows专属托盘/通知/凭据代码用buildtag隔离，保证Linux上go build与go test -race全绿)；(5)附wails.json、build_windows.bat与README.md(写明Windows打包步骤、安全姿态低于trace_desktop、仅限已有写权限个人口令持有人试用、禁止分发给只读人员)
设 stack = Go1.26+Wails(v2)+纯原生HTML/CSS/JS(embed.FS，零Node构建)，核心业务包(mcpclient/monitor/config/secret/app)仅用Go标准库以便Linux无GUI环境运行go test -race与go vet，Windows专属托盘/通知/凭据与Wails入口用buildtag隔离并提供非Windows可编译stub
设 goal = go.mod模块名example.com/wails-tray；所有核心逻辑必须用httptest.NewServer编写双服自动化测试(覆盖双服独立initialize、双服同名运行独立去重与跳转、单服会话404恢复且不阻塞他服、鉴权失败停轮询只提示一次、首轮静默基线、同一步before到after再提醒)；不修改服务端wf_mcp_server.py；不做写操作工具调用
设 project = {project 或 wails_tray1}
设 test_cmd = 用Go跑全量竞态测试（命令为go、test、-race、./...半角空格分隔，并跑go、vet、./...）
设 budget = 10
设 roles = ENGINEER_GO_LITE,ENGINEER_GO,TEST_ENGINEER_GO
编排执行 project_workflow.wf
存约定 work/{project}/CONTRACT.json arch contract_notes Wails混合模式项目流程
打印 {workflow_trace}
