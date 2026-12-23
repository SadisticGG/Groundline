# Changelog

## 0.1.0

The first release.

- **Answers** from Markdown, text and PDF documents, with citations that are checked, and an honest
  refusal when the documents do not support an answer. English and Russian, also across the two.
- **Measured quality**: 85 questions and 24 conversations, held-out ones included. CI replays the
  recorded model calls and fails when quality drops.
- **Actions** over MCP: order lookup and tickets; refunds that a person approves and that are paid
  exactly once.
- **Channels**: a chat widget for websites, a Telegram bot, HTTP.
- **Operator console**: live conversations, takeover in the middle of a reply, personal accounts and
  roles, a log of every decision.
- **Operation**: rate limits, a daily ceiling, deletion of old messages, Prometheus metrics with
  alerts and a Grafana dashboard, OpenTelemetry traces, a setup for a public server with HTTPS.
