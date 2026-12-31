# AI agents that run on your computer

Orkestrator can work with an AI model that runs on your own computer, or on a server of your organization, instead of
a cloud service. This guide says how to set it up and what to expect. It assumes that you already have a project:
if not, start with `QUICKSTART-EN.md`. This guide also exists in Italian: `AGENTI-LOCALI-IT.md`.

You need three things:

1. a **model server**, for example Ollama or LM Studio, which runs the model;
2. a **development program** that uses the model, edits files and runs commands. A model server alone cannot do this;
3. the settings of the two agents in `project.json`.

<!-- section: models -->
## 1. Which model and which hardware

| Model size | Good for |
|---|---|
| Small, 7–14 billion parameters | Only small, well-defined tasks: few files, a clear request, tests that already exist |
| About 30 billion parameters or more | Serious use |

- For a model of about 30 billion parameters you need a GPU with 24 GB of memory or more, or an internal server
  compatible with the OpenAI interface.
- A model that does not fit in the GPU memory may still run, but much more slowly.
- Set a large context on the model server. The instructions, the files and the test results must fit in it. If the
  context is too small, the model can lose part of the request without an error.
- Larger is not a guarantee: try your model on a small task before you give it real work.

<!-- section: reviewer -->
## 2. Use a strong model as reviewer

We recommend a strong model as reviewer, even when the author is local. The reviewer is the one that must notice the
mistakes of the author, and a small model often approves work that is wrong.

If the strong reviewer is a cloud service, the code it reviews **leaves your computer**: see section 5. If that is not
acceptable, use the strongest local model you can run, write good tests, and read the changes yourself.

<!-- section: example -->
## 3. The example

`examples/local-agents/project.json` is a complete example with two local agents:

| Agent | Adapter | Role | Program |
|---|---|---|---|
| `local-goose` | `command` | Author | Goose, a development program, with a model in Ollama |
| `local-codex` | `codex` | Reviewer | Codex CLI with `--oss`, with a model in Ollama |

1. Install the model server and the two programs, and download the two models.
2. Copy `agents`, `roles` and `env` from the example into the `project.json` of your project. Do not copy the
   repository: its address is not real.
3. Write the names of your models in `model`. The ones in the example are only a starting point: the reviewer has
   about 20 billion parameters, so use a stronger one if you can.
4. Try each program by hand, outside Orkestrator, with a short request. Options change between versions: compare the
   commands with `codex exec --help` and `goose run --help`.
5. Give the project one small task and check the result before you go on.

With LM Studio, write `lmstudio` in place of `ollama` after `--local-provider`.

To use another program with the `command` adapter, it must:

- receive the request on standard input (or from a file: use `"input": "file"` and `{prompt_file}` in the command);
- edit the files in the current folder without asking questions;
- end with the final reply that the request asks for.

Keep these parts of the `local-codex` agent:

- `--oss` in **every** command, also in `recover_code` and `recover_review`. These two ask again for a reply that could
  not be read. Without them Orkestrator uses a standard Codex command, without `--oss`, which can go to the cloud.
- `"sessions_dir": ""`. Otherwise the limits of a Codex cloud subscription on the same computer also stop the local agent.

The project wizard does not offer local agents, and the Planner cannot use a local reviewer to draft a plan.

<!-- section: limits -->
## 4. Time and rules

- A local agent has **no usage quota**, so Orkestrator never waits for a usage limit to reset. If the model server
  is off or busy, it can still wait and try again.
- It has a **time limit** for each session, like every other agent: `timeout_seconds`, 3600 seconds in the example.
  At the limit the session is stopped. If your model is slow, give it smaller tasks first, then more time.
- The two models may not fit in the GPU memory together. The server then loads one at a time, which takes longer.
- The **rules are the same**: no agent approves its own work, each task changes only its allowed files, and the
  checks of the project must pass.
- The `command` adapter does not isolate the program: it can do on your computer what your user can do. Orkestrator
  checks the files of the task afterwards.

<!-- section: privacy -->
## 5. Does the code stay on this computer?

**Only if every configured agent and the model server run on this computer.** One local agent is not enough.

- **If you also use a cloud agent, the code is not private to this computer.** This applies to any role: author,
  reviewer, second reviewer or fallback. A cloud agent receives the code of the tasks it works on, including code
  written by a local agent.
- If the model server is on another computer, the code goes to that computer.
- Some model servers also offer models that run in the cloud. Check that the model you chose is really downloaded.
- The variables `OLLAMA_HOST` and `CODEX_OSS_BASE_URL` can send the requests to another computer. Check them.
- The agent's own tools, such as web search or external connections, can send data out. So can the program's
  usage statistics: check its settings.
- Orkestrator sends the work to the Git repository of the project. If that is on GitHub, the code goes there.

Orkestrator does not check any of this for you.

<!-- section: logs -->
## 6. Logs

The logs stay on this computer, in the `logs` folder of the project's instance. They can contain the requests, the
replies and parts of the code. Development programs and model servers can keep logs of their own. Read the logs
before you send them to someone, and remember them when you delete a project.

<!-- section: network -->
## 7. Who can reach the model server

The model server must listen **only on this computer** (`127.0.0.1`) **or on a trusted network**.

- Many model servers do not ask for a password. Anyone who can reach the server can use it.
- Do not set the address to `0.0.0.0` unless you need it: it opens the server to every network the computer is on.
- For an internal server, limit access with a firewall or a VPN, and use an encrypted connection.
- Never open its port to the Internet.
