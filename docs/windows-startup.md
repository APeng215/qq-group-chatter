# 神奈服务器重启与无人值守恢复

2026-12-20 在 Windows 服务器上实测。使用已有 SSH 别名 `shennai`，项目目录为 `D:\qq-group-chatter`。以下时间均为北京时间。

## 日常使用

服务器每周六凌晨 4 点自动重启，使用者请提前保存文件。重启后无需登录 Windows 桌面，正常情况下也无需扫码。QQ 登录授权若失效，仍可能需要本人确认。

把要随系统启动的程序快捷方式（.lnk）放进服务器桌面的「开机自启」文件夹。约在开机一分钟后后台执行，登录桌面不会再启动一遍，窗口可能不可见。移出快捷方式可取消下次自启，不会关闭正在运行的程序。只放可信的快捷方式。神奈、QQ 和 NeroNet 已有独立任务，勿重复放入。

## 计划任务基线

| 任务 | 触发时间 | 运行方式 |
| --- | --- | --- |
| Shennai-Weekly-Saturday-Restart | 每周六 04:00 | 系统重启，Windows 更新策略保持原样 |
| QQGroupChatter-NoneBot | 开机延迟 10 秒 | S4U，运行神奈主程序 |
| Shennai-QQNT | 开机延迟 20 秒 | Password，由 Windows 任务计划程序保存账户凭据，有限权限 |
| Shennai-NeroNet | 开机延迟 40 秒 | S4U，使用原版 Windows NeroNet 接入 QQ 和 OneBot |
| Shennai-StartupFolder | 开机延迟 1 分钟 | S4U，执行桌面文件夹内的快捷方式 |

延迟为触发器配置，实际就绪时间取决于系统启动速度。任务使用 IgnoreNew 防止同一任务重复运行。QQ 与 NeroNet 的 LoginOnce 任务没有自动触发器，保留供手动恢复。不要另设登录启动、启用 Windows 自动登录或并行启动 NapCat。旧的每三天重启任务保持禁用。生产环境没有部署扫码模块或 NeroNet 分支。

## 两个已修复的故障

- **模型初始化失败**。原启动脚本把离线模型缓存指向用户会话临时目录，重启后目录为空，出现 MemoryConfigurationError。已校验并恢复 Qdrant/bge-small-zh-v1.5，版本 46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59。启动脚本 `D:\qq-group-chatter-deployments\start-nonebot.ps1` 设置 `FASTEMBED_CACHE_PATH=D:\qq-group-chatter-deployments\fastembed-46fbe35f` 和 `HF_HUB_OFFLINE=1`。已验证离线输出 512 维向量。后续部署重建启动脚本时保留这两项。不要清空 .mem0 或关闭记忆来绕过报错。
- **QQ 一直等待登录**。S4U 模式在有人登录过桌面后可以重连，但整机重启且无人登录时反复出现 login-wait。仅将 QQ 任务改成 Password 后，实测冷启动流程自动恢复。具体的 QQ 内部原因未证实。Windows 账户密码变更后应由本人在任务计划程序里更新此任务的凭据。不要将密码写进脚本、参数、文档、聊天或日志。

## 下次核查

1. 先核对服务器启动时间、是否有人登录、任务触发器、上次运行时间和结果。SSH 超时先区分域名解析、网络和主机状态。不要为例行核查主动重启机器。
2. 检查神奈主进程和本机 8080 端口的 /console。任务返回 0 仍可能已退出。若控制台不可用，查部署错误日志中的异常类型，先核对固定模型目录。
3. 检查后台会话 0 的 QQ 和 NeroNet。查看 NeroNet 数据目录下最新 startup-result.json 的时间与 state。attached 表示已接入，login-wait 表示仍待登录。NeroNet 启动任务可能显示 Ready，需结合子进程和实际连接判断。
4. 确认神奈与 NeroNet 只有一条 OneBot 连接。只按时间、事件名和同轮标识核对 logs/cases.jsonl 的 onebot_connected、message_route、model_response、reply_sent、message_finished。observe 只旁听。使用自然消息或用户自行发来的私聊验收，不向真实群或私聊发测试消息，不输出聊天正文、账号或凭据。
5. 如需回退，先核对部署目录中的 start-nonebot.ps1.bak-* 与 QQNT-before-password-*.xml。旧脚本依赖临时目录，旧 QQ 任务使用 S4U，直接恢复可能重现故障。任务 XML 不包含可还原的密码。先备份当前状态，再按故障范围恢复。

## 验收记录

2026-12-20 手动触发整机重启，21:21:29 Windows 启动，21:22:24 OneBot 自动连接，约 55 秒。无桌面登录、无扫码，控制台返回 200，仅一条连接。21:23:11 收到私聊，约 19.4 秒后记录回复发送成功。自启文件夹此前用临时快捷方式验证过，测试项已清理，本次重启也确认任务运行。每周六任务已核对触发器，未等到周六现场观察。

## 群公告只读权限

NeroNet 2.3.1 默认关闭公告接口，`extraActions` 的名字校验不接受以下划线开头的 `_get_group_notice`。使用原生 `group-notice` 动作组时，必须同时给神奈的 OneBot 节点配置 `actionPolicy.allow`，仅保留启用前支持的动作并新增 `_get_group_notice`，不授予发布、删除公告或改群待办的权限。该策略是节点级的。新增连接或升级 NeroNet 时复核动作清单，注意全局动作组包含写操作。配置变更前在服务器本地备份，勿将节点配置带出机器。通过原计划任务恢复 NeroNet，验证只读查询、神奈控制台和单条 OneBot 连接。
