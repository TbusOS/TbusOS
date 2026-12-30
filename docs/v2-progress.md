# TbusOS v2 开源进度与路线图

## 当前状态

`develop` 已合入 TbusOS v2 核心架构（`v2.0.0`），覆盖 ARM Linux 镜像构建、QEMU 启动和调试。仓库保存引擎源码和通用配置，`work/<board>/` 存放下载、解包和编译中间文件，`out/<board>/` 存放启动镜像、调试符号和运行时文件。本地板卡配置和输入集中在 `boards/local/`，由 Git 忽略。引擎支持 Python 3.8+，Python 运行时仅使用标准库与 PyYAML。

## 已实现模块

### 目录与板卡体系

- `boards/demo-armv7/` 提供 QEMU `virt` 与 BusyBox 示例及外设 Stub 配置，`boards/vexpress-a9/` 提供 Versatile Express Cortex-A9 板卡配置。
- `boards/local/README.md` 说明本地板卡配置、文件查找顺序和扩展入口。`.gitignore` 隔离本地板卡内容、默认板卡文件 `.tbusos-board` 以及 `work/`、`out/` 产物目录。
- `kconfig/` 提供四份通用片段，分别为 `arm-virt-base.fragment`、`debug-perf.fragment`、`gui-input.fragment` 和 `mtd-ubi.fragment`。

### 五个核心动作

| 动作 | 已实现能力 |
| --- | --- |
| `config` | 发现并查看板卡，校验配置，检查宿主机构建工具及输入文件。板卡选择优先级从高到低为 `-b/--board`、`TBUSOS_BOARD`、`.tbusos-board`，可用 `config use` 设置本地默认板卡。 |
| `build` | 以 out-of-tree 方式构建内核和 `external_modules`，交叉编译 ARMv7 `perf`。镜像组装全程无需 root，使用 `newc` cpio 生成 `initramfs.cpio.gz`，通过 `mke2fs -d` 填充 `data.ext4`，并在 `manifest.json` 中记录两份镜像的大小和 SHA-256。 |
| `run` | 支持 `virt,highmem=off` 和 `vexpress-a9`，提供 `diag`（默认）、`full`、`mtd` 三种启动模式，以及启动、停止和状态查询。设备接入和外设模拟见下文。 |
| `debug` | 生成 `gdbinit` 脚本并维护持久 GDB/MI 会话，使用状态机解析多行 strace 记录，汇总 perf 结果，并生成可限制字符数的 AI 排障简报。 |
| `clean` | 默认清理所选板卡的输出和构建中间目录，保留已解包的内核源码。加 `--all` 同时清理该板卡的整个工作目录，可用 `--dry-run` 预览。 |

运行层按板卡配置提供以下能力。

- SLIRP 用户态网络和 TCP 端口转发，通过 VirtIO-9p 提供宿主机共享目录。
- VirtIO-Serial 持久 Shell。QEMU `virt` 上的 `serial_bridges` 可将宿主机 Unix 套接字接入来宾，指定 `port_name` 时使用具名 `virtserialport`。
- VirtIO-GPU 与 VNC。设置 `display_width` 和 `display_height` 可指定显示分辨率。QMP 提供状态查询、截图和按键、指针输入。
- `PeripheralStubServer` 支持 Unix 套接字与 TCP 端点，通过 `mocks.yaml` 匹配请求并应答，支持 `raw` 与长度前缀分帧（`length_prefix`，2/4 字节大小端、拆包/粘包、`match_prefix_hex`/`match_bytes`、`reply_template_hex`、`reply_empty_frame`、`raw_reply`）、十六进制 LRC 应答（`reply_lrc_hex`）、分片发送、延迟（`delay_ms`）和断连（`disconnect`）故障注入；配置校验层（`tbusos/stub_schema.py`）由 `config validate` 与 `run stub` 共享。

### CLI 与 MCP

统一 CLI 可通过 `tbusos` 或 `python3 -m tbusos` 调用，支持 `--json` 输出。常驻 MCP Server 使用 stdio JSON-RPC 2.0，按板卡复用 Shell、GDB/MI 和 QMP 长连接。服务提供六个工具。

| 工具 | 用途 |
| --- | --- |
| `vm_control` | 启动、停止和查询 QEMU 虚拟机。 |
| `guest_shell` | 在来宾 Shell 中执行命令。 |
| `guest_gdb` | 通过持久 GDB/MI 会话进行调试。 |
| `vm_ui` | 截图并发送键盘或指针输入。 |
| `debug_analyze` | 分析已采集的跟踪、日志和性能数据。 |
| `board_config` | 查找、查看和校验板卡配置，检查宿主机环境。 |

### 工具链与文档

- `scripts/{env,compile,install,run,clean}.sh` 保留兼容入口，以薄壳调用引擎，无需 `sudo`。
- `scripts/check_oss_hygiene.py` 检查 Git 跟踪内容中的本地板卡文件、构建产物、硬编码用户目录和敏感词。
- `Dockerfile` 和 `docker-compose.yml` 提供容器运行环境。GitHub Actions 在 Python 3.8 和 3.11 上运行测试、开源卫生门禁和公开板卡配置校验。
- 中英文 README 提供上手说明，`skills/tbusos/SKILL.md` 记录调试工作流。

