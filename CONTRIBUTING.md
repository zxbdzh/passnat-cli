# Contributing to PassNAT CLI / 参与项目

[README.md](README.md) · [README.zh-CN.md](README.zh-CN.md) · [Pull Requests](https://github.com/zxbdzh/passnat-cli/pulls)

Start from `main`. For a bug, say whether you were inspecting a plan or applying a change, and whether the preview was standalone or shared. Never include real hostnames, credentials, tunnel IDs, certificates, state files or raw logs. Follow [Security](SECURITY.md) for sensitive reports.

- Verify CLI help and `passnat schema` offline. Use synthetic files and mocked services. See [Contributing](README.md#contributing) for the offline test command.
- If a change affects sharing, explain what becomes reachable, what stays private, and how to undo it. Do not create a public endpoint to demonstrate a documentation change.

请从 `main` 建分支，说明预演或执行、独立预览或共享隧道。用虚构数据复现，[离线验证](README.zh-CN.md#参与项目)不需要真实凭据。涉及映射或白名单时列明公开范围和撤回方法；安全问题遵循[安全说明](SECURITY.md)。
