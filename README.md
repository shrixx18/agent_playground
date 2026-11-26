# To-md — a Deep Agent in a Throwaway Docker Sandbox

A small client–server pipeline for testing a **LangChain deep agent** (`deepagents` with Gemini) running inside a
**Docker sandbox that exists for exactly one job**. The only UI is a VS Code extension.

- **Step 1: To-md.** Right-click a PDF. A sandbox starts, a deep agent converts the PDF into clean Markdown, the
  result is saved next to the PDF, and the sandbox is destroyed.
- **Step 2: Modify-md.** Right-click the Markdown file and type an instruction. A *new* sandbox starts, a deep agent
  applies the instruction, the result is saved as a new version, and the sandbox is destroyed.

---

## 1. Architecture

The system has three parts, each with one job:

| Layer | Runs where | Responsibility | Never does |
|---|---|---|---|
| **Client**: VS Code extension (TypeScript) | Your VS Code | Context-menu commands, instruction input, live log of agent activity, saving result files | Hold secrets, talk to Docker, call the LLM |
| **Server**: FastAPI (Python) | Host machine, `localhost:8000` | Holds the Gemini API key, creates/destroys one container per job, copies files in/out, relays events, enforces timeout | Run the agent itself |
| **Sandbox**: Docker container (Python) | Docker Desktop, one per job | Runs the deep agent: PDF extraction tool, file tools, planning, sub-agents | See the host filesystem, outlive its job |

### Component diagram

```mermaid
flowchart LR
    subgraph Client["VS Code (client)"]
        U([User]) -- right-click --> EXT["To-md extension<br/>extension.ts"]
        EXT -- writes --> FILES[("foo.md / foo.v2.md<br/>next to source")]
        EXT -- appends --> OUT["Output channel<br/>'To-md Sandbox'"]
    end

    subgraph Host["Host machine"]
        API["FastAPI server<br/>app.py"]
        MGR["SandboxManager<br/>sandbox.py"]
        ENV[(".env<br/>GEMINI_API_KEY")]
        API --> MGR
        ENV -.-> MGR
    end

    subgraph Docker["Docker Desktop"]
        subgraph C["Container tomd-JOBID (one per job)"]
            RUN["runner.py"]
            AG["Deep agent<br/>(deepagents)"]
            SUB["Sub-agent(s)<br/>via task tool"]
            WS[("/workspace<br/>input · raw.md · output.md")]
            RUN --> AG
            AG --> SUB
            AG <--> WS
            SUB <--> WS
        end
    end

    GEM[["Gemini API"]]

    EXT -- "HTTP POST multipart" --> API
    API -- "SSE event stream" --> EXT
    MGR -- "create · put_archive · start<br/>get_archive · remove(force)" --> C
    RUN -- "JSON lines on stdout" --> MGR
    AG -- "LLM calls" --> GEM
```

### Job lifecycle (sequence diagram)

The flow is the same for both steps; only the input files and the agent's prompt differ.

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant Ext as VS Code extension
    participant Srv as FastAPI server
    participant Dk as Docker
    participant Box as Sandbox container
    participant LLM as Gemini

    User->>Ext: Right-click foo.pdf → "To-md"<br/>(or foo.md → "Modify-md" + instruction)
    Ext->>Srv: POST /jobs/convert (pdf)  |  /jobs/modify (md + instruction)
    Srv->>Dk: containers.create(limits, non-root, API key as env)
    Srv-->>Ext: SSE lifecycle: created
    Srv->>Box: put_archive → /workspace/input.pdf (or input.md + instruction.txt)
    Srv->>Dk: start
    Srv-->>Ext: SSE lifecycle: started

    loop Deep agent works
        Box->>LLM: model call (plan / decide next tool)
        LLM-->>Box: tool calls
        Box->>Box: extract_pdf_markdown · read_file · grep · write_file · task (sub-agent)
        Box-->>Srv: JSON line event (todo / tool_call / tool_result / message)
        Srv-->>Ext: SSE event → shown in Output channel
    end

    Box-->>Srv: exit 0 (done)
    Srv->>Box: get_archive /workspace/output.md
    Srv-->>Ext: SSE result {markdown}
    Srv->>Dk: container.remove(force=True)
    Srv-->>Ext: SSE lifecycle: killed
    Ext->>User: Save foo.md (or foo.v2.md) next to source and open it
