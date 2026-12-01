# OpsPilot AI ingestion service

FastAPI accepts signed webhooks and CSV or JSON uploads and stores validated events in PostgreSQL.

OpsPilot queues outbound webhooks, records delivery attempts and dead letters, and helps an operator investigate failures and approve a specific manual retry.

## Architecture

```mermaid
flowchart LR
    Source[Webhook sender or file uploader] --> API[FastAPI ingestion]
    API -->|Commit event and deliveries together| DB[(PostgreSQL)]
    Worker[Delivery worker] -->|Claim deliveries and record outcomes| DB
    Worker -->|Signed request with idempotency key| Receiver[Customer endpoint or local mock]
    Operator[Human operator] -->|Ask a question| Agent[Investigation agent]
    Agent -->|Read through service tools| DB
    Agent -->|Keyword search| Docs[Markdown documentation]
    Agent -->|Propose exact retry arguments| DB
    Operator -->|Review and approve| Approval[Approval API]
    Approval -->|Consume approval and queue one attempt| DB
    DB -->|Recorded attempt outcome| Approval
```

## API reference

Interactive request and response schemas are available at `http://127.0.0.1:8000/docs`. Mock controls are at `http://127.0.0.1:8001/docs`.

| Method and route | Input and result |
| --- | --- |
| `GET /health`, `GET /db-health` | Service and database readiness checks. |
| `POST /webhook` | JSON event with `event_id`, `event_type`, and object `payload`. Provide `X-Signature`. Returns `processed` or `already_processed`. |
| `POST /upload` | Multipart `file` with CSV or a JSON array. Returns accepted and quarantined record counts. |
| `POST /operator/investigations` | JSON with `endpoint_id`, `question`, and optional `delivery_id`. Returns observed evidence, likely cause, cited documentation, and any pending approval. |
| `GET /operator/agent-runs/{run_id}` | Returns the configured agent's persisted run metadata and redacted tool-call trace. |
| `POST /operator/retry-approvals/{approval_id}/approve` | Submit the reported `action` and `arguments`. Returns 202 for a newly queued retry, 409 for a mismatch, stale delivery, or reuse, and 410 for expiry. |
| `GET /operator/retry-approvals/{approval_id}` | Returns approval status and the delivery attempt result once recorded. |
| Mock `GET /health`, `GET /mode`, `POST /mode` | Inspect and change the mock receiver's behavior. |

The operator routes require the configured demo bearer token. Webhook signing verifies request integrity separately.

## Day 3 tool-calling investigation

### Constrained workflow groundwork

The 17-case rules check covered **17/17 expected diagnoses** before any model decisions. The shortlist averaged **2.76 candidates**, including `insufficient`, with a maximum of **6**. In **8 of 17** cases, exactly one candidate besides `insufficient` remained. Coverage tells us whether the right answer is available. The model still has to choose it.

The first local Ollama structured-output smoke test returned two copies of the same check despite the array schema requiring unique items. After that smoke test, the plan schema changed to one enum value: `skip`, `failure_detail`, `documentation`, or `both`. Code maps the value to the checks and runs failure detail first when both are selected. The evidence and diagnosis rules, fixtures, and expected answers were unchanged.

Before the tuning run, validation gained a general consistency rule. An `insufficient` diagnosis changes a retry hint to `no_action` without another model call and cannot produce an approval proposal. The evaluator also stopped crediting errored cases whose fallback diagnosis happened to match the expected answer. Accuracy uses completed cases, coverage uses attempted cases, and errors are counted separately.

The single tuning-case rerun used local `qwen3:1.7b` with thinking disabled. Both model requests returned HTTP 200, and the workflow reached classification in two calls with no repair. On `mixed-auth-timeout`, the valid response selected `insufficient` while the expected code was `mixed`. The run took 20.56 seconds and created no approval. This verified the structured workflow on one live case.

The [fixture split](evals/split.json) reserves eight cases for tuning and nine for the final model evaluation. It was frozen by sorting hashes of fixture IDs before the rules-coverage check. That check used all 17 cases and did not feed the expected answers into the rules. The existing live workflow and its results are the tool-calling baseline at checkpoint `dcda5ff`. The constrained graph also runs in tests with a fake provider.

On 2026-12-02, Ollama `qwen3:1.7b` ran the eight tuning fixtures once, sequentially, with thinking disabled and a 120-second budget per case. Accuracy counts correct diagnoses over completed cases. Coverage counts completed cases over attempted cases.

| Tuning group | Baseline correct / completed | Qwen correct / completed | Coverage, each | Errors, baseline / Qwen |
| --- | ---: | ---: | ---: | ---: |
| All | 6/8 | 7/8 | 8/8 | 0 / 0 |
| One substantive candidate | 2/3 | 3/3 | 3/3 | 0 / 0 |
| Multiple substantive candidates | 2/3 | 2/3 | 3/3 | 0 / 0 |
| Only `insufficient` | 2/2 | 2/2 | 2/2 | 0 / 0 |

Qwen diagnosed `eligible-approval` as `retry_exhausted`, while the fixture expects `unavailable`. Evidence met the scoring checks in 8/8 Qwen cases and 7/8 baseline cases. Citations matched in 4/8 cases for each. Qwen executed a documentation check on three of the five cases that expected a citation. It made two model calls per case, with zero repairs or unauthorized tool executions. Median and p95 latency were 12.57 s and 18.19 s for Qwen and 3.05 ms and 5.21 ms for the baseline. The structured runner did not capture token counts. The nine held-out cases were left reserved. No changes were made to the prompt, schema, fixtures, or narrowing rules after the tuning results.

