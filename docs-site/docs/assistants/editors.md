# Claude Code, VS Code, Cursor

These assistants are set up with a command or a settings file and an
**access token** from Prism.

## 1. Create an access token

1. In Prism, open **Connect an assistant** in the left sidebar.
2. Under **Or create a token**, give it a name you'll recognise, such as
   "work laptop", and choose when it expires.
3. Click **Create token** and **copy it now**. Prism shows it only once.

Prism then shows the exact setup for each assistant, with your token already
filled in. The same setup is below, with `YOUR_TOKEN` in its place.

!!! warning "Treat the token like a password"
    Anyone with it can use Prism as you, read-only. Keep it out of files you
    share or commit to git. If it leaks, revoke it under **Your tokens** in
    Prism and create a new one. Prism emails you a week before a token
    expires.

## 2. Add Prism to your assistant

=== "Claude Code"

    Run this in a terminal. It adds Prism for every project on this computer:

    ```bash
    claude mcp add --transport http --scope user prism https://prism.uiocloud.no/prism/mcp --header "Authorization: Bearer YOUR_TOKEN"
    ```

    Then start Claude Code and run `/mcp` to check that Prism is connected.

    !!! tip "Or sign in instead of using a token"
        Leave out the `--header` part. Then run `/mcp` in Claude Code, choose
        Prism and sign in in your browser, as described for
        [Claude](claude-connector.md).

=== "VS Code"

    Run **MCP: Open User Configuration** from the command palette and add:

    ```json
    {
      "servers": {
        "prism": {
          "type": "http",
          "url": "https://prism.uiocloud.no/prism/mcp",
          "headers": { "Authorization": "Bearer YOUR_TOKEN" }
        }
      }
    }
    ```

    Use your **user** configuration, not `.vscode/mcp.json` in a project you
    commit.

=== "Cursor"

    Add this to `~/.cursor/mcp.json` in your home folder, not in the project:

    ```json
    {
      "mcpServers": {
        "prism": {
          "url": "https://prism.uiocloud.no/prism/mcp",
          "headers": { "Authorization": "Bearer YOUR_TOKEN" }
        }
      }
    }
    ```

=== "Claude Desktop (file)"

    The easy way is to [sign in](claude-connector.md). If you'd rather use a
    token, Claude Desktop needs a settings file and
    [Node.js](https://nodejs.org) installed.

    1. Open the settings file in a text editor:
        - macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
        - Windows: `%APPDATA%\Claude\claude_desktop_config.json`

        If it doesn't exist, create it with just `{}` in it.

    2. Add the `mcpServers` part **inside the outer `{ }`**. If the file
       already has other settings, put a comma after the last one:

        ```json
        {
          "mcpServers": {
            "prism": {
              "command": "npx",
              "args": ["-y", "mcp-remote", "https://prism.uiocloud.no/prism/mcp",
                       "--header", "Authorization: Bearer YOUR_TOKEN"]
            }
          }
        }
        ```

    3. Save, then quit and restart Claude Desktop.

## 3. Try it

Ask your assistant:

```text
Use Prism to find the RFC 9293 requirement for the initial sequence number.
```

If it answers from memory instead, mention Prism by name, as above.