```

If anything goes wrong (agent error, timeout, or the user cancelling or closing the connection), the server's
`finally` block still force-removes the container, so no sandbox outlives its job.

### What the deep agent does inside the sandbox

```mermaid
flowchart TD
    S([start]) --> M{mode}
    M -- convert --> X["extract_pdf_markdown<br/>/input.pdf → /raw.md"]
    X --> R["read /raw.md in chunks"]
    R --> W["write cleaned /output.md<br/>title · TOC · headings · tables · glyph fixes"]
    W --> V{"verify: grep headings<br/>raw.md vs output.md"}
    V -- missing heading --> F["edit_file /output.md"] --> V
    V -- ok --> D
    M -- modify --> I["read /instruction.txt + /input.md"]
    I --> A["apply instruction only"] --> W2["write /output.md"] --> D
    D{"/output.md exists?"}
    D -- yes --> OK([exit 0])
    D -- "no (model stopped early)" --> N["supervisor nudge<br/>max 2"] --> D
```

### Sandbox security model

| Control | How |
|---|---|
| Filesystem jail | `FilesystemBackend(root_dir="/workspace", virtual_mode=True)`: the agent's `/` is the workspace and `../` is rejected |
| No shell | The agent only gets file tools and the PDF tool; it has no command execution |
| No host access | No volume mounts; files move in and out through tar archives (`put_archive` / `get_archive`) |
| Least privilege | Non-root `agent` user, `cap_drop=ALL`, `no-new-privileges` |
| Resource limits | 1 GB RAM, 1 CPU, 256 processes, job timeout (`JOB_TIMEOUT_S`, default 600 s) |
| Ephemeral | One container per job, always `remove(force=True)`; leftover containers are cleaned up when the server starts |
| Network | Default bridge: outbound access is needed to reach the Gemini API |

### Event protocol (sandbox → server → client)

The sandbox prints one JSON object per line. The server forwards each one as a Server-Sent Event and adds its own
`lifecycle`, `result` and `error` events.

| `type` | Emitted by | Meaning |
|---|---|---|
| `lifecycle` | server | `created` / `started` / `killed` |
| `agent` | sandbox | Agent started (mode, model) |
| `todo` | sandbox | Agent's current plan (todo list) |
| `tool_call` / `tool_result` | sandbox | A tool the agent called and what it returned |
| `message` | sandbox | Text the agent said |
| `nudge` | sandbox | Supervisor asked the agent to finish writing `/output.md` |
| `done` | sandbox | Agent finished; output size |
| `result` | server | Final Markdown content + elapsed seconds |
| `error` | both | Something failed (job ends) |
| `log` | server | Non-JSON stdout from the container (e.g. library warnings) |

Events from sub-agents carry `"agent": "subagent"` and appear as `↳ sub-agent …` in the Output channel.

---

## 2. Files

```
agent_playground/
├── .env.example            # template for .env (API key, model, image, timeout)
├── .vscode/
│   ├── launch.json         # F5 config: launches VS Code with the extension loaded
│   └── tasks.json          # pre-launch task: compiles the extension
├── extension/              # CLIENT — VS Code extension
│   ├── package.json        # extension manifest: commands, right-click menus, tomd.serverUrl setting
│   ├── tsconfig.json       # TypeScript build config (src → out)
│   └── src/
│       ├── extension.ts    # commands To-md / Modify-md, progress UI, Output channel, saves foo.md / foo.vN.md
│       └── api.ts          # HTTP client: posts the multipart job and parses the SSE event stream
├── server/                 # SERVER — FastAPI on the host
│   ├── app.py              # routes: POST /jobs/convert, POST /jobs/modify, GET /health; loads .env
│   ├── sandbox.py          # SandboxManager: create → copy in → start → stream logs → copy out → force-remove
│   └── requirements.txt    # fastapi, uvicorn, python-multipart, docker, python-dotenv
└── sandbox/                # SANDBOX — Docker image that runs the deep agent
    ├── Dockerfile          # python:3.12-slim, non-root 'agent' user, /workspace, entrypoint runner.py
    ├── runner.py           # builds the deep agent (Gemini + FilesystemBackend), streams events, nudges if needed
    ├── tools.py            # extract_pdf_markdown tool (pymupdf4llm) → /raw.md
    ├── prompts.py          # system prompts: CONVERT (cleanup rules + heading check), MODIFY (apply instruction only)
    └── requirements.txt    # deepagents, langchain-google-genai, pymupdf4llm