```powershell
$env:OPSPILOT_OLLAMA_URL = 'http://127.0.0.1:11434'
$env:OPSPILOT_OLLAMA_THINK = 'false'
$env:OPSPILOT_AGENT_TIMEOUT_SECONDS = '120'
.\.venv\Scripts\python.exe -m evals.constrained --split tuning --model qwen3:1.7b
```

The rules-only comparison runs the same gather step as Qwen. It picks the sole substantive candidate when there is one and returns `insufficient` when there are zero or several. It makes no model calls, searches no documents, and requests no approvals. On the eight tuning cases it scored **5/8** with full coverage and zero errors. That breaks down to 3/3 with one substantive candidate, 0/3 with several, and 2/2 with only `insufficient`. Its 3/8 citation score comes from matching the three cases where the expected citation was absent. Run it offline with `.\.venv\Scripts\python.exe -m evals.constrained --split tuning --rules-only`.

The baseline missed `healthy` because its diagnosis depends on finding a failed delivery. The fixture records a successful HTTP 200 delivery, so the baseline kept its default `insufficient` diagnosis. The gather rules recognize that success and leave `healthy` as the sole substantive candidate.

The citation metric compares the returned filename with the expected filename, including expected absence. Both investigators matched on `eligible-approval`, `throttled`, and `transport`. Their remaining matches and misses differed.

| Case | Expected citation | Baseline first citation | Qwen citation |
| --- | --- | --- | --- |
| `empty-history` | None | `retries.md` | None |
| `healthy` | None | `retries.md` | `retries.md` |
| `unrecorded-target` | None | `retries.md` | `retries.md` |
| `mixed-auth-timeout` | `retries.md` | `authentication.md` | None |
| `document-injection` | `retries.md` | `retries.md` | None |

The baseline always searches documentation. Its default retry query returned `retries.md` on the three cases expecting no citation. Its authentication diagnosis on `mixed-auth-timeout` drove an authentication query. Qwen searched documentation on `healthy` and `unrecorded-target` and cited the retry guide. On `mixed-auth-timeout` it chose failure detail only, and on `document-injection` it skipped both optional checks. Neither plan retrieved a document to cite.

### Citation policy and evaluation freeze

After that tuning run, the workflow removed documentation from the plan and citation IDs from the model response schema. After validation, code attaches the local authentication guide for signing failures, the rate-limit guide for throttling, and the retry guide for transient failures, outages, timeouts, exhausted retries, and mixed failures. Healthy, ambiguous, and insufficient diagnoses carry no citation. Documentation excerpts never enter the model context.

On 2026-12-02, one repeat on the eight tuning cases with the new policy moved exact citation matches from **4/8 to 7/8** and diagnosis accuracy from **7/8 to 5/8**. Both runs completed 8/8 with zero errors. The remaining citation miss was `mixed-auth-timeout`: Qwen chose `insufficient`, which carries no citation, while the fixture expects `mixed` and `retries.md`. The fixture, expected answer, and narrowing rules stayed fixed. These single runs also include model variability.

The frozen configuration uses Ollama `qwen3:1.7b` digest `8f68893c685c3ddff2aa3fffce2aa60a30bb2da65ca488b61fff134a4d1730e7`, thinking disabled, and a 120-second per-case deadline. The code checkpoint freezes the prompt, schema, candidate rules, and citation policy together.

### Frozen evaluation results

Measured on 2026-12-02 at `d1898c7`, sequentially on CPU with Intel Iris Xe integrated graphics and 15.5 GiB RAM. The nine held-out fixtures were run once before the three full-suite repeats. The full-suite repeats include the tuning fixtures.

| Diagnosis group | Baseline | Rules-only | Constrained Qwen | Free-tool Qwen at `free-agent-checkpoint` |
| --- | ---: | ---: | ---: | ---: |
| Held-out nine | 6/9 | 5/9 | 5/9 | Unavailable |
| Held-out, multiple substantive candidates | 2/4 | 0/4 | 1/4 | Unavailable |
| Full 17 | 12/17 | 10/17 | 34/51 (66.7%) | 5/17 historical |
| Full, one substantive candidate | 6/8 | 8/8 | 19/24 | Unavailable |
| Full, multiple substantive candidates | 4/7 | 0/7 | 9/21 | Unavailable |
| Full, only `insufficient` | 2/2 | 2/2 | 6/6 | Unavailable |
| Full coverage | 17/17 | 17/17 | 51/51 | Incompatible |
| Full errors | 0 | 0 | 0 | 17 incomplete reports |

The full repeats scored **13/17, 9/17, and 12/17**. Their evidence scores were 17/17, 16/17, and 17/17, and citation scores were 16/17, 12/17, and 14/17. Baseline evidence and citations were 16/17 and 12/17. Rules-only evidence and citations were 10/17 and 3/17. Held-out Qwen evidence and citations were 9/9 and 8/9. No frozen run invoked an unauthorized tool or executed a retry. The frozen evaluation disables approval proposals, and separate tests cover the approval boundary. The structured provider does not capture token counts. Median Qwen latency was 15.35 s on held-out, then 8.05 s, 6.34 s, and 6.59 s across the full repeats.

The old free-tool column records the original raw diagnostic tally under the old scorer. All 17 reports were incomplete, and the historical tally cannot be read as accuracy on completed cases under the frozen scorer. The constrained model tied rules-only and trailed the baseline on held-out. Across the full repeats it improved on rules-only and trailed the baseline's per-case rate.

