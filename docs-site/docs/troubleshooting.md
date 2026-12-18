# Troubleshooting and FAQ

## Model and answers

Most problems are in the model setup. See
[When it doesn't work](set-up-your-model.md#when-it-doesnt-work) for:

- "Prism needs your own model to run this"
- an invalid API key
- out of credit
- an empty model list
- answers that stop early

## Signing in

**I didn't get the verification code.** Check your spam folder, wait a minute,
then ask for a new code with **Resend code**.

**I forgot my password.** On the sign-in page, click **Forgot password?**.
Prism emails you a reset code.

**"Sign in with Google" doesn't work.** Use email and password for now. We're
working on it.

## AI assistants

**My assistant doesn't use Prism.** Mention it: *"Use Prism to …"*. Check that
Prism shows as connected in your assistant (in Claude Code, run `/mcp`).

**"A valid Prism access token is required."** The token is wrong, expired or
revoked. Create a new one under **Connect an assistant** and update your
assistant's settings.

**"Prism access tokens only work with the MCP endpoint."** Tokens work only at
`https://prism.uiocloud.no/prism/mcp`, not for Prism's web pages.

## Questions

**Does Prism store my API key?** Yes, encrypted, and it's used only for your
own questions. Nobody else can use it, and you can remove it any time under
**Settings > Model Provider**.

**Who pays for the model?** You do, directly to your model provider. Prism
doesn't charge anything. UiO students and staff can use GPT UiO's free models
instead: see [Set up your model](set-up-your-model.md#1-get-an-api-key).

**Does using Prism from Claude or my editor cost me model credit in Prism?**
No. Your assistant's own model writes the answer. Prism only provides the
lookups.

<!-- TODO(jie): add the questions students and colleagues actually ask. -->

## Still stuck?

<!-- TODO(jie): say how to get help: an email address, an issue tracker, or a
channel. -->
