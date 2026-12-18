# Getting started

This takes about five minutes. You need an email address and an API key for an
AI model. If you don't have a key yet, [Set up your model](set-up-your-model.md)
shows where to get one.

## 1. Create your account

1. Go to **[prism.uiocloud.no](https://prism.uiocloud.no)**.
2. Under the sign-in form, click **Create an account**.
3. Enter your email and click **Send verification code**.
4. Enter the code from the email and click **Verify code**.
5. Choose a password and click **Create account**.

You're now signed in, on Prism's main page.

<!-- TODO(screenshot): the login page with "Create an account" highlighted. -->

## 2. Connect your model

Prism doesn't come with an AI model of its own. It writes answers with **your**
model, using **your** API key. That means you pay your model provider directly. What
a question costs depends on the model you pick. Nobody else's key is ever used for your
questions, and nobody can use yours.

Follow **[Set up your model](set-up-your-model.md)**, then come back here.

## 3. Ask your first question

1. In Prism, check the **Answering with** menus at the top. They should show
   the model you just set up. If they say *(default model)*, your default model
   is used. If you didn't choose a default, pick your provider and model there.
2. Type a question in the box, for example:

    ```text
    Why was INIT_CWND set to 4?
    ```

3. Click **Ask**.

Prism shows what it's doing while it works: which RFCs, drafts and mail threads
it's reading. A thorough answer can take a few minutes. Every claim in
the answer has a numbered citation. Click a number to see the source.

<!-- TODO(screenshot): a finished answer with citations. -->

## 4. Keep going

- **Ask a follow-up** in the box under the answer, or challenge a claim. Prism
  looks again rather than just defending its first answer.
- Your investigations are saved under **Recent investigations** in the left
  sidebar.
- Read [Asking good questions](asking-good-questions.md) to get more out of
  Prism.