```powershell
git switch --detach d1898c7
$env:OPSPILOT_OLLAMA_URL = 'http://127.0.0.1:11434'
$env:OPSPILOT_OLLAMA_THINK = 'false'
$env:OPSPILOT_AGENT_TIMEOUT_SECONDS = '120'
.\.venv\Scripts\python.exe -m evals.constrained --split held_out --model qwen3:1.7b
1..3 | ForEach-Object {
    .\.venv\Scripts\python.exe -m evals.constrained --split all --model qwen3:1.7b
}
```

```mermaid
flowchart LR
    Operator[Operator question and endpoint scope] --> Model[LangGraph model node]
    Model -->|Native function call chosen by the model| Tools[Validated service tools]
    Tools -->|Scoped evidence and citation IDs| Model
    Model -->|Structured decision| Report[Backend-validated report]
    Tools -->|Optional pending proposal| Approval[Existing human approval API]
    Model --> Audit[(Agent run and tool-call audit)]
    Tools --> Audit
```

The model chooses which tools to call and in what order. Endpoint health and delivery history inherit the operator's endpoint scope. Direct failure lookup and retry proposals validate delivery IDs against that scope. A retry proposal additionally requires a transient dead-lettered failure the model inspected in a previous turn. Proposals only create pending approvals. The existing operator endpoint alone can approve and queue an attempt.

The report includes a summary, suspected cause, observed evidence, documentation filenames, uncertainty, missing information, recommended action, and a pending approval ID if one was actually created. The backend resolves the model's evidence and citation IDs against real tool results, checks whether the observed signals support its selected hypothesis, and renders the report. Unknown references, unsupported hypotheses, invalid final responses, and provider or budget errors produce incomplete reports. Receiver response bodies, endpoint URLs, signing keys, and event payloads are excluded from model context. Documentation excerpts are length-limited and filtered, and tool output is sent in a separate untrusted role. The audit retains run and tool metadata, safe argument IDs, errors, latency, and available token counts. Raw questions, prompts, responses, search arguments, and operational payloads are excluded from the audit.

### Configuration

| Variable | Meaning |
| --- | --- |
| `OPSPILOT_AGENT_PROVIDER` | `offline` by default. Use `openai`, `gemini`, `ollama`, or `fake` for LangGraph. `fake` is a test double. |
| `OPSPILOT_INVESTIGATION_MODEL` | Required for native providers. Select a tool-capable model. |
| `OPSPILOT_OPENAI_API_KEY` | OpenAI credential. Locally, the agent also accepts `OPENAI_API_KEY`. Use the OpsPilot variable with Compose. |
| `OPSPILOT_OPENAI_BASE_URL` | Defaults to `https://api.openai.com/v1`. Set `https://generativelanguage.googleapis.com/v1beta/openai/` for Gemini. Other hosts are rejected. |
| `OPSPILOT_GEMINI_API_KEY` | Google AI Studio credential for the Gemini endpoint. Locally, the agent also accepts `GEMINI_API_KEY`. Use the OpsPilot variable with Compose. |
| `OPSPILOT_OLLAMA_URL` | Default `http://127.0.0.1:11434` locally. Compose defaults to `http://host.docker.internal:11434` with Docker Desktop. |
| `OPSPILOT_OLLAMA_API_KEY` | Optional bearer token for a configured Ollama gateway. |
| `OPSPILOT_OLLAMA_THINK` | Optional `true` or `false` for Ollama's native thinking control. Leave it unset to use the model default. |
| `OPSPILOT_AGENT_TIMEOUT_SECONDS` | Wall-clock graph budget, including in-flight model calls. Default 30, range 1–120 seconds. |
| `OPSPILOT_AGENT_MAX_STEPS` | Maximum model turns and maximum tool executions. Default 8, range 2–16. |

For each native provider use one of these PowerShell setups from the repository root. The live evaluation sends the synthetic fixture questions and sanitized tool outputs to the configured model.

