# 私有板卡

每块私有板卡在 `boards/local/<board>/` 下独立配置。

| 路径 | 用途 |
| --- | --- |
| `board.yaml` | 板卡名称、内核构建、rootfs 和 QEMU 配置 |
| `kconfig/` | 板卡专用的内核配置片段 |
| `overlay/` | 合入 rootfs 的板卡文件，目录结构对应目标系统 |
| `mocks.yaml` | 可选的外设模拟端点和响应规则 |
| `hygiene-blocklist.txt` | 可选的本地敏感词清单 |

`.gitignore` 用 `boards/local/*` 忽略该目录下的私有配置和文件，并用
`!boards/local/README.md` 放行本说明。私有板卡配置保留在本地，勿强制添加到 Git。

`board.yaml` 中的文件引用使用相对路径，按板卡目录、当前仓库根目录、Git
公共主仓库根目录的顺序查找，采用第一处存在的路径。在 linked worktree 中，最后一级
可引用主仓库旁边的资源。例如，`kconfig/board.fragment` 可引用板卡自己的片段，
`kconfig/debug-perf.fragment` 可引用仓库的通用片段。

## 外部内核模块

`kernel.external_modules` 列出要随板卡内核编译的外部模块。每项指定
`name`、`source_dir`，也可指定 `include_dirs` 和 `extra_cflags`。
引擎先把源码复制到 `work/<board>/modules/<name>/`，再使用板卡的内核和工具链构建，
将生成的 `.ko` 放入 `out/<board>/kernel/modules/`。
`kernel.module_install_dir` 指定模块在 initramfs 中的安装目录，默认为
`lib/modules`。该路径相对于 guest 根目录。加载时机由板卡的启动脚本决定。

## 启动模式与串口桥接

`qemu.cmdline` 用于默认诊断模式，`qemu.full_cmdline` 用于
`run start --full`，`qemu.mtd_cmdline` 用于 `run start --mtd`。
各模式可用 `rdinit=` 指向对应的 initramfs 入口。未设置专用命令行时，
引擎回退到 `qemu.cmdline`。

`qemu.display_width` 和 `qemu.display_height` 可选，用于设置 `--gui` 模式下
`virtio-gpu-device` 的宽度和高度（单位为像素）。两个字段须同时设置，且均为
不小于 64 的整数。省略两个字段时使用 QEMU 的默认分辨率。

`virt` 机型可通过 `qemu.serial_bridges` 将宿主机 Unix socket 接到 guest。
每项指定唯一的 `id` 和相对于 `out/<board>/runtime/mocks/` 的 `socket`。
例如，`{id: peripheral0, socket: peripheral.sock}` 对应模拟端点的
`path: peripheral.sock`。配置了诊断串口时，诊断控制台先占用 `/dev/hvc0`，
此桥接控制台随后使用 `/dev/hvc1`。可选的 `port_name` 会改用具名
VirtIO-Serial 端口。QEMU 以客户端模式连接，连接中断后每秒重试。
可用 `--stub` 在启动 QEMU 前创建模拟端点。
