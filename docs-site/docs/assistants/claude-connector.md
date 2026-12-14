# Claude (sign in)

Works in Claude on the web ([claude.ai](https://claude.ai)), the desktop app
and the mobile apps. You sign in to Prism once. There's no key or file to
copy.

## Connect

1. In Claude, open **Settings > Connectors**.
2. Click **Add custom connector**.
3. Name it **Prism** and paste this address:

    ```text
    https://prism.uiocloud.no/prism/mcp
    ```

4. Click **Add**, then **Connect**. Claude opens Prism in your browser.
5. Sign in to Prism with your email and password.
6. Prism asks **"Allow Claude to use Prism?"**. Check the details and click
   **Allow**.

You're back in Claude, and Prism is connected.

!!! note "Sign in with email and password"
    Use email and password on the sign-in step. "Sign in with Google" doesn't
    bring you back to the approval page yet.

<!-- TODO(jie): confirm the exact Claude button names ("Add", "Connect")
after trying it on production, and add a screenshot of the approval page. -->

## Try it

Start a new chat and ask:

```text
Use Prism to check whether RFC 5246 is still current.
```

Claude may ask your permission the first time it uses a Prism tool. For a
deeper question, use the **research_decision** prompt from Claude's prompt
menu, or ask:

```text
Use Prism to find out why LEDBAT chose a 100 ms target delay.
```

## Disconnect

Either:

- in Prism, open **Connect an assistant** and click **Disconnect** next to
  Claude under **Connected apps**, or
- in Claude, remove the connector under **Settings > Connectors**.

Disconnecting in Prism stops access immediately, on every device.

## How it stays safe

- Claude can only **read** from Prism, as you. It can't change anything.
- Claude never sees your password. You type it on Prism's own page.
- Access renews in the background and ends as soon as you disconnect.