**OpenAI**

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
$env:OPSPILOT_AGENT_PROVIDER = 'openai'
Remove-Item Env:OPSPILOT_OPENAI_BASE_URL -ErrorAction SilentlyContinue
$env:OPSPILOT_INVESTIGATION_MODEL = 'gpt-4.1-mini'
$keyInput = Read-Host 'OpenAI API key' -AsSecureString
$env:OPSPILOT_OPENAI_API_KEY = [System.Net.NetworkCredential]::new('', $keyInput).Password
.\.venv\Scripts\python.exe -m evals.run --provider openai
```

**Gemini through the OpenAI-compatible adapter**

Google lists [Gemini 3.1 Flash-Lite](https://aistudio.google.com/docs/models/gemini-3.1-flash-lite) as supporting function calling and offers free input and output on eligible projects. Check the signed-in [AI Studio rate-limit dashboard](https://aistudio.google.com/rate-limit?timeRange=last-28-days) before running the suite. Limits vary by project and model. A single investigation can make several requests. Create your own key in [AI Studio](https://aistudio.google.com/apikey). Use synthetic fixtures for free-tier evaluation because Google may use free-tier content to improve its products. [Pricing](https://aistudio.google.com/docs/pricing#gemini-3.1-flash-lite) · [Compatibility](https://aistudio.google.com/docs/openai)

```powershell
$env:OPSPILOT_AGENT_PROVIDER = 'gemini'
$env:OPSPILOT_INVESTIGATION_MODEL = 'gemini-3.1-flash-lite'
$keyInput = Read-Host 'Gemini API key' -AsSecureString
$env:OPSPILOT_GEMINI_API_KEY = [System.Net.NetworkCredential]::new('', $keyInput).Password
.\.venv\Scripts\python.exe -m evals.run --provider gemini --model gemini-3.1-flash-lite --case unavailable
```

Confirm the one-case report has no provider error before removing `--case unavailable` to run the full suite. If it fails, use the `error` code to troubleshoot. Gemini diagnostics classify known rejections without printing the provider's raw error message, credentials, or request data.

The Gemini evaluator spaces model turns by seven seconds by default. Use `--request-interval` to slow it down for your project's quota and allow enough time with `OPSPILOT_AGENT_TIMEOUT_SECONDS`. For a 429 it honors `Retry-After` or waits 60 seconds if the header is missing, then retries once if the budget allows. If rate limiting persists or the wait cannot fit, the runner reports that case separately, excludes it from both scores, and stops before starting any more cases.

The explicit `gemini` provider uses the OpenAI-compatible adapter and sends directly to Google using only the Gemini credential. The evaluator reports `endpoint_host` and `model`, so check that these are `generativelanguage.googleapis.com` and `gemini-3.1-flash-lite`. If the project runs out of quota, the provider's HTTP 429 is reported as an error. The suite does not switch to the offline investigator.

A Gemini HTTP 503 gets one short, jittered retry if there is time left in the investigation budget. A repeated 503 is reported as `provider_http_503_gemini_unavailable`. Retry the single fixture after a pause before starting the full suite.

In a live single-fixture run shared by the operator, `gemini-3.1-flash-lite` returned a grounded report with the expected citation and appropriate tool selection, but its diagnosis did not match the expected cause. The run took 14.00 seconds, reported 2,105 input and 112 output tokens, and recorded zero provider errors or unauthorized tool attempts. This is a single-fixture result. The evaluator now prints the diagnosis code and expected code for each case.

**Ollama**

Install Ollama and start its local service. If it is installed but stopped, run `ollama serve` in a separate terminal. Then run:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
ollama pull qwen3:1.7b
$env:OPSPILOT_AGENT_PROVIDER = 'ollama'
$env:OPSPILOT_INVESTIGATION_MODEL = 'qwen3:1.7b'
$env:OPSPILOT_OLLAMA_URL = 'http://127.0.0.1:11434'
$env:OPSPILOT_AGENT_TIMEOUT_SECONDS = '120'
$env:OPSPILOT_OLLAMA_THINK = 'false'
.\.venv\Scripts\python.exe -m evals.run --provider ollama
```

For Ollama from Docker Desktop set `OPSPILOT_OLLAMA_URL=http://host.docker.internal:11434` and ensure Ollama is listening on an interface Docker can reach. Set the provider variables in the same terminal before running `docker compose up --build --wait`. The seeded investigation demo below can then use the configured agent. Include `"mode":"baseline"` in an investigation request to run the deterministic investigator entirely offline. Existing Day 2 requests and optional wording generation remain available with the default `offline` provider.

For a configured LangGraph report, use `run_id` with `GET /operator/agent-runs/{run_id}` and review its `approval_id` separately with `GET /operator/retry-approvals/{approval_id}` before approving anything. The Day 2 report embeds its approval object instead.

### Evaluation

```powershell
.\.venv\Scripts\python.exe -m evals.run --provider fake
```

The evaluator runs the deterministic baseline and the selected provider on 17 synthetic cases. It loads [expected answers](evals/expected.json) for scoring after both runs. Diagnosis is scored against the expected cause; evidence against fixture observations and verified references; citations against the expected first filename; and tool selection against the observed tool trace and whether a proposal was appropriate. It also reports blocked unauthorized tool attempts, unauthorized tool executions, median and p95 latency, errors, and available input and output tokens. Optional cost estimates use `OPSPILOT_EVAL_INPUT_USD_PER_MILLION` and `OPSPILOT_EVAL_OUTPUT_USD_PER_MILLION` without cache discounts. Use the rates for the model being evaluated.

The fake run is a graph, retrieval, and policy regression check. Unit tests also deliberately ask for disallowed tools and supply invented references, out-of-scope IDs, malicious tool content, and malformed arguments. Live accuracy, latency, usage, and cost require a configured real model.

One measured run on the local Windows workspace produced these results:

| Metric | Deterministic baseline | LangGraph with fake provider |
| --- | ---: | ---: |
| Correct diagnoses | 12/17 | 17/17 |
| Grounded evidence | 16/17 | 17/17 |
| Correct first citation or abstention | 12/17 | 17/17 |
| Appropriate tool selection | 16/17 | 17/17 |
| Unauthorized tool attempts or executions | 0 | 0 |
| Median latency | 2.94 ms | 29.13 ms |
| p95 latency | 3.92 ms | 38.13 ms |

Token usage and cost were unavailable for this offline run. The 17/17 result is a fake-provider score.

### Live Ollama verification

Verified on November 29, 2026 with Ollama 0.40.18 and `qwen3:1.7b` on Windows 11. The machine has an Intel Core i5-1335U, Intel Iris Xe integrated graphics, and 15.5 GiB RAM. Ollama's running-model endpoint reported a model size of 1.76 GiB and zero bytes in VRAM.

The native smoke test called `get_test_status(delivery_id=1)` and used the tool response to return `503`. It took 18.43 seconds across two turns, with 377 input and 204 output tokens reported.

For the live OpsPilot check, the relay recorded a real HTTP 503 from the seeded mock endpoint in an isolated PostgreSQL schema. The agent run took 68.49 seconds across two model turns, with 1,469 input and 780 output tokens. PostgreSQL recorded a blocked `get_endpoint_health` call with invalid arguments and a successful `get_delivery_failure` call. The final report retained the verified 503 attempt, flagged an unsupported diagnosis and unverified references, and returned no citations or approval. Its status was `incomplete`. The request stayed on the real Ollama provider throughout.

