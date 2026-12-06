First release of the unofficial Azahar MCP server and CLI for testing
Nintendo 3DS homebrew.

- Launch a `.3dsx`, `.elf` or `.cia` in a throwaway sandbox with its own
  config and SD card copy, or attach to an Azahar that is already running.
  Stopping a session archives Azahar's log, the app's SD logs and the
  screenshots into one folder per session, then deletes the sandbox.
- Send buttons, taps, drags and Circle Pad input through Azahar's RPC v2
  input or through an optional in-app mailbox
  (`include/azahar_mcp_mailbox.h`) that confirms each command. Taps and
  drags fall back to a built-in DSU touch server.
- Run YAML scenarios that wait on log lines and memory values, assert
  memory by ELF symbol or struct member, take screenshots, and save or load
  states. The whole file is validated before any input is sent, and the
  result is one JSON verdict with a status and duration per step.
- Compile the same steps into Azahar TAS movies. `azahar-mcp-run calibrate`
  fits an app's input record timing from one recording so replays stay in
  sync, and `decompile` turns a recording back into editable steps.
- Read and write memory, search ELF symbols, and pause the app for
  registers and a symbolized backtrace through Azahar's GDB stub.
- Download the smoke ZIP for a matching ROM and ELF with live, state and
  movie scenarios, or the skill ZIP to install the agent workflow.

Start with [Getting started](https://github.com/RigleGit/azahar-mcp/blob/v1.0.0/docs/getting-started.md),
then follow [Testing your homebrew, step by step](https://github.com/RigleGit/azahar-mcp/blob/v1.0.0/docs/guide.md).
