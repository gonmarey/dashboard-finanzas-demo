# Finanzas (read-only): MCP extension for Claude Desktop

A local MCP server that exposes the dashboard's data **read-only**.

| Tool | Returns |
|---|---|
| `get_positions` | Every position (and cash account): name, ISIN, platform, value, weight in net worth, gain and price date |
| `get_net_worth_history` | Net worth at each month end (optional `desde` / `hasta`, YYYY-MM) |
| `get_cashflow` | Income, expenses, savings and savings rate for a `mes` (YYYY-MM; default: the current month) |
| `get_last_update` | Date of the data and prices, last good run of each source, and warnings |

## Security

- **Reads one file**: `finanzas.json`, written by `jobs/export_mcp.py`. By default, the synthetic
  demo data (bundled in the `.mcpb`, or `demo_data/mcp/` in a checkout). It never opens the database.
- **No write tools**, and it writes nothing. The file is opened with `O_RDONLY | O_NOFOLLOW`.
- **No credentials**: the extension asks for no keys or tokens, and the data file holds no IBANs,
  account or card numbers, or movements.
- **No network**: it imports no networking module and opens no port; it talks to Claude Desktop
  over stdin/stdout only.
- **Standard library only** (Python 3.9+). `tests/test_mcp_server.py` checks all of the above.

## Build the bundle

```bash
uv run python generate_demo_data.py      # the demo data the bundle ships with
uv run python mcp_server/build_mcpb.py   # → dist/finanzas-dashboard-1.0.0.mcpb
```

To point it at another data file, set "Data file" in the extension's settings in Claude Desktop.
