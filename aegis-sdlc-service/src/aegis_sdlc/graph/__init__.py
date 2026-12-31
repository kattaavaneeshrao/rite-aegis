"""LangGraph orchestration of a work item: the Supervisor decides, the agents run, LangGraph keeps the state.

Each work item has one graph thread (`thread_id` = the work item's id) whose state is checkpointed in PostgreSQL
after every step. Every agent runs in the graph, the Dev team (the Dev Lead with the Coder and Dev QA) as a subgraph;
the README's "The AI Supervisor and the Dev team" describes it.
"""
