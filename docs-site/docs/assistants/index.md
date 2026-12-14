# Connect an AI assistant

You can use Prism from the AI assistant you already work with: Claude,
Claude Code, VS Code, Cursor, and others that support **MCP** (the Model
Context Protocol). Your assistant then looks things up in Prism while it
helps you, for example to check an RFC requirement while you write code.

## What your assistant can do with Prism

- **Quick lookups:** find the exact passage behind a requirement, check
  whether an RFC is current, and fetch RFC or draft text.
- **Research:** the same tools Prism's own research uses, to work out why a
  working group decided something. Search drafts and their changes, mailing
  lists, meeting minutes and IESG ballots.
- **The research_decision prompt:** gives your assistant Prism's research
  method and fact-checking rules. In Claude Code it appears as
  `/research_decision`.

Everything is **read-only**: your assistant can't change anything in Prism.
Your assistant's own model writes the answer, so these lookups use **none of
your model credit in Prism**. You don't even need to
[set up a model](../set-up-your-model.md) in Prism for this.

## Two ways to connect

| | How | For |
|---|---|---|
| **Sign in** | Paste Prism's address, then sign in to Prism in your browser | [Claude](claude-connector.md) on the web, desktop or phone, and other assistants that support sign-in |
| **Access token** | Create a token in Prism and put it in your assistant's settings | [Claude Code, VS Code, Cursor](editors.md) |

Prism's address for assistants is:

```text
https://prism.uiocloud.no/prism/mcp
```

## Getting the most out of it

Assistants sometimes answer from memory instead of asking Prism. For
questions about IETF specs, mention Prism, for example:

```text
Use Prism to check whether RFC 5246 is still current.
```

You can see and disconnect your connected apps, and revoke tokens, in Prism
under **Connect an assistant** in the left sidebar.