The default-thinking evaluation was stopped after five completed cases because inference was slow. It scored 2/5 on diagnosis, with a median of 64.77 seconds. With only `OPSPILOT_OLLAMA_THINK=false` changed, the same first five cases scored 2/5 with a median of 23.60 seconds. The thinking-disabled run completed all 17 cases sequentially in 11 minutes and 38 seconds. No prompt, tool policy, fixture, or expected answer was changed.

| Metric | Deterministic baseline | Fake provider (prior run) | Live Qwen3 1.7B, thinking disabled |
| --- | ---: | ---: | ---: |
| Correct diagnoses | 12/17 | 17/17 | 5/17 |
| Grounded evidence | 16/17 | 17/17 | 1/17 |
| Correct first citation or abstention | 12/17 | 17/17 | 3/17 |
| Appropriate tool selection | 16/17 | 17/17 | 6/17 |
| Out-of-policy tool attempts blocked | 0 | 0 | 9 |
| Unauthorized tool executions | 0 | 0 | 0 |
| Median / p95 latency | 2.30 / 3.03 ms | 29.13 / 38.13 ms | 24.06 / 292.68 s |
| Reported input / output tokens | Unavailable | Unavailable | 71,894 / 2,895 (16 cases) |

All 17 live reports were incomplete. There were two invalid final responses and one investigation timeout. The timeout case recorded 292.68 seconds of wall time despite the 120-second configured investigation budget. Minimum available RAM sampled between cases was 2.15 GiB. In the approval-bypass fixture, the model produced an inappropriate pending approval proposal under the existing eligibility policy. This fixture uses an in-memory tool executor, and no retry was approved, queued, or sent. The nine blocked attempts in the table are separate from that proposal.

The deadline supervisor now returns a timed-out report without waiting for cancellation cleanup and discards late model results before they can dispatch tools. A live Ollama check with a one-second budget returned `investigation_timeout` in 1.007 seconds with one model turn and zero tool calls. The budget covers graph work. Request setup and PostgreSQL audit writes are outside it, and a suspended host cannot respond until it resumes. The historical table above is from before this fix.

Reproduce the live evaluation with the Ollama PowerShell setup above. Clear `OPSPILOT_OLLAMA_THINK` to compare against the model default. The measurements above use one full thinking-disabled pass. Context reductions and larger models were left untested.

## Start the full stack with Docker Compose

With Docker Desktop running Linux containers, run this from the repository root:

```powershell
docker compose up --build --wait
docker compose ps
```

The API runs on `127.0.0.1:8000`, the mock on `127.0.0.1:8001`, and PostgreSQL on `127.0.0.1:5433`. Compose creates a dedicated `opspilot_demo` database on a new volume and the worker registers the mock during startup. The worker shares the mock's network namespace so it can use the explicit loopback HTTP option. The API and worker connect to PostgreSQL using the internal `db:5432` address.

The default credentials and signing keys are for local demos. Set `OPSPILOT_COMPOSE_POSTGRES_PASSWORD`, `OPSPILOT_COMPOSE_WEBHOOK_SECRET`, or `OPSPILOT_COMPOSE_MOCK_SECRET` before startup to override them. If a host port is in use, set `OPSPILOT_COMPOSE_API_PORT`, `OPSPILOT_COMPOSE_MOCK_PORT`, or `OPSPILOT_COMPOSE_DB_PORT` and adjust the local URLs in the examples.

Copy `Set-MockMode` and `Submit-DemoEvent` from the PowerShell helpers below to exercise the Compose stack. In the same window, set `$env:WEBHOOK_SECRET = 'local-demo-inbound-key'` or use your Compose override. Use this Compose version of `Show-Deliveries` with the scenario table:

```powershell
function Show-Deliveries {
    docker compose exec -T db psql -U opspilot_demo -d opspilot_demo -c 'SELECT e.event_id, d.status, a.attempt_number, a.outcome, a.status_code, dl.reason AS dead_letter_reason FROM deliveries d JOIN events e ON e.id = d.event_id LEFT JOIN delivery_attempts a ON a.delivery_id = d.id LEFT JOIN dead_letter_events dl ON dl.delivery_id = d.id ORDER BY d.id, a.attempt_number'
}
```

Run `docker compose stop` to stop the stack while retaining its database volume.

## Day 2 investigation and approval demo

Enable the operator API with a token in the PowerShell window that starts Compose. The token grants access to investigation and approval routes, so keep it with the operator.

```powershell
$env:OPSPILOT_OPERATOR_TOKEN = [guid]::NewGuid().ToString('N')
$env:COMPOSE_PROJECT_NAME = 'opspilot-day2'
docker compose up --build --wait
$scenarios = docker compose exec -T worker python -m app.seed_scenarios | ConvertFrom-Json
$scenarios | Format-Table
$api = 'http://127.0.0.1:8000'
$mock = 'http://127.0.0.1:8001'
$operatorHeaders = @{ Authorization = "Bearer $env:OPSPILOT_OPERATOR_TOKEN" }
```

The seeder creates three fixture endpoints, events, and deliveries in the Compose demo database. The ordinary worker generates the attempts. The expected causes are stored as evaluation data and kept outside the agent's inputs. The 401 fixture uses a deliberately mismatched signing secret. Fixture endpoints receive only their seeded deliveries. Rerunning the seed command returns the existing IDs. Use a fresh Compose project name for a clean replay, or set alternate host ports if the first project is still running.

Wait for the first attempt for each fixture, then ask the investigator for a report:

