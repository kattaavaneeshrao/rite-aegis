"""The runtime every model agent shares: the turn loop, the LLM gateway client, tools, prompt scaffolding, step sink.

Interface and rules: `agents/README.md` at the repository root. The entry point is `loop.run_stage`; the agents
themselves are in `aegis_sdlc.agents`.
"""
