---
name: tbusos
description: Build and boot TbusOS boards in QEMU, then diagnose guest behavior with peripheral stubs, serial logs, persistent GDB/MI, and perf. Use for TbusOS VM setup, board validation, or guest debugging.
---

# TbusOS

## Quick setup

Run from the repository root. Select a board with `-b/--board`, `TBUSOS_BOARD`, or the name in `.tbusos-board`, in that order. Public examples are `demo-armv7` and `vexpress-a9`.

| Action | Command | Purpose |
| --- | --- | --- |
| `config` | `python3 -m tbusos config validate -b demo-armv7 --json` | Validate board settings and file references. Use `config list --json` to discover boards. |
| `build` | `python3 -m tbusos build -b demo-armv7` | Build guest images and symbols. Check `build --help` for available targets. |
| `run` | `python3 -m tbusos run start -b demo-armv7` | Start QEMU. Use `--docker` if the host runs QEMU through Docker. |
| `debug` | `python3 -m tbusos debug --help` | Find the CLI options for diagnostics and artifact analysis. |
| `clean` | `python3 -m tbusos clean --help` | Check the cleanup scope before removing generated files. |

## Stateful MCP server

Set the MCP client working directory to the checkout and keep one stdio server session open across calls.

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

Read the client's discovered tool schemas before sending arguments.

| Tool | Use |
| --- | --- |
| `vm_control` | Start, stop, and check the VM. |
| `guest_shell` | Run commands in the guest shell. |
| `guest_gdb` | Keep GDB/MI breakpoints and inferior state across calls. |
| `vm_ui` | Inspect or interact with a GUI-enabled guest. |
| `debug_analyze` | Analyze collected diagnostic evidence, including traces and profiles. |
| `board_config` | Discover, inspect, and validate board configurations. |

## Full boot and live debugging

1. Build the board with `python3 -m tbusos build -b <board> --all`, then generate the debug setup with `python3 -m tbusos debug gdbinit -b <board>`. Start it with `python3 -m tbusos run start -b <board> --full --gui --stub`, or call `vm_control` with `action: start`, `boot_mode: full`, `gui: true`, and `stub: true`. Choose `--gui` for the VirtIO display and VNC, and `--stub` for the board's configured peripheral endpoints. Add `--docker` or `docker: true` when using containerized QEMU.
2. Use `guest_shell` to check PID 1, active services, and the guest display and input nodes. Exercise a configured peripheral request and check the response. For GUI checks, run the guest application and connect a VNC client to the configured display (`127.0.0.1:5900` for display `:0`). Call `vm_ui` with `action: screendump` to save the current frame to `out/<board>/runtime/screen.ppm` by default. Use `action: send_key` with `keys: ["ret"]` to send Enter.
3. In the guest, start `gdbserver :2345 /path/to/program` in the background. Call `guest_gdb` with `action: connect`, the configured host forwarding port, `extended: false`, and the matching host-side ELF in `binary`. Call `backtrace` and `registers` in the same MCP session, then `close` when finished.
4. Run `perf stat -- /path/to/program` in the guest. Pass the captured output as `perf_text` to `debug_analyze` with `action: perf`, or provide a readable file with `perf_path`. Use `action: brief` with the profile, a `console_path` or `gdb_bt` as available, and `max_chars` to bound the diagnostic summary. Stop the VM through `vm_control` when the session is complete.

## Diagnostic loop

1. Validate the board and confirm the toolchain, source inputs, and active board name.
2. Build the images and identify the matching symbols. Look under `out/<board>/` for outputs and `work/<board>/` for build intermediates.
3. Boot the guest, enable the board's peripheral stubs when the scenario needs them, and check guest shell readiness. Reproduce with a defined input and expected result.
4. Use Strace and `out/<board>/runtime/serial.log` to locate the first unexpected state transition. Match timestamps and include the relevant stub response.
5. Use the same GDB/MI session to inspect the transition with matching guest symbols. Use perf on a repeatable workload to find hotspots when profiling is available.
6. Retest with the same inputs. Write an AI brief of at most eight lines with the symptom, reproduction, observed evidence, unresolved hypotheses, and artifact paths.
