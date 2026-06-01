# mcp-slack-bot

A small, self-hosted Slack MCP server (bot token) exposing the handful of tools an AI
agent needs to operate in Slack. One server and one bot token can back multiple agents.
Example uses:

- An agent DMs a teammate a photo consult, uploads the images as real Slack files
  (which never expire), and reads the reply later.
- An assistant DMs a user status updates and polls for replies.

Built on the official [`slack_sdk`](https://github.com/slackapi/python-slack-sdk) so the
hard parts (the `files_upload_v2` external-upload flow, retries, pagination) are handled.

## Tools

| Tool | What it does |
|---|---|
| `slack_send_message(channel_id, text, thread_ts?, username?, icon_emoji?)` | Post as the bot; optional per-message display name (e.g. "JP Support Agent"). |
| `slack_upload_files(channel_id, file_urls[], thread_ts?, initial_comment?)` | Download URLs and upload as Slack files that never expire. Large images are downscaled (~2048px, JPEG q85) for reliable transfer. |
| `slack_read_thread(channel_id, thread_ts)` | Read a thread's parent + all replies. |
| `slack_read_dm(channel_id, oldest?, limit?)` | Read recent DM/channel history (PA inbound polling). |
| `slack_search_users(query)` | Resolve users by email or name. |

Anywhere `channel_id` is accepted you may pass a user ID (`U…`) and it auto-resolves to
that user's DM channel.

## Setup

```bash
uv sync
cp .env.example .env   # then paste your xoxb- bot token
```

## Bot token scopes

`chat:write`, `chat:write.public`, `chat:write.customize`, `users:read`,
`users:read.email`, `conversations:history`, `conversations:replies`, `im:write`,
`im:history`, `files:write`

## Run (stdio)

```bash
uv run python -m slack_bot_server.server_stdio
```

Wire into a consuming repo's `.mcp.json`:

```json
{
  "mcpServers": {
    "slack-bot": {
      "command": "uv",
      "args": ["--directory", "/path/to/mcp-slack-bot",
               "run", "python", "-m", "slack_bot_server.server_stdio"]
    }
  }
}
```

The token is read from this server's own `.env`, so consumers don't need to set it.

## License

MIT — see `LICENSE`.

## Not used (deferred to Phase 2)

The Slack-native "Model Context Protocol" and "Agent or Assistant" app toggles are not
used. The native MCP feature is user-OAuth and has no file upload; the Assistant UI needs
an always-on event backend — that arrives with the ElevenLabs/Twilio orchestrator.
