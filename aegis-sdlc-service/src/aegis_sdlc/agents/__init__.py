"""The pipeline's agents, one package each: Pre QA, Planner, Coder, Reviewer and Post QA call a model
through the shared runtime in `aegis_sdlc.ai`; Dev QA, the security scan, the pull request and the
deployment check do not. Their prompts are in `aegis_sdlc.prompts`, one folder per agent."""
