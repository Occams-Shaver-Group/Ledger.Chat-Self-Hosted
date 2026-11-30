# Agent notes

- **Install / self-host:** read
  [`.agents/skills/ledger-chat-install/SKILL.md`](.agents/skills/ledger-chat-install/SKILL.md).
  It is the verification-first quick start for Docker Compose, the first owner,
  the UI and the MCP gateway.
- **MCP tools:** the root [`SKILL.md`](SKILL.md) is generated from
  `skills/registry.yaml`; [`MCP_DOCUMENTATION.md`](MCP_DOCUMENTATION.md) is the
  human guide. Do not hand-edit the generated files.
- **Capabilities and limits:** [`FEATURES.md`](FEATURES.md) is the checked
  capability map; [`docs/COMPLIANCE.md`](docs/COMPLIANCE.md) states what may and
  may not be claimed in each region.
- **Never commit** `.env`, `*.pem`, real books or secrets. Generate keys with
  `scripts/gen-jwt-keys.sh` and keep `.env` at `0600`.
- The stack is **functional, not certified**. Read the README project status
  before putting real books in it.
