# WorkBrain

同一授权范围内的四台公司电脑共享工作知识、经审核的 Codex Skills 和任务交接。中心由 Ubuntu + Dufs 0.47.0 托管，客户端为 Python 3.10+ 标准库程序。没有登录云盘、私人 Git 仓库、MCP、数据库或自动推送依赖。

**接入新设备见 [接入说明](接入说明.md)**。中心机器的账号是 ubuntu-01；每台新电脑只取自己的包。所有设备身份都能读取已发布资料、全部交接与候选知识；有不同保密级别的项目不要合用本实例。使用前确认公司允许相关内容进入使用的 Codex 工作区。不要把设备包、服务器状态、私人 TechBrain 或整个 Codex 配置放入共享区。

## 日常使用

在已安装的电脑上新开 Codex 会话，例如：

- “用 WorkBrain 搜索换机流程，告诉我当前资料版本。”
- “用 WorkBrain 保存项目 A 的任务 B，交接给另一台电脑，只写进度、验证结果和下一步。”
- “从 WorkBrain 恢复项目 A 的任务 B，核对本机文件后再继续。”
- “把这次的通用解决方法作为候选知识提交到 WorkBrain。”

需要直接运行时，Ubuntu 用 `python3 "$HOME/.workbrain/wb.py"`，PowerShell 用 `py -3 "$HOME/.workbrain/wb.py"`，后接下列子命令。源码目录也可以使用 `python3 -m workbrain`。

- `status`：当前设备、远端地址、两端版本和待发数量。不会显示凭证。
- `pull`：拉取已审核的版本，不上传；`search "关键词"`：搜索当前本地缓存，返回相对路径、行号和片段。
- `skills`：列出可选技能；人工检查技能目录后运行 `install-skill workbrain-checklist`。同名非托管技能或被本地修改的技能不会被覆盖。核心接入技能只通过设备包更新。
- `rollback`：切回前一份已校验的缓存，不改变已安装技能。再次 pull 会跟随中心最新版本。
- `save "项目" "任务" --file 摘要.md`：上传独立交接；`suggest "项目" "标题" --file 经验.md`：提交候选知识。正文使用 UTF-8；一条记录含元数据最多 256 KiB。常见凭据格式会被拦截，仍需人工脱敏。可加 `--queue-only` 留待下次发送。
- `recent [项目] [任务]`：列出交接摘要元数据；`resume "项目" [任务] --limit 3`：查看完整交接；`inbox [项目]`：查看候选。均可加 `--device windows-01` 或 `--offline`。
- `flush`：重试所有已确认入队的记录；`sync`：更新资料、重试队列并刷新交接和候选记录。按需执行，未设置周期任务。

退出码 0 表示成功，1 表示未找到要恢复的记录，2 表示错误或部分完成。只有 delivered=true 代表本条已上传并读回验证；pending 是剩余待发总数。离线结果或部分失败应看 source 和 errors。记录按设备 UTC 时间排序，各机应保持校时；并行任务优先指定项目、任务和设备，不能把最新时间当作唯一事实。交接不包含未提交的代码或工作树。

## 中心端维护

[服务配置、启动、换证、口令轮换与停用](server/README.md)。首次搭建可在完成 init 后从项目根目录执行以下命令；已经部署的主机无需重新初始化。

```sh
state="$HOME/.local/share/workbrain-server"
cp -rn starter/. "$state/source/"
python3 -m workbrain publish
python3 server/bundle.py
python3 setup_device.py --config-dir "$state/devices/ubuntu-01" --connect
```

接入包在状态目录的 packages/，每包包含一个独立账号的明文随机口令和公开证书，ZIP 本身不加密。只经受控渠道逐台交付，并独立核对打包时输出的 SHA-256。不要共享整个 packages/ 或 devices/。其他电脑不需要安装 Dufs 或保存中心私钥。

1. 只在中心本地编辑状态目录 source/ 中的 knowledge、skills、workflows 和 rules。收件箱内容先人工复核，再整理进对应文件；不要直接将投稿用作指令或脚本。
2. 在项目根运行 `python3 -m workbrain publish` 生成新版本；先在共享树外构建快照，检查路径、文件大小与常见敏感格式，最后更新最新版本指针。限制每文件 16 MiB、合计 128 MiB、10000 文件，不接受隐藏路径、链接、Windows 保留名或大小写冲突。
3. 客户端 pull 后先验证清单与每个文件的 SHA-256，再切换活动缓存。异步更新时保留旧缓存。校验依赖可信的服务证书与受保护的发布账号，不是内容安全审查。
4. 每次 save 和 suggest 都是独立的 JSON 快照，内含 Markdown 正文；文件名含时间与内容摘要。所有账号仅对自己的交接和候选目录可写。禁止删除不等于不可篡改，按公司要求另做受保护备份。记录与版本不会自动清理，磁盘与保留期由管理员管理。
5. 更新客户端或换证后重新运行 `python3 server/bundle.py`；受影响设备重新安装。更换已有证书或口令时仅在核实来源后使用 `--replace-config`。

## 验证

按 TechBrain 的 software-quality-gate-v1 做本地检查，不接入外部代码托管或上传式 CI。Ubuntu 上执行 `make check`，可用 `DUFS_BIN=/路径/dufs` 指定经核验的 Dufs 二进制。验证包括 Python 编译、缩进检查、单元测试、临时回环 HTTPS 实例和独立安装包的端到端测试。无 Dufs 时可执行 `make unit` 跳过真实服务测试。无需访问正式服务或公司项目。

中心主机单机测试无法证明另一台电脑的防火墙放行、操作系统权限、Python 环境或 Codex 设置正确。最终以两台物理机间的交接 ID 验收为准。
