"""The extension's entry point (manifest.json server.entry_point): runs Mnemolith's MCP server, the same as
`python -m mnemolith serve`, which is what manifest.json's mcp_config starts."""
from mnemolith.cli import main

if __name__ == "__main__":
    main(["serve"])