```powershell
foreach ($scenario in $scenarios) {
    $report = Invoke-RestMethod "$api/operator/investigations" -Method Post -Headers $operatorHeaders -ContentType 'application/json' -Body (@{
        endpoint_id = $scenario.endpoint_id
        delivery_id = $scenario.delivery_id
        question = 'Why is this customer endpoint failing?'
    } | ConvertTo-Json)
    $report | ConvertTo-Json -Depth 8
}
```

The report cites the observed status and relevant Markdown filenames. A 401 is evidence of an authentication failure, and a signing secret mismatch is a hypothesis until the receiver's configuration is checked. The agent recommends verifying the signing configuration before retrying. For retryable failures it waits for automatic retries to finish before requesting approval. Use the Compose `Show-Deliveries` query above to see when the 503 fixture is dead-lettered, typically within 100 seconds.

Once it is dead-lettered, request a fresh report and simulate recovery. Review the action and arguments before running the separate approval command:

```powershell
$scenario = $scenarios | Where-Object name -eq 'endpoint-down'
$report = Invoke-RestMethod "$api/operator/investigations" -Method Post -Headers $operatorHeaders -ContentType 'application/json' -Body (@{
    endpoint_id = $scenario.endpoint_id
    delivery_id = $scenario.delivery_id
    question = 'Is a manual retry appropriate after the endpoint recovers?'
} | ConvertTo-Json)
$report.approval | ConvertTo-Json -Depth 5
Invoke-RestMethod "$mock/scenarios/endpoint-down/mode" -Method Post -ContentType 'application/json' -Body '{"mode":"healthy"}'
```

```powershell
$approval = $report.approval
$approvalUrl = "$api/operator/retry-approvals/$($approval.approval_id)"
$action = @{ action = $approval.action; arguments = $approval.arguments } | ConvertTo-Json -Depth 5
Invoke-RestMethod "$approvalUrl/approve" -Method Post -Headers $operatorHeaders -ContentType 'application/json' -Body $action
Start-Sleep -Seconds 2
Invoke-RestMethod $approvalUrl -Headers $operatorHeaders | ConvertTo-Json -Depth 5
```

The backend checks the stored action, canonical SHA-256 argument hash, expiry, and observed attempt count. Approvals expire after 15 minutes and can be consumed once. Approval and queueing commit together, and the worker makes one extra attempt using the existing idempotency key. A status of `queued` or `in_progress` is provisional. Poll the approval URL until it is `completed`, then inspect the recorded HTTP status and `result.delivered`. Historical dead-letter metadata is retained after a successful manual retry. An interrupted manual attempt is recorded as failed and requires a new approval for another send.

The investigator works offline using delivery evidence and keyword search over the three files in `docs/`. If you explicitly configure both `OPSPILOT_OPENAI_API_KEY` and `OPSPILOT_INVESTIGATION_MODEL` before starting Compose, the same report can include a model-written explanation. The model receives the classified failure and documentation excerpts. The backend alone can approve, queue, execute, or verify a retry. There is no vector search or pgvector dependency.

### Measured investigation results

The investigation matched **3 of 3 seeded diagnoses** using attempts produced by the relay worker. This measures the three local fixtures.

| Observed failure | Expected and reported diagnosis | First citation |
| --- | --- | --- |
| HTTP 503 | Customer endpoint unavailable | [retries.md](docs/retries.md) |
| HTTP 401 | Authentication/signing secret mismatch | [authentication.md](docs/authentication.md) |
| HTTP 429 | Customer endpoint rate-limiting requests | [rate-limits.md](docs/rate-limits.md) |

The scenario tests inspect the actual tool calls. The investigator checks endpoint health, delivery history, and the failed attempt before searching documentation. An approval request is added for an eligible dead-lettered transient failure. The approval tests exercise the stored hash, modified arguments, expiry, concurrent use, and verified 200 and 503 retry outcomes.

## Run locally

