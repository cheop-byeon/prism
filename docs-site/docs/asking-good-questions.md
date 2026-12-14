# Asking good questions

Prism is built for questions about **IETF standards and how they were
decided**. It reads the specs and the discussion behind them, then answers
with citations.

## What Prism is good at

- **Why a spec says something.** *"Why did LEDBAT choose a 100 ms target
  delay?"* Prism looks through drafts, mailing-list threads and meeting
  minutes for the discussion that led to the decision.
- **What a spec requires.** *"What is the minimum BGP hold time?"* Prism finds
  the exact passage and its requirement level (MUST, SHOULD, MAY).
- **Whether an RFC is still current.** *"Is RFC 5246 still current?"* Prism
  checks whether it has been obsoleted or updated, and by what.
- **How a draft changed.** *"What changed between draft-ietf-quic-transport-27
  and -29?"* Prism compares the versions.

It's less useful for general networking tutorials or questions with no IETF
document behind them.

## Tips

- **Name the spec if you know it.** "In RFC 9293, …" or "In the QUIC
  transport draft, …" points Prism straight at the right documents. If you
  don't know, leave it out: Prism finds the relevant documents itself.
- **Ask one thing at a time.** Two separate questions give two focused
  answers. One combined question often gives a shallow answer to both.
- **Ask "why", not only "what".** The discussion behind a decision is where
  Prism saves you the most time.
- **Check the citations.** Every claim links to its source. Click the number
  to read the passage yourself.
- **Push back.** If something looks wrong, say so in a follow-up, for example
  *"That contradicts section 4.2, check again."* Prism looks again rather
  than defending its first answer.

<!-- TODO(jie): add 3-5 real example questions that worked well for students,
with a one-line note on what made each a good question. -->
