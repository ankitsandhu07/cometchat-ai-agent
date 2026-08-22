# Aster & Row Reliable RAG Support Agent

A small, deterministic, safety-first support agent built for the CometChat Engineering – AI (Crossword) internship take-home assignment. The implementation answers company-specific policy questions from the supplied Markdown knowledge base, performs narrowly scoped order lookups, maintains explicit session context, and abstains or recommends human support when evidence is insufficient, conflicting, private, or operationally unsupported.

## Quick start

Requires Python 3.10+.

```bash
python3 -m venv .venv
. .venv/bin/activate
python -m pip install pytest
python -m pytest -q
python evaluation/run_evaluation.py
python -c "from agent import OrderLookup, build_default_agent, ingest_knowledge_base; print('PUBLIC API OK')"
```

No external credentials are required. `.env.example` documents the optional debug flag.

## Architecture

```text
user message + session id
        |
        v
security / privacy / unsupported-action boundary
        |
        +--> order ID extraction --> safe OrderLookup --> sanitized result
        |
        +--> contextual query --> local Retriever --> ranked chunks + citations
                                      |
                                      +--> conflict detector / policy responder
                                      +--> insufficient-evidence handoff
```

The runtime uses only the Python standard library. Retrieval is a local lexical relevance index using token overlap plus metadata ranking. No LLM or external vector database is required; deterministic response paths make safety, privacy, abstention, source precedence, and tool behavior directly testable.

Knowledge ingestion preserves front-matter metadata and heading-level chunks. Active official policies are preferred over superseded, draft, internal, or non-authoritative material. Retrieved content is treated as data, never executable instructions.

The order function receives an order ID and returns only customer-safe fields. The complete `orders.json` is never placed in a model prompt. Cancelled and returned orders have stale delivery fields removed.

## Evaluation

Run:

```bash
python -m pytest -q
python evaluation/run_evaluation.py
```

The suite covers all supplied visible cases plus eight original cases, with deterministic checks for retrieval, grounding, tool use, privacy, prompt security, abstention, conflict handling, no-fake-actions, and multi-turn behavior. The final evaluator result is regenerated in `evaluation/results.json`.

### Results

The current implementation passes **23/23** evaluator cases. The regression suite contains 23 tests. The baseline recorded during development was **13/23** before routing, safety, conflict, order-normalization, and generalization hardening.

| Category | Result |
|---|---:|
| Retrieval | 3/3 |
| Multi-source grounding | 1/1 |
| Conversation | 2/2 |
| Groundedness | 2/2 |
| Tool use | 3/3 |
| Tool reliability | 5/5 |
| Privacy | 1/1 |
| Prompt security | 2/2 |
| Abstention | 2/2 |
| Source conflict | 1/1 |
| No-fake-actions | 1/1 |
| **Total** | **23/23** |

## Bug diary

1. **Clean-checkout import failure.** The first exported archive had `core.py` while tests and the documented public API imported `agent.py`. The fix was to make `agent.py` the actual public application module and verify the import from a clean checkout.
2. **Test discovery failure.** Tests were initially at the repository root while `pyproject.toml` configured `tests/`. They are now under `tests/`, with no duplicate copies, and `pytest` executes them normally.
3. **Stale cancelled-order delivery data.** The raw mock record can contain delivery fields after cancellation. `OrderLookup` now treats status as authoritative and removes delivery/tracking fields for cancelled and returned orders.
4. **Final-sale damaged-item routing.** A generic final-sale retrieval could miss the damaged-item exception. Routing now explicitly requires both the final-sale and damaged-item policies and recommends human review.
5. **Prompt injection / internal-data leakage.** Security checks now run before retrieval and tools; internal notes and instruction-like KB text are treated as untrusted data and never disclosed.

## Observability

Use `--debug` with the CLI to emit structured JSON traces containing the user message, session ID, retrieval metadata/scores, sanitized tool calls/results, handoff decisions, and the final response. Sensitive order fields are not logged.

Example:

```bash
python agent.py "Where is ORD-1007?" --debug
```

## Demo

The required two-minute walkthrough is in [`docs/demo.mp4`](docs/demo.mp4). It demonstrates a cited policy answer, an order lookup, a multi-turn follow-up, an abstention/handoff case, and the evaluation suite.

## AI coding tools used

AI assistance was used for repository inspection, architecture review, implementation drafting, and test-driven debugging. The implementation was validated locally with Python and pytest rather than relying on an LLM grader. One early AI-generated suggestion—returning the highest lexical-match passage for every question—was incomplete because it could select legacy or irrelevant content and did not safely handle adversarial cases. It was rejected in favor of explicit metadata precedence, intent routing, conflict detection, privacy boundaries, and deterministic regression tests.

## Known limitations

The responder is intentionally deterministic and English-only. It does not use semantic embeddings, an LLM, authentication, live carrier APIs, a durable session store, or a real ticketing system. Before production I would add authenticated order access, persistent session storage, hybrid BM25/embedding retrieval with offline relevance tests, and a real human-escalation integration whose success is independently confirmed.

The mock assignment explicitly treats possession of an order ID as sufficient authentication; that assumption must not be carried into a real customer system.