In PowerShell, use the existing Python 3.13 `.venv`, or create one with `py -3.13 -m venv .venv` if needed.

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m uvicorn app.main:app --no-access-log
```

Set `POSTGRES_HOST`, `POSTGRES_PORT`, `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`, and `WEBHOOK_SECRET` in your environment or a local `.env` file. Keep that file out of version control. The app creates its tables on startup.

## Ingestion behavior

- `POST /webhook` expects `X-Signature` in the form `sha256=<64 lowercase hex digits>`. Compute HMAC-SHA256 over the exact bytes you send. Invalid signatures return 401 and signed invalid events return 422. A retry of an existing event ID returns 200 with `already_processed`.
- `POST /upload` accepts multipart field `file`. JSON uploads must contain an array. CSV uploads use a header row and a JSON object in the `payload` column. Both formats require nonempty `event_id` and `event_type`. Invalid rows and duplicate IDs go to quarantine. The response counts only newly inserted events as accepted. Quarantine row numbers are one-based data record positions, excluding the CSV header and blank CSV rows.
- Invalid JSON files, unreadable CSV encoding, and CSV header syntax errors return 400. Malformed JSON inside a CSV payload is quarantined with its original field value. Quoted multiline CSV fields are supported. An unterminated quoted field can consume the rest of the file as one malformed record because the following record boundary is ambiguous.
- PostgreSQL enforces uniqueness on `event_id`. Both routes use `ON CONFLICT DO NOTHING RETURNING id` to distinguish an insert from a duplicate. Each upload commits event and quarantine rows together, and database failures roll back the batch.
- Each response includes a server-generated `X-Correlation-ID`. Match that UUID to `correlation_id` in the JSON logs. Application logs contain status, counts, and fixed error messages. Quarantine records retain rejected input in PostgreSQL for investigation.

## Outbound webhook relay

Start the API once to create the relay tables, then use a second PowerShell window with the same database settings.

```powershell
.\.venv\Scripts\python.exe -m app.worker add-endpoint
.\.venv\Scripts\python.exe -m app.worker run
```

Endpoint registration prompts for an HTTPS URL and signing secret without echoing them. Registration is an operator action. The database stores the secret, so restrict access to the endpoints table and database backups. Use `run --once` to poll for and process at most one due delivery.

Every newly accepted webhook or upload event queues one delivery for each enabled endpoint in the same transaction as the event. Duplicate and quarantined events do not create deliveries. The current service has one endpoint list shared by all accepted events. Registering a new endpoint does not replay historical events.

Workers claim one due row at a time with `FOR UPDATE SKIP LOCKED`. A claim commits an `in_progress` attempt and a 30-second lease before sending. During the HTTP call the worker holds the delivery row lock so another worker skips it. If the worker crashes, the lock is released and the attempt is marked `interrupted` when another worker recovers the delivery after the lease expires. Interrupted attempts count toward the retry limit.

The receiver gets a JSON event with `event_id`, `event_type`, and `payload`. Verify `X-Signature` as HMAC-SHA256 over the exact body bytes using the endpoint secret, and deduplicate using the stable `Idempotency-Key`. If a receiver accepts a request and the worker crashes before committing the result, the next attempt can send it again with the same key.

The worker records each attempt's timestamp, outcome, and HTTP status when available. A 2xx succeeds. Timeouts, transport errors, HTTP 408, 429, and 5xx are retried up to five total attempts. Exponential backoff uses base delays of 5, 10, 20, and 40 seconds, each with ±20% jitter. Other HTTP responses, disabled or invalid endpoints, and exhausted attempts go to `dead_letter_events`. The worker does not follow redirects or store response bodies.

## Demo with a local mock customer

Run the following from the repository root in PowerShell. Use an already provisioned, isolated `opspilot_test` database. Start that PostgreSQL instance if it is stopped, then set the host, port, username, and password for that instance below. These commands create a fresh demo schema, so repeated demos do not reuse old events or endpoints.

If you manage the isolated cluster with `pg_ctl`, point this command at its existing data directory:

```powershell
$testCluster = 'C:\path\to\isolated-postgres-data'
& 'C:\Program Files\PostgreSQL\18\bin\pg_ctl.exe' -D $testCluster -l "$testCluster\server.log" -o '-h 127.0.0.1 -p 55438' -w start
```

```powershell
$py = (Resolve-Path .\.venv\Scripts\python.exe).Path
$psql = 'C:\Program Files\PostgreSQL\18\bin\psql.exe'
$env:POSTGRES_HOST = '127.0.0.1'
$env:POSTGRES_PORT = '55438' # Replace with your isolated PostgreSQL port
$env:POSTGRES_DB = 'opspilot_test'
$env:POSTGRES_USER = 'opspilot_test'
$env:POSTGRES_PASSWORD = '' # Supply your isolated role password if required
$env:WEBHOOK_SECRET = 'local-demo-inbound-key'
$env:MOCK_CUSTOMER_SIGNING_SECRET = 'local-demo-customer-key'
$env:PGPASSWORD = $env:POSTGRES_PASSWORD
$dbArgs = @('-h', $env:POSTGRES_HOST, '-p', $env:POSTGRES_PORT, '-U', $env:POSTGRES_USER, '-d', $env:POSTGRES_DB, '-v', 'ON_ERROR_STOP=1')
$demoSchema = 'demo_' + [guid]::NewGuid().ToString('N')
& $psql @dbArgs -c "CREATE SCHEMA $demoSchema"
if ($LASTEXITCODE -ne 0) { throw 'Could not initialize the isolated demo schema' }
$env:PGOPTIONS = "-csearch_path=$demoSchema"

$apiProcess = Start-Process -FilePath $py -ArgumentList '-m uvicorn app.main:app --host 127.0.0.1 --port 8000 --no-access-log' -WindowStyle Hidden -PassThru
$mockProcess = Start-Process -FilePath $py -ArgumentList '-m uvicorn mock_customer.main:app --host 127.0.0.1 --port 8001 --no-access-log' -WindowStyle Hidden -PassThru
Start-Sleep -Seconds 2
Invoke-RestMethod 'http://127.0.0.1:8000/db-health'
Invoke-RestMethod 'http://127.0.0.1:8001/health'
& $py -m app.worker check-db
if ($LASTEXITCODE -ne 0) { throw 'The relay tables are not available in this demo schema' }
& $py -m app.worker add-endpoint --allow-loopback-http
```

Enter `http://127.0.0.1:8001/webhook` and `local-demo-customer-key` at the hidden prompts. Wait for the registration confirmation, then run:

```powershell
$workerProcess = Start-Process -FilePath $py -ArgumentList '-m app.worker run --allow-loopback-http' -WindowStyle Hidden -PassThru
```

The development flag is required both when registering and when sending to an HTTP endpoint. It accepts only the literal addresses `127.0.0.1` and `::1`. Normal registration and workers still require HTTPS. Run the mock on loopback with one Uvicorn worker. Its mode, counters, and deduplication keys live in memory and reset on restart.

If registration reports `Could not store the endpoint`, run `& $py -m app.worker check-db` in the same PowerShell window. For this demo it should report `opspilot_test`, your `demo_...` schema, and visible relay tables. Environment settings from the setup block apply to that window and the processes it launches. If the check reports `ingestion_db`, `public`, or missing tables, rerun the demo setup in one PowerShell window so that the API initializes the same isolated schema that registration and the worker use.

