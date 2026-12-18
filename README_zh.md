[English](README.md) · [简体中文](README_zh.md)

```

████████╗██████╗-██╗---██╗███████╗-██████╗-███████╗
╚══██╔══╝██╔══██╗██║---██║██╔════╝██╔═══██╗██╔════╝
---██║---██████╔╝██║---██║███████╗██║---██║███████╗
---██║---██╔══██╗██║---██║╚════██║██║---██║╚════██║
---██║---██████╔╝╚██████╔╝███████║╚██████╔╝███████║
---╚═╝---╚═════╝--╚═════╝-╚══════╝-╚═════╝-╚══════╝
---------------------------------------------------
```

![running_display](scripts/other/running_display.png)

# TbusOS v2

TbusOS 用来构建 ARM Linux 镜像、在 QEMU 中启动来宾系统，并通过统一的 CLI 和 MCP 接口排障。公开板卡包括采用 QEMU virt 和 BusyBox 的 `demo-armv7`，以及采用 Versatile Express Cortex-A9 的 `vexpress-a9`。

## 目录结构

| 路径 | 内容 |
| --- | --- |
| `boards/<board>/` | 公开板卡的 `board.yaml`，以及可选的 `mocks.yaml` 或 rootfs overlay。 |
| `boards/local/<board>/` | 本地板卡定义、overlay 和输入文件，由 Git 忽略。 |
| `kconfig/` | 公共内核配置片段。 |
| `work/<board>/` | 下载、解包和构建中间文件。 |
| `out/<board>/` | 启动镜像、调试符号、运行日志和套接字。 |

`board.yaml` 中的相对路径按板卡目录、当前检出根目录、Git 主仓库根目录的顺序查找，最后一级兼容关联 worktree。rootfs 组装使用 initramfs，并可在无需 root 权限或 loop 挂载的情况下填充 ext4 数据镜像。

## 五个 CLI 动作

在仓库根目录运行 `python3 -m pip install -e .` 安装 Python 包。在宿主机编译时，需安装板卡对应的交叉编译器和构建工具。QEMU 和 GDB 可使用宿主机安装的工具，也可在下文的容器中运行。

| 动作 | 示例 | 用途 |
| --- | --- | --- |
| `config` | `python3 -m tbusos config list --json` | 列出板卡，查看或校验板卡配置。 |
| `build` | `python3 -m tbusos build -b demo-armv7` | 构建板卡的内核和 rootfs 产物。 |
| `run` | `python3 -m tbusos run start -b demo-armv7` | 启动板卡的 QEMU 来宾系统。 |
| `debug` | `python3 -m tbusos debug --help` | 查看诊断选项。 |
| `clean` | `python3 -m tbusos clean --help` | 查看可清理的生成文件范围。 |

板卡选择依次使用 `-b/--board`、环境变量 `TBUSOS_BOARD`、仓库根目录的 `.tbusos-board` 文件中的板卡名。例如，运行 `TBUSOS_BOARD=vexpress-a9 python3 -m tbusos config validate --json` 校验所选板卡。

执行 `source scripts/env.sh --board=<name>` 可在当前 shell 中选择板卡。v2 兼容脚本还包括 `scripts/compile.sh`、`scripts/install.sh`、`scripts/run.sh` 和 `scripts/clean.sh`。例如，执行 `./scripts/compile.sh -b demo-armv7` 可构建示例板卡。

## Docker

先构建镜像，再进入挂载了当前仓库并映射服务端口的容器，在容器终端执行 CLI。

```sh
docker compose build tbusos
docker compose run --rm --service-ports tbusos bash

python3 -m tbusos config validate -b demo-armv7 --json
python3 -m tbusos build -b demo-armv7
python3 -m tbusos run start -b demo-armv7
```

Compose 默认选择 `demo-armv7`，兼容 rootless Docker。使用来宾系统时保持容器运行。镜像构建后，也可以在宿主机执行 `python3 -m tbusos run start -b demo-armv7 --docker`，通过 Docker 启动 QEMU。

QEMU 默认无图形窗口。内核串口日志写入 `out/<board>/runtime/serial.log`。启用 VirtIO-Serial 的板卡可通过同目录的 `shell.sock` 或配置的 Telnet 端口执行来宾命令。`qmp.sock` 用于 QEMU 控制。启用图形界面的板卡可通过 VNC 访问。

## MCP Server

将 MCP 客户端的工作目录设为仓库根目录，以下配置会启动 stdio 服务。多次调用复用同一个服务进程，以保留虚拟机和 GDB 会话状态。

```json
{
  "mcpServers": {
    "tbusos": {
      "command": "python3",
      "args": ["-m", "tbusos", "mcp"]
    }
  }
}
```

| 工具 | 用途 |
| --- | --- |
| `vm_control` | 启动、停止和查询 QEMU 虚拟机。 |
| `guest_shell` | 在来宾 shell 中执行命令。 |
| `guest_gdb` | 通过持久的 GDB/MI 会话调试。 |
| `vm_ui` | 查看和操作启用了图形界面的来宾系统。 |
| `debug_analyze` | 分析已采集的跟踪、日志与性能数据。 |
| `board_config` | 列出、查看和校验板卡配置。 |

调用参数以客户端发现的工具 schema 为准。完整排障流程见仓库内的技能指南。[TbusOS 技能](skills/tbusos/SKILL.md)

## 外设 Stub

板卡可通过 `mocks` 字段引用 `mocks.yaml`，在其中定义 Unix 套接字或 TCP 端点以及请求响应规则。公开示例提供带 LRC 响应的二进制交互，也包含收到 `PING` 后延迟回复 `PONG` 的 TCP 规则。发送 `DROP` 可复现连接被关闭的情况。[示例 Stub 配置](boards/demo-armv7/mocks.yaml)

运行 `python3 -m tbusos run stub -b demo-armv7`，连接 `out/demo-armv7/runtime/mocks/framed-rpc.sock`。发送 `00 03 a5 10 01`，应收到 `00 04 06 10 01 17`。前两个字节按大端编码负载长度。规则同时检查前缀和偏移 2 处的字节，用 `{req[1]}` 和 `{req[2:3]}` 复制请求字节，再用 `{lrc}` 追加此前所有应答负载字节的异或值。

端点默认使用 `raw`。将 `framing.mode` 设为 `length_prefix` 可处理拆包和粘包，支持 2 或 4 字节长度头，可选大小端及长度是否含头。分帧端点默认允许 32 个连接，空闲超时为 60 秒。`reply_empty_frame` 显式回复空帧，`raw_reply` 跳过封帧。截断（`partial_bytes`）和分片（`reply_chunk_bytes`、`reply_chunk_delay_ms`）作用于最终线上字节。可在套接字同目录的 `stub.log` 中查看帧和错误。

## 开源卫生门禁

严格模式扫描 Git 跟踪的文件，检查私有板卡文件、二进制产物、硬编码的用户主目录路径和敏感词清单。将本地板卡放在 `boards/local/`，生成文件放在 `work/` 和 `out/`。CI 在 Python 3.8 和 3.11 上运行门禁、pytest 和公开板卡校验。

```sh
python3 scripts/check_oss_hygiene.py --strict
```
