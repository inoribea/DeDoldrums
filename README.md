<p align="center">
  <img src="https://img.shields.io/badge/python-3.11%2B-blue" alt="Python 3.11+">
  <img src="https://img.shields.io/badge/license-MIT-green" alt="MIT License">
  <img src="https://img.shields.io/badge/deps-3-lightgrey" alt="3 dependencies">
</p>

<p align="center">
  <a href="README_zh.md">中文</a>
</p>

# DeDoldrums

> **Know your shore by storm.**
>
> *The streaked shearwater survives typhoons not by bravery, but by bearings.*
>
> **Don't flee uncertainty. Don't chase it. Navigate it—with the shore in mind.**

A research agent that won't hand you the report while its key claims are still unsourced and unchallenged.

Adult streaked shearwaters hold a map sense of where land lies. Juveniles lack it, and after a storm they're the ones that wash up on beaches. DeDoldrums builds that map sense for a topic: contradiction map first, then a deliberate route.

Built on [GenericAgent](https://github.com/lsdefine/GenericAgent), pipeline structure from [STORM](https://arxiv.org/abs/2402.14207).

## What's actually enforced

Most research agents stop at search, summarize, cite. Two things here live in code rather than in a prompt that asks the model to cooperate.

**The gate.** After synthesis the state machine will not move to the report stage until two separate conditions hold: at least one finding has been through the `challenge` tool, and `document_audit` has either passed or recorded a specific reason for accepting its gaps. The check is at `handler.py:343` and it is a `return None`. "Please double-check your work" is a sentence a model can ignore; a blocked transition is not. Findings that come back flagged stay flagged and carry into the final brief with a note attached.

**The ledger.** Every claim is stored with a source URL and a confidence label. A claim that arrives without a source gets downgraded to "guess" at ingestion (`tools.py:60`). Grounding becomes a check against a ledger instead of trusting the model to remember where it read something.

## Pipeline

```
Stage 0    lens discovery     search the topic, generate perspectives for it
Stage 1    multi-perspective  fan out, one sub-agent per lens
Stage 2    contradiction map  where lenses agree, clash, or share a blind spot
Stage 3    synthesis          cross-lens connections, structured brief
Stage 3.5  challenge + audit  stops here until both happen
Stage 4    final brief
```

Stage 3.5 runs four challenges concurrently: logic flaws, hidden assumptions, missing evidence, alternative explanations. They go to the review role, which can be a different model from the orchestrator. With `skeleton` set, the claim is stripped to its logical skeleton before review. With `grounding` set, primary sources are retrieved first and the reviewer has to work from them.

## Install

```bash
git clone https://github.com/inoribea/DeDoldrums.git && cd DeDoldrums
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements.txt                     # three packages
cp .env.example .env
```

CLI:

```bash
python main.py "What is the real timeline for quantum computing to break RSA?"
python main.py --goal --budget 30 "Comparing feasible AGI governance frameworks"
```

Web UI:

```bash
python bridge.py                     # → http://127.0.0.1:18765
```

Live pipeline view, collapsible thinking log, streaming output.

Docker:

```bash
docker compose up -d                 # → http://localhost:18765
```

`docker-compose.yml` mounts `./memory/` as a volume, so knowledge survives restarts.

## Configuration

Four roles, each of which can point at its own model. Format is `provider/model`.

```bash
LLM_TOOL_CALLING=openai/gpt-5.5              # orchestration, tool selection
LLM_CREATIVE=anthropic/claude-sonnet-5       # lens discovery, divergent thinking
LLM_CONVERSATIONAL=openai/gpt-5.5-mini       # user interaction, final report
LLM_CONTENT_REVIEW=openai/gpt-5.5            # challenge and audit
```

A role you don't configure inherits `LLM_TOOL_CALLING`. Which means that by default your reviewer is the same model as your orchestrator, and that is a weaker setup than two model families checking each other. If you care about the gate, set it.

Seven providers (OpenAI, Anthropic, DeepSeek, Kimi, Zhipu, Google, any OpenAI-compatible endpoint) across five API shapes. Calls go out as plain HTTP through httpx.

## Search

Search uses DuckDuckGo's HTML endpoint by default. No key, no signup, no quota, so a lightweight setup needs no search account at all.

Set `TAVILY_API_KEY` in `.env` and searches go through Tavily instead. The results are cleaner and it hits far fewer 403s, at the cost of a limited free tier (1,000 queries a month). If a Tavily request fails or comes back empty, the call logs a warning and falls back to DuckDuckGo rather than breaking the run.

Both paths can be rate limited. When DuckDuckGo returns nothing, that lens has no material to work with and the model is left with its own memory, which shows up later as extra "guess" labels in the brief.

## Tools

| Tool | Does |
|:---|:---|
| `explore` | Search (Tavily or DuckDuckGo), memory retrieval, deep read of a single URL |
| `reflect` | Re-examine existing findings through one lens (dynamic or static) |
| `challenge` | Four-mode adversarial test: logic, assumptions, evidence, alternatives, run concurrently |
| `crystallize` | Write a durable insight into the layered memory |
| `sub_research` | Fan out sub-agents; pre-fetch one search per lens, run single-turn analysis, return at most 10 `(claim, source_url, confidence)` triples per task |
| `document_audit` | Before the brief goes out, check the whole document on six items: source locatability, counterevidence, honest blind spots, label correctness, lens coverage, claim-source support. Each claim is classified as supported / weakly_supported / unsupported / wrong_source / missing_source |

## Layout

```
├── agent_loop.py       async main loop (LLM → dispatch → stage advance)
├── handler.py          tool router + 4.5-stage state machine
├── tools.py            explore / reflect / challenge / crystallize / sub_research / document_audit
├── llm.py              five backends × seven providers, role-based LLMRouter
├── memory.py           L0-L4 layered flat-file memory
├── lenses.py           dynamic lens discovery + 9-lens static library
├── prompts.py          stage prompt templates (Chinese)
├── goal_mode.py        budget-aware self-driven deepening loop
├── main.py             CLI entry
├── config.py           role-based config + provider resolution
├── bridge.py           aiohttp HTTP+SSE server + static frontend hosting
├── launch.py           one-click: bridge + Telegram / Discord bots
├── adapters/           Telegram / Discord adapters
├── vercel/             Next.js 14 + shadcn/ui frontend and API proxy
├── Dockerfile / docker-compose.yml / systemd/
└── tests/              pipeline, tools, search backends, audit
```

## Background

The pipeline is STORM's four-stage structure with two changes. Lenses are generated from live search results instead of picked from a fixed list, and the adversarial check sits after synthesis. GenericAgent supplied the `StepOutcome` dispatch pattern, goal mode, and the skeleton of the layered memory. The optional human checkpoint comes from Co-STORM. The generator/verifier idea behind the pre-report check is from Caesar (Liang et al., 2026). Contradiction mapping came out of the community fork [storm-research-method](https://github.com/kamilwpaczce-svg/storm-research-method).

## Two 2026 papers

I found these after building this, and they describe the problem it was built around.

[**From Fluent to Verifiable**](https://arxiv.org/abs/2602.13855) argues that once reports are cheap to produce, auditability becomes the bottleneck, and proposes measuring it directly: provenance coverage, provenance soundness, contradiction transparency, audit effort.

[**Cited but Not Verified**](https://arxiv.org/abs/2605.06635) tested 14 models. Links resolved more than 94% of the time and stayed on topic more than 80% of the time, while the cited page actually supported the claim only 39% to 77% of the time. It also found that fact-check accuracy drops about 42% as tool calls go from 2 to 150, so searching more made citations worse.

`document_audit` and the ten-triple cap on sub-agent output are aimed at those two failures. No code here comes from either paper.

## Limits

Things this doesn't do, so you find out here instead of at 2am.

- No benchmark numbers. It has not been run against DeepResearch Bench or GAIA, so there is no evidence it writes better reports than anything else. The claim on offer is smaller: it tells you where its own evidence is weak.
- The audit is bounded. Claim-to-source checking covers five claims per run (`tools.py:56`). Everything past that is labelled `weakly_supported` rather than verified. That's cost traded for coverage, and it means a long report gets partial coverage.
- Sub-agents get one turn. `sub_research` pre-fetches a single search per lens and asks the model once. No tool loop, no follow-up question, no page reading inside the sub-agent.
- The reviewer is a model. `skeleton` cuts anchoring on wording and `grounding` puts retrieved sources in front of the critic, but a same-family critic agreeing with you isn't independent verification. The prompt says so, and the evidence notes in the brief say so.
- Rate limits will cut your search off. DuckDuckGo especially. See above.

None of that is a roadmap. It's what's in the repo today.

## Credits

[GenericAgent](https://github.com/lsdefine/GenericAgent): the `StepOutcome` dispatch, goal mode, and the layered memory skeleton are ported from it.

[STORM](https://arxiv.org/abs/2402.14207) (Shao et al., NAACL 2024): the multi-perspective research framework.

[Co-STORM](https://arxiv.org/abs/2408.15232) (Jiang et al., EMNLP 2024, Stanford OVAL): human participation and steering, where the checkpoint comes from.

**Caesar** (Liang et al., 2026): the generator/verifier loop behind the pre-report check.

## License

[MIT](LICENSE)