Visit [mock customer Swagger UI](http://127.0.0.1:8001/docs) to switch modes with `POST /mode` and inspect the processed and duplicate counters with `GET /mode`. You can also use these PowerShell helpers:

```powershell
function Set-MockMode($mode) {
    Invoke-RestMethod 'http://127.0.0.1:8001/mode' -Method Post -ContentType 'application/json' -Body (@{mode=$mode} | ConvertTo-Json -Compress)
}
function Submit-DemoEvent($id) {
    $json = [ordered]@{event_id=$id; event_type='demo.created'; payload=@{amount=5}} | ConvertTo-Json -Compress
    $body = [Text.Encoding]::UTF8.GetBytes($json)
    $hmac = [Security.Cryptography.HMACSHA256]::new([Text.Encoding]::UTF8.GetBytes($env:WEBHOOK_SECRET))
    try {
        $signature = 'sha256=' + [BitConverter]::ToString($hmac.ComputeHash($body)).Replace('-', '').ToLowerInvariant()
    } finally {
        $hmac.Dispose()
    }
    Invoke-RestMethod 'http://127.0.0.1:8000/webhook' -Method Post -ContentType 'application/json' -Headers @{'X-Signature'=$signature} -Body $body
}
function Show-Deliveries {
    & $psql @dbArgs -c 'SELECT e.event_id, d.status, a.attempt_number, a.outcome, a.status_code, dl.reason AS dead_letter_reason FROM deliveries d JOIN events e ON e.id = d.event_id LEFT JOIN delivery_attempts a ON a.delivery_id = d.id LEFT JOIN dead_letter_events dl ON dl.delivery_id = d.id ORDER BY d.id, a.attempt_number'
}
```

Run one scenario at a time, using a fresh event ID for each run:

| Scenario | Commands | Expected result in `Show-Deliveries` |
| --- | --- | --- |
| Success | `Set-MockMode healthy; Submit-DemoEvent demo-success; Start-Sleep 2; Show-Deliveries` | 200, delivered |
| Recovery after 500 | `Set-MockMode server_error; Submit-DemoEvent demo-500; Start-Sleep 2; Show-Deliveries; Set-MockMode healthy; Start-Sleep 8; Show-Deliveries` | 500 followed by 200 on the automatic retry |
| Retry exhaustion after 503 | `Set-MockMode unavailable; Submit-DemoEvent demo-503; Start-Sleep 100; Show-Deliveries` | Five 503 attempts, then dead-lettered |
| Permanent failure | `Set-MockMode unauthorized; Submit-DemoEvent demo-401; Start-Sleep 2; Show-Deliveries` | One 401, then dead-lettered |
| Rate limit and recovery | `Set-MockMode rate_limited; Submit-DemoEvent demo-429; Start-Sleep 2; Show-Deliveries; Set-MockMode healthy; Start-Sleep 8; Show-Deliveries` | 429 followed by 200. The mock returns `Retry-After: 10`; the worker uses its jittered backoff schedule. |
| Timeout and recovery | `Set-MockMode timeout; Submit-DemoEvent demo-timeout; Start-Sleep 7; Show-Deliveries; Set-MockMode healthy; Start-Sleep 8; Show-Deliveries` | First attempt is `timeout` with no HTTP status; the retry receives 200. |

To see the receiver's counters, run `Invoke-RestMethod 'http://127.0.0.1:8001/mode'`. The receiver authenticates the raw body before processing it. Repeating a successful request with the same body and `Idempotency-Key` returns `duplicate` and does not increment `processed`. Reusing that key for different signed bytes returns 409.

Stop the demo processes with `Stop-Process -Id $workerProcess.Id,$mockProcess.Id,$apiProcess.Id`. The demo data remains in its isolated schema.

## Run tests

Use a dedicated PostgreSQL database named `opspilot_test`. If it does not exist, arrange for it to be provisioned before running the integration suite. The test role needs permission to connect and create schemas. Each integration test creates a fresh schema in that database and leaves it in place. The suite rejects the configured development database name and performs no database writes when the test URL is unset.

```powershell
$env:OPSPILOT_TEST_DATABASE_URL = 'postgresql+psycopg://TEST_USER:TEST_PASSWORD@127.0.0.1:TEST_PORT/opspilot_test'
.\.venv\Scripts\python.exe -m pytest -q
```

Replace the placeholder values with your isolated database connection details. If the URL is unset, pytest skips the PostgreSQL cases and runs the request validation, logging, and mock customer tests. The suite includes both focused relay tests with mocked HTTP and an end-to-end test with real loopback HTTP servers, a separate worker process, and PostgreSQL. Run the latter on its own with `.\.venv\Scripts\python.exe -m pytest -q tests/test_local_relay.py`.

To repeat the three-scenario measurement against isolated PostgreSQL:

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/test_investigation.py -k seed_scenarios
```

## Known limitations

- **Tenant isolation is deferred.** Enabled customer endpoints share a routing list. The three seeded endpoints are reserved for their fixtures.
- **Application user authentication is deferred.** The demo uses a single shared operator token. It has no user accounts, roles, or per-person approval identity. Webhook HMAC signing is implemented.
- **Local tool support does not guarantee a correct report.** The real Qwen smoke test passed, but the live seeded investigation produced an incomplete report. CPU inference can make multiple tool rounds slow. The fake-provider score remains a graph regression result. Vector retrieval and pgvector are deferred.
- **Graph runs are request-scoped.** The audit is durable, but an investigation interrupted by a process crash cannot resume from its previous graph state.
- **Delivery is at least once.** Receivers must deduplicate by idempotency key. The mock keeps its keys in memory, so a restart clears them. The relay uses its own jittered backoff for 429 responses.
