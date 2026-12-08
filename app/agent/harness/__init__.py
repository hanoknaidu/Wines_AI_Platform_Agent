"""The agent harness: everything around the model (docs/AGENT_HARNESS_PLAN.md).

Agent = model + harness. ``app/agent/service.py`` is the boundary the API calls;
everything it runs lives here:

    gateway/        model providers: catalog (registry), LangChain chat models
                    (Anthropic, OpenAI, local Ollama), offline rule-based planner
    rag/            KB loader + chunker, local Ollama embeddings, pgvector store,
                    hybrid retriever (vector + BM25), one-time ingestion
    tools/          tool inventory (inventory.json), registry, executor + write gate
    context/        compress framework: history summary, tool-result compaction
    graph.py        LangGraph ReAct loop, iteration limit and exits
    prompts.py      system prompt + per-turn <context> block
    intent.py, guardrails.py   classification, input/output guards
    contract.py     AgentInput (API layer -> harness)
    scratchpad.py   per-run short-term memory
    tracing.py, decision_log.py   run recorder and var/decision_log.md sink
"""
