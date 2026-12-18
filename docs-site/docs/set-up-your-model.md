# Set up your model

Prism writes answers with an AI model that **you** connect, using **your own**
API key. This page shows how, step by step. If anything goes wrong, see
[When it doesn't work](#when-it-doesnt-work) at the end.

!!! info "Why your own key?"
    Your key is used only for your own questions. Prism never runs your
    question on anyone else's key, and nobody else can use yours. It's stored
    encrypted, and you pay your model provider directly for what you use.
    UiO students and staff can use
    [GPT UiO's free models](#1-get-an-api-key) instead.

There are three steps:

1. [Get an API key](#1-get-an-api-key) from a model provider.
2. [Add the key to Prism](#2-add-the-key-to-prism).
3. [Choose your default model](#3-choose-your-default-model).

## 1. Get an API key

An API key is a long secret string that lets Prism use a model on your
account. Pick one provider:

=== "OpenRouter (recommended)"

    One key gives you models from many companies (Anthropic, OpenAI, Google,
    and others), so you can try several and keep the one you like.

    1. Sign up at [openrouter.ai](https://openrouter.ai).
    2. Add some credit under **Credits**. A small amount is enough to start.
    3. Open **Keys** and click **Create key**. Give it a name such as
       "Prism".
    4. Copy the key. It starts with `sk-or-`.

=== "Anthropic"

    For Claude models, directly from Anthropic.

    1. Sign up at [console.anthropic.com](https://console.anthropic.com).
    2. Add credit under **Billing**.
    3. Open **API keys** and click **Create key**.
    4. Copy the key. It starts with `sk-ant-`.

=== "OpenAI"

    For GPT models, directly from OpenAI.

    1. Sign up at [platform.openai.com](https://platform.openai.com).
    2. Add credit under **Billing**.
    3. Open **API keys** and click **Create new secret key**.
    4. Copy the key. It starts with `sk-`.

=== "GPT UiO (UiO students and staff)"

    If you're a student or employee at the University of Oslo, you can use
    the free models in [GPT UiO](https://gpt.uio.no) with Prism. These are
    open-weight models, such as GPT OSS, Kimi, Gemma and GLM, running on
    UiO's own servers. You pay nothing.

    **Get API access (once).** Using GPT UiO in the browser doesn't give
    you API access. To get it, email UiO's GPT team and say what you'll use
    the API for (for example: "research on IETF standards with Prism").
    UiO handles requests about once a week. See UiO's page
    [Order access to the GPT UiO API](https://www.uio.no/tjenester/it/ki/gpt-uio/hjelp/api/bestilling-av-tilgang-til-gpt-uio-api.html)
    for the address and the current rules.

    **Create a key.**

    1. Sign in at [gpt.uio.no](https://gpt.uio.no).
    2. Click your name at the top right, then **Mine API-nøkler** (My API
       keys).
    3. Click **Generer ny** (Generate new) for a key that covers the free
       models, then click the model you want.
    4. Copy three things: the **Nøkkel** (key), the **Base URL**
       (`https://gpt.uio.no/api/v1`) and the **Modell (navn)** (model name,
       for example `moonshotai/Kimi-K2.6`).

    GPT UiO doesn't appear as its own provider in Prism. You add it as an
    **OpenAI-API-compatible** provider in step 2, as described in the note
    there.

    !!! note "UiO's rules apply"
        Your GPT UiO key is personal. Don't share it with anyone, and follow
        [UiO's guidelines for using AI](https://www.uio.no/tjenester/ki/retningslinjer/index.html).
        The free models have a monthly quota per model, and it resets on
        the 1st of each month. Claude models through GPT UiO cost money and
        need separate approval, so use the free models with Prism.

!!! warning "Keep your key secret"
    Anyone with your key can spend your credit. Paste it only into Prism's
    settings. Don't put it in chat messages, emails or files you share. If
    it leaks, delete it at your provider and create a new one.

## 2. Add the key to Prism

1. In Prism, find your email at the **bottom of the left sidebar** and click
   **Settings** under it. Prism's settings open in a new tab, on the
   **Model Provider** page.
2. Find your provider in the list.
    - If it's under **Install model providers**, click **Install** on it first
      and wait until it moves up into your list.
3. On your provider, click **Add API Key** (or **Setup**).
4. Paste your key and click **Save**.

??? note "Using GPT UiO? Add it as an OpenAI-API-compatible model"
    1. Under **Install model providers**, install **OpenAI-API-compatible**.
    2. On it, click **Add Model** and fill in:
        - **Model Name:** the model name you copied, exactly, for example
          `moonshotai/Kimi-K2.6`.
        - **API Key:** your GPT UiO key.
        - **API endpoint URL:** `https://gpt.uio.no/api/v1`
        - **Model context size:** `128000`
        - **Function calling:** **Tool Call**. Prism can't do its research
          without this.
    3. Click **Save**. Add more models the same way, each with its own
       name.

The provider now shows as configured. If Prism says the key is wrong, see
[Invalid API key](#invalid-api-key-or-authentication-failed).

<!-- TODO(screenshot): Model Provider page with the OpenRouter card and its
"Add API Key" button. -->

## 3. Choose your default model

Prism uses your **default model** unless you pick another one for a question.

1. On the same **Model Provider** page, click **Default Models** at the top
   right.
2. Under **System Reasoning Model**, choose a model. See
   [Which model should I pick?](#which-model-should-i-pick) below.
3. Click **Save**.

Go back to the Prism tab and **reload the page**. The **Answering with** menus
at the top now list your models. You're ready to
[ask your first question](getting-started.md#3-ask-your-first-question).

!!! tip "Trying a different model for one question"
    Pick another model in the **Answering with** menus at the top of Prism
    before you click **Ask**. Your default stays as it is.

## Which model should I pick?

Prism's research is demanding: the model reads long RFC passages and many
mail messages, and it decides by itself which tools to use next. So:

- **It must support tool use** (also called *function calling*). Models
  without it can't run Prism's research tools, and the question will fail or
  give a shallow answer.
- **A large context window helps.** 128K tokens or more is a good target.
- **Stronger models give better answers.** Prism checks its own answers
  against the sources, and a capable model makes fewer mistakes to fix.

Good choices are the recent general-purpose models from Anthropic (Claude),
OpenAI (GPT) or Google (Gemini). Very small or very cheap models often miss
details or stop early. On OpenRouter, each model's page lists its context
size, its price, and whether it supports tools.

**What does it cost?** It depends on the model and the question. A research
question makes many model calls, so it costs more than a single chat
message. Ask a few questions, then check the usage page at your provider to
see what a typical question costs you. Most providers also let you set a
monthly spending limit.

## When it doesn't work

### "Prism needs your own model to run this"

Prism couldn't find a model of yours to use. Either no key is added yet, or
no default model is chosen. Do [step 2](#2-add-the-key-to-prism) and
[step 3](#3-choose-your-default-model), then reload Prism.

### Invalid API key or authentication failed

The key was copied incompletely, has extra spaces, or was deleted at the
provider. Create a new key at your provider, then in Prism's
**Model Provider** settings remove the old key and add the new one.

### Insufficient credit, quota exceeded or payment required

Your account at the provider is out of credit, or has reached its spending
limit. Add credit at the provider. The key itself stays the same.

### The model list in Prism is empty

Reload the Prism page after saving your key and default model. If it's still
empty, check that the provider shows as configured in **Model Provider**.

### The answer stops early, or says it couldn't use its tools

The model probably doesn't support tool use, or its context window is too
small for the question. Pick a stronger model (see
[Which model should I pick?](#which-model-should-i-pick)) and ask again.

Still stuck? See [Troubleshooting and FAQ](troubleshooting.md).
