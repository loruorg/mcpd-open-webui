# mcpd for Open WebUI

This filter function records each chat turn of [Open WebUI](https://github.com/open-webui/open-webui) in
[mcpd](https://mcpd.sh): the question, every model call with its prompt, answer, tokens and time, the tool calls, and
the texts that were looked up.

![A recorded chat turn in mcpd: three model calls, with the tool calls get_order and get_tracking between them, on a time line](https://raw.githubusercontent.com/loruorg/mcpd-open-webui/main/store/run.png)

mcpd is open source. It runs on your own server as one binary, or [hosted](https://mcpd.sh/app).

## Install

You need Open WebUI 0.11.3 or later, and an admin account on it.

1. Start mcpd where Open WebUI can reach it, or take the endpoint and an ingest key from the hosted app:

   ```sh
   docker run -d -p 4317:4317 -v mcpd:/data ghcr.io/loruorg/mcpd
   ```

2. In Open WebUI, open Settings > Functions, click + and choose Import from URL:

   ```
   https://github.com/loruorg/mcpd-open-webui/blob/main/functions/mcpd.py
   ```

   Read the code and save it.

3. Click the gear on its row and set the endpoint. Open WebUI often runs in a container, where `localhost` is the
   container itself. With Docker Desktop, mcpd on the same machine is `http://host.docker.internal:4317`.
4. Turn the function on. In its ⋯ menu, turn on Global to record every model, or pick it in the Filters row of single
   models under Workspace > Models.

5. In Settings > Models, open Model Defaults and turn on Usage. Without it, Open WebUI does not ask providers for token
   counts, and most send none.

There are no packages to install.

For thumbs up and thumbs down, import a second function in the same way and turn it on. It uses the settings of the
first one:

```
https://github.com/loruorg/mcpd-open-webui/blob/main/functions/mcpd_feedback.py
```

## Settings

| Setting                    | Variable        | Default                 |
| -------------------------- | --------------- | ----------------------- |
| Endpoint                   | `MCPD_ENDPOINT` | `http://localhost:4317` |
| Ingest key                 | `MCPD_API_KEY`  | none                    |
| Project                    | `MCPD_PROJECT`  | `default`               |
| Record prompts and answers |                 | on                      |

The variables belong in the environment of Open WebUI. A setting wins over its variable.

`priority` puts the function after filters with a lower number, so it records what the model really gets.

## What it records

One answer is one trace.

- The turn: the question, the answer, the model as its users see it, and how it ended.
- Each model call: the base model, the whole prompt, the answer with its reasoning, stop reason, time to the first token,
  and tokens with the cached and the reasoning tokens. mcpd works out the cost from its price book.
- Each tool call: input, output and error.
- What Open WebUI looked up before the first call, with the texts and their scores, when Preload files is on. When it is
  off, which is the default, the model reads files with tools, and those are tool calls.
- A stopped answer is cancelled and keeps the text that was there. A refused call has the error.
- With the second function, the thumbs with their reason and comment.

Answers of one chat share a thread, so mcpd shows them as a conversation. Calls through Open WebUI's API are recorded too.

Some limits:

- Open WebUI has no hook for a tool. All tools of one model call get the time between that call and the next one.
- Tokens are what the provider reports, see step 5.
- Titles, tags and follow-up questions do not pass through filters, so they are not recorded.
- A prompt over 256,000 characters loses its oldest messages, and a single text is cut at 64,000.

## Privacy

Data goes to your mcpd endpoint and nowhere else. The functions have no telemetry.

- The user is Open WebUI's id. mcpd stores a keyed hash of it. The name and the email address are not sent.
- Temporary chats are not recorded.
- Images are left out.
- With "Record prompts and answers" off, prompts, answers, tool data, sources and error texts stay on your server. Times,
  tokens, models and tool names are recorded.

With it on, chats are stored as people wrote them. Tell your users.

## When mcpd is down

No chat waits for mcpd. The log of Open WebUI gets one line that names the problem. The newest spans wait in memory, up
to 16 MB, and go out when mcpd answers again.

## Open WebUI's own OpenTelemetry export

Open WebUI can send OpenTelemetry about its web server and database. [The guide](https://mcpd.sh/integrations/open-webui)
says what that gives and what this function adds.

## Development

You need [uv](https://docs.astral.sh/uv/).

```sh
uv venv && uv pip install -r test/requirements.txt
uv run --no-project ruff check .
uv run --no-project pytest
```

The tests in `test/e2e` start the real Open WebUI in Docker, with a stub model. They need Linux and an mcpd without keys:

```sh
MCPD_TEST_ENDPOINT=http://localhost:4317 uv run --no-project pytest -c test/e2e/pytest.ini test/e2e
```

[CONTRIBUTING.md](CONTRIBUTING.md) has the rest. Questions go to the
[issues](https://github.com/loruorg/mcpd-open-webui/issues) or hi@mcpd.sh.

## Star History

<a href="https://gitdebt.com/loruorg/mcpd-open-webui?ref=readme">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://api.gitdebt.com/api/repos/loruorg/mcpd-open-webui/chart.svg?theme=dark&animate=1" />
    <img alt="Cumulative GitHub stars for loruorg/mcpd-open-webui over time" src="https://api.gitdebt.com/api/repos/loruorg/mcpd-open-webui/chart.svg?theme=light&animate=1" />
  </picture>
</a>

## Contributors

<a href="https://gitdebt.com/loruorg/mcpd-open-webui?ref=readme">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="https://api.gitdebt.com/api/repos/loruorg/mcpd-open-webui/stats/contributors.svg?theme=dark&animate=1" />
    <img alt="Everyone who has landed commits in loruorg/mcpd-open-webui, ranked by commit count" src="https://api.gitdebt.com/api/repos/loruorg/mcpd-open-webui/stats/contributors.svg?theme=light&animate=1" />
  </picture>
</a>

## Licence

[Apache-2.0](LICENSE)