```

---

## 3. How to use

### Prerequisites
- **Docker Desktop**, running
- **Python 3.11+** (the repo's `.venv` is used below)
- **Node.js 18+** and **VS Code 1.90+**
- A **Gemini API key** from [Google AI Studio](https://aistudio.google.com/apikey)

### One-time setup

```powershell
# 1. API key: create .env in the repo root (copy .env.example)
#    GEMINI_API_KEY=your-key
#    GEMINI_MODEL=gemini-2.5-flash        # optional

# 2. Build the sandbox image (rebuild after changing anything in sandbox/)
docker build -t tomd-sandbox sandbox/

# 3. Install server dependencies
.venv\Scripts\python -m pip install -r server/requirements.txt

# 4. Install and compile the extension
cd extension; npm install; npm run compile; cd ..
```

### Run it

1. **Start the server** (keep this terminal open):
   ```powershell
   cd server
   ..\.venv\Scripts\python -m uvicorn app:app --port 8000
   ```
   Check it: `curl localhost:8000/health` should return `{"docker": true, "image": "tomd-sandbox"}`.

2. **Launch the extension**: open this folder in VS Code and press **F5** ("Run To-md extension").
   A second VS Code window opens with the extension loaded.

3. **Step 1, PDF → Markdown**: in the new window, right-click a `.pdf` in the Explorer and choose **To-md**.
   - A progress notification shows the current stage; click **Cancel** to abort (the sandbox is killed).
   - The **To-md Sandbox** Output panel streams the agent's plan, tool calls and sandbox lifecycle.
   - When it's done, `foo.md` is saved next to `foo.pdf` and opened.

4. **Step 2, modify the Markdown**: right-click the `.md` file (in the Explorer or on its editor tab) and choose
   **Modify-md**, then type an instruction, e.g. *"Turn the qualifications lists into a table"*.
   - The result is saved as `foo.v2.md`; running it again on `foo.v2.md` gives `foo.v3.md`, and so on.
     Files are never overwritten.
   - Unsaved edits to the `.md` are saved first, so the agent sees what you see.

### Use without VS Code (curl)

```bash
curl -N -F "file=@notes.pdf" localhost:8000/jobs/convert
curl -N -F "file=@notes.md" -F "instruction=Translate headings to Hindi" localhost:8000/jobs/modify
docker ps -a --filter label=tomd.job        # always empty once a job ends
```

### Configuration

| Setting | Where | Default | Purpose |
|---|---|---|---|
| `GEMINI_API_KEY` (or `GOOGLE_API_KEY`) | `.env` | — | Gemini key, injected into each sandbox |
| `GEMINI_MODEL` | `.env` | `gemini-2.5-flash` | Model the agent uses |
| `SANDBOX_IMAGE` | `.env` | `tomd-sandbox` | Docker image to run |
| `JOB_TIMEOUT_S` | `.env` | `600` | Hard limit per job |
| `tomd.serverUrl` | VS Code settings | `http://localhost:8000` | Where the extension sends jobs |

### Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `cannot reach server at http://localhost:8000` | The server isn't running; start it (step 1 of "Run it") |
| `429 RESOURCE_EXHAUSTED` | Gemini free tier allows about **20 requests/day per model**, and one job makes 5–15 calls. Set another `GEMINI_MODEL` (e.g. `gemini-3.5-flash-lite`; quotas are per model) or enable billing |
| `503 UNAVAILABLE … high demand` | Temporary; retried 6× automatically. If it persists, switch model |
| `404 NOT_FOUND` for a model | Your key can't use that model; pick one from the Gemini models list |
| `/health` shows `docker: false` | Start Docker Desktop, or build the image (`docker build -t tomd-sandbox sandbox/`) |
| Changes in `sandbox/` have no effect | Rebuild the image; the server always uses the latest built `tomd-sandbox` |
