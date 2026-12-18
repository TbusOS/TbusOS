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

TbusOS builds ARM Linux guests, boots them in QEMU, and provides a consistent CLI and MCP interface for debugging. The public boards are `demo-armv7` (QEMU virt with BusyBox) and `vexpress-a9` (Versatile Express Cortex-A9).

## Repository layout

| Path | Contents |
| --- | --- |
| `boards/<board>/` | Public board definitions in `board.yaml` and optional `mocks.yaml` or rootfs overlays. |
| `boards/local/<board>/` | Git-ignored board definitions, overlays, and inputs for local use. |
| `kconfig/` | Shared kernel configuration fragments. |
| `work/<board>/` | Downloaded, extracted, and intermediate build files. |
| `out/<board>/` | Boot images, symbols, and runtime logs and sockets. |

Relative file references in `board.yaml` are resolved in order against the board directory, the current checkout root, and the main repository root for a linked Git worktree. Rootfs assembly uses an initramfs and can populate an ext4 data image without loop mounts or root privileges.

## Five CLI actions

From the checkout root, install the Python package with `python3 -m pip install -e .`. For native builds, install the board's cross compiler and the host build tools. QEMU and GDB can run on the host or in the container described below.

| Action | Example | Purpose |
| --- | --- | --- |
| `config` | `python3 -m tbusos config list --json` | Discover boards and inspect or validate their settings. |
| `build` | `python3 -m tbusos build -b demo-armv7` | Build the board's kernel and rootfs artifacts. |
| `run` | `python3 -m tbusos run start -b demo-armv7` | Boot the board's QEMU guest. |
| `debug` | `python3 -m tbusos debug --help` | Find CLI options for diagnostics. |
| `clean` | `python3 -m tbusos clean --help` | Check which generated files can be removed. |

Board selection uses `-b/--board`, then `TBUSOS_BOARD`, then the board name in the checkout's `.tbusos-board` file. For example, `TBUSOS_BOARD=vexpress-a9 python3 -m tbusos config validate --json` validates the selected board.

To select a board in your shell, run `source scripts/env.sh --board=<name>`. The other v2 compatibility scripts are `scripts/compile.sh`, `scripts/install.sh`, `scripts/run.sh`, and `scripts/clean.sh`. For example, run `./scripts/compile.sh -b demo-armv7` to build for the demo board.

## Docker

Build the image, then open a shell with the checkout mounted and service ports published. Run the CLI inside that shell.

```sh
docker compose build tbusos
docker compose run --rm --service-ports tbusos bash

python3 -m tbusos config validate -b demo-armv7 --json
python3 -m tbusos build -b demo-armv7
python3 -m tbusos run start -b demo-armv7
```

Compose defaults to `demo-armv7` and supports rootless Docker. Keep the container open while using the guest. With the image built, the host CLI can also start QEMU through Docker using `python3 -m tbusos run start -b demo-armv7 --docker`.

QEMU runs headless by default. Read the kernel serial log at `out/<board>/runtime/serial.log`. On boards that enable VirtIO serial, use `shell.sock` in the same runtime directory or the configured Telnet port for guest commands. `qmp.sock` in that directory carries QEMU control traffic. VNC is available when the board enables a GUI.

## MCP server

Configure an MCP client to launch the stdio server with the checkout as its working directory. Keep the same server process running across calls to retain the guest and GDB session state.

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

| Tool | Purpose |
| --- | --- |
| `vm_control` | Start, stop, and check the QEMU VM. |
| `guest_shell` | Execute commands in the guest shell. |
| `guest_gdb` | Debug with a persistent GDB/MI session. |
| `vm_ui` | Inspect and interact with a GUI-enabled guest. |
| `debug_analyze` | Analyze collected traces, logs, and profiles. |
| `board_config` | List, inspect, and validate board definitions. |

Follow the client's discovered tool schemas for arguments. The repository skill describes the diagnostic workflow. [TbusOS skill](skills/tbusos/SKILL.md)

## Peripheral stubs

A board can point its `mocks` setting to a `mocks.yaml` file with Unix socket or TCP endpoints and request-response rules. The public demo includes a binary exchange with an LRC response and a TCP rule that replies `PONG` to `PING` after a short delay. Its `DROP` rule closes the connection so you can reproduce a disconnect. [Demo stub configuration](boards/demo-armv7/mocks.yaml)

Run `python3 -m tbusos run stub -b demo-armv7` and connect to `out/demo-armv7/runtime/mocks/framed-rpc.sock`. Send `00 03 a5 10 01` to receive `00 04 06 10 01 17`. The two-byte big-endian length counts payload bytes. The rule checks the prefix and byte at offset 2, copies request bytes with `{req[1]}` and `{req[2:3]}`, then appends their XOR with `06` using `{lrc}`.

Endpoints default to `raw`. Set `framing.mode` to `length_prefix` to handle split and coalesced frames. Choose a 2- or 4-byte header, byte order and whether the length includes the header. Framed endpoints default to 32 connections and a 60-second idle timeout. Use `reply_empty_frame` for an explicit empty frame or `raw_reply` to skip framing. Truncation (`partial_bytes`) and chunking (`reply_chunk_bytes`, `reply_chunk_delay_ms`) apply to wire bytes. Check `stub.log` beside the socket for frames and errors.

## Open-source hygiene

The strict gate scans files tracked by Git for private board files, binary artifacts, hard-coded user home paths, and terms from the hygiene blocklist. Keep local boards under `boards/local/` and generated files under `work/` and `out/`. CI runs the gate, pytest, and public board validation on Python 3.8 and 3.11.

```sh
python3 scripts/check_oss_hygiene.py --strict
```