### 公开板卡验收

2026-12-18 已在纯净公开检出 + 固定 Docker 容器镜像（`tbusos:latest`，Debian 12 bookworm、`arm-linux-gnueabi-gcc 12.2.0`、`qemu-system-arm 7.2.22`、`gdb-multiarch 13.1`、`Python 3.11.18`）中完成 `demo-armv7` 与 `vexpress-a9` 两块公开板卡的从零实编、镜像摘要核对、QEMU 启动、来宾命令探活、内核 GDB 栈帧读取与进程/目录清理全部 8 步端到端验收（两份报告均为 `ok: true`、`full_signoff: true`、`exit_code: 0`）。

**固定上游构建输入与 SHA-256**：

- `linux-5.15.148.tar.xz`（`cdn.kernel.org`）：`c48575c97fd9f4767cbe50a13b1b2b40ee42830aba3182fabd35a03259a6e5d8`
- `linux-5.15.53.tar.xz`（`cdn.kernel.org`）：`f3aa717243051f3fcca90ebfe26fe5c3a596c2f6047846e8d1724ea90df77b07`
- `busybox-1.36.1.tar.bz2`（`busybox.net`）：`b8cc24c9574d809e7279c3be349795c5d5ceb6fdf19ca709f80cde50e47de314`
- 容器内交叉编译静态 ARM `busybox`（`qemu-arm-static` 实跑验证）：`4f09c0143055b3e0d91238d8c8d5544e212d8420600c7e0f4c1b7440e2f7a4eb`

**两板真实容器验收记录**：

| 板卡 | 构建与核心产物摘要（SHA-256 前 12 位） | 来宾命令通道与结果 | 内核 GDB 探活 | 结论 |
| --- | --- | --- | --- | --- |
| `demo-armv7` | Linux 5.15.148 + ARM `perf` + BusyBox：`zImage` 11,072,000 B（`a714722fb041`）、`vmlinux` 329,155,752 B（`b1d6662dc9fb`）、`initramfs.cpio.gz` 6,470,065 B（`797a40a6ffbd`）、`data.ext4` 33,554,432 B（`d8d5b060811f`） | `virtio-serial`（`/dev/hvc0`），唯一标记回显且 `exit_code=0` | `gdb-multiarch` 连接 `127.0.0.1:1234`，栈帧 `0xc0321748`（`cpu_v7_do_idle`，`proc-v7.S:78`） | 8/8 PASS，`full_signoff: true` |
| `vexpress-a9` | Linux 5.15.53 + DTB + BusyBox：`zImage` 5,614,384 B（`7211a1bd8a2f`）、`vmlinux` 155,127,908 B（`641be135acd0`）、`vexpress-v2p-ca9.dtb` 14,081 B（`b67cd4033bd0`）、`initramfs.cpio.gz` 1,178,973 B（`e4fdfa8483ee`）、`data.ext4` 33,554,432 B（`8345ac48484c`） | `serial-stdio`（`ttyAMA0`），唯一标记回显且 `exit_code=0` | `gdb-multiarch` 连接 `127.0.0.1:1234`，栈帧 `0x8011ab88`（`cpu_v7_do_idle`，`proc-v7.S:78`） | 8/8 PASS，`full_signoff: true` |

复测命令（在独立公开工作区准备对应内核源码和静态 ARM BusyBox，确认无同名本地板卡且宿主转发端口及 1234 空闲）：

```sh
python3 scripts/verify_public_board.py --board demo-armv7 --timeout 3600 --json --output out/demo-report.json
python3 scripts/verify_public_board.py --board vexpress-a9 --timeout 3600 --json --output out/vexpress-report.json
```

`--repo-root` 指定工作区，`--docker` 仅将 QEMU 放入容器，构建和 GDB 在脚本所在环境执行。可用 `--gdb-binary` 指定调试器。`--skip-build` 仅复测已有产物，构建步骤记为 `skip`，即使复测成功也保留 `full_signoff: false`。

## 验证状态

| 检查 | 结果 |
| --- | --- |
| `python3 -m pytest tests -q -p no:cacheprovider` | 219 项通过（Python 3.8.10）。 |
| `python3 scripts/check_oss_hygiene.py --strict` | 0 违规，0 扫描错误。 |
| 公开板卡容器端到端验收（`demo-armv7` / `vexpress-a9`） | 双板全部 8 步通过，`full_signoff: true`。 |

## 后续路线图

1. ~~对 `demo-armv7` 和 `vexpress-a9` 分别完成端到端实编验证，记录从内核与 rootfs 构建、镜像校验到 QEMU 启动、来宾 Shell 和调试接口可用的结果。~~（2026-12-18 已完成）
2. ~~扩展外设 Stub 的协议规则，评估长度前缀分帧和二进制帧应答模板，覆盖拆包、粘包以及延迟、断连后的行为。~~（2026-12-17 已完成）
3. ~~完成 `develop_v2` 的合并评审与发布收尾，复核公开板卡验证结果、CI 和开源卫生门禁，再整理发布说明。~~（2026-12-18 已完成，已清理临时分支并 squash 合入 `develop`，发布 `v2.0.0`）
