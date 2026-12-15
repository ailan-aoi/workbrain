# WorkBrain 中心端

在常驻 Ubuntu 上，用当前普通用户执行。命令均从项目根目录运行。要求 Python 3.10+、
OpenSSL 和带 TLS 的 [Dufs 0.47.0](https://github.com/sigoden/dufs/releases/tag/v0.47.0)。
先核实公司对设备、共享范围、分发软件和使用 Codex 处理工作资料的要求。不要把私人知识库、
项目工作区、整个用户目录或原有临时传输服务作为此实例的根。

## 初始化与启动

默认状态目录为 `~/.local/share/workbrain-server`，必须不存在。
自定义路径时，在每条命令的子命令前加 `--state /绝对路径`。初始化不会开放端口。

```sh
python3 server/manage.py init
python3 server/manage.py run --dufs "$HOME/.local/bin/dufs"
```

将 `--dufs` 后的参数替换为实际的二进制路径。前台运行按 Ctrl+C 停止。
初始仅监听 `https://127.0.0.1:17443`；使用 `init --port 端口号` 更换端口。
自签证书由设备接入包固定信任，无需导入系统证书库，禁止跳过 TLS 校验。
启动器清除继承的 `DUFS_*` 环境变量，以免覆盖权限、监听地址或服务根。

如需使用用户级 systemd 托管，不要同时运行前台实例：

```sh
python3 server/manage.py install --dufs "$HOME/.local/bin/dufs"
systemctl --user daemon-reload
systemctl --user enable --now workbrain.service
systemctl --user status workbrain.service
```

`install` 只写本用户的服务文件，不会自动启动或改系统设置。服务会引用当前项目和
Dufs 的绝对路径，不要直接移动。若主机要求注销后仍运行，请让管理员确认 user
manager 的 linger 策略；仅 enable 不能保证未登录时启动。
停止并取消自启动用 `systemctl --user disable --now workbrain.service`，数据不会删除。

## 接入其他电脑

确定获准的固定内网地址及访问范围后再操作。示例地址必须替换为本机真实地址。首次
初始化也可直接用 `init --host 192.168.10.40`，无需再次 configure。

```sh
python3 server/manage.py configure --host 192.168.10.40
systemctl --user restart workbrain.service
```

支持 RFC 1918 私网 IPv4 或仅解析到一个此类地址的 DNS 名。会额外保留本机回环监听，
不会自动开放防火墙。请由管理员限制入站来源为授权设备。用 `configure --host 127.0.0.1`
切回仅本机。使用前台服务时，手动停止后用 run 重新启动。

地址变化会换发证书。每台设备需通过获准的安全渠道单独领取并重新导入自己的
`devices/<设备名>/config.json` 和 `server.crt`，包括本机。不要传整个 devices 目录、
`server.key` 或 `dufs.yaml`。可在中心端用以下命令核对证书指纹和有效期：

```sh
openssl x509 -in ~/.local/share/workbrain-server/server.crt -noout -fingerprint -sha256 -dates
```

## 目录、权限与维护

- `source/`：经审核的待发布资料。仅中心管理者可在本机发布，不直接通过 Dufs 对外提供。
- `share/published/`：客户端只读。所有客户端共享同一知识范围，不适合按项目划分保密等级。
- `share/handoffs/` 和 `share/inbox/`：四个账号互读，仅允许写入各自的设备子目录。
  只在同一授权范围内使用。不要用浏览器直接打开来源不明的上传内容。
- `ubuntu-01` 为中心端本机账号，始终使用回环地址；另三个账号为
  `ubuntu-02`、`windows-01` 和 `windows-02`。设备配置含明文随机口令，请妥善保管。
- `dufs.yaml` 由脚本维护，采用 YAML 兼容的 JSON 格式，包含 SHA-512 crypt 口令哈希。
  不使用匿名内容访问、删除、外部符号链接、CORS 或全权限模式。不要将目录名视作机密。
- `configure --rotate windows-02` 仅更换对应口令；`configure --renew` 换发有效期
  365 天的证书。两者都需重启服务并更新受影响的设备配置。轮换后应清理失效的包。
- 请按公司策略为整个状态目录做受保护备份，保留文件权限。Dufs 是文件服务而非备份。
  中心端停机时，客户端可以读取已有缓存；未成功发送的记录仍需在原设备上补发。
