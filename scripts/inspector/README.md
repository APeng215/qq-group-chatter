# Mac 本机轮次排查页

在 Mac 浏览器打开 [神奈 · 轮次追踪](http://127.0.0.1:17890/)。用聊天摘要、工具名或轮次 ID 定位，按需展开 DeepSeek 返回的思考记录、模型原文、处理后正文、工具参数与结果、上下文和 QQ 发送事件。区分工具选中图片与 image_sent 实际发送成功。未返回或未保存的思考不会生成。列表受已有 LLM 记录窗口限制（默认最近 500 次调用），跨窗口的轮次可能不完整。缓存命中按本轮已记录的命中 Token 与输入 Token 汇总。自动刷新默认关闭，打开后只在页面可见时每 30 秒刷新列表。

由登录用户在项目根运行 `python3 scripts/inspector/install.py` 安装或更新。LaunchAgent 为 `local.shennai.inspector`，安装目录为 `~/Library/Application Support/ShennaiInspector`。仅在用户登录 Mac 后运行，使用本机已有 SSH 别名 shennai 和已验证的主机密钥。按需通过 SSH 标准输入传入固定查询程序，以 SQLite 只读模式查询。没有新 Windows 服务，不需要开端口，不访问模型或 QQ。遇到读取错误可先执行 `python3 scripts/inspect_health.py --probe`。停用时运行 `launchctl bootout gui/$(id -u)/local.shennai.inspector` 并移走 `~/Library/LaunchAgents/local.shennai.inspector.plist`。

页面可见私人数据，常见密钥格式的遮蔽无法覆盖所有正文。本机进程也可访问回环地址，仅限可信设备使用。不要转发端口、公开网址或分享原始记录。维护测试使用 `python3 -m pytest -q tests/test_local_inspector.py`。
