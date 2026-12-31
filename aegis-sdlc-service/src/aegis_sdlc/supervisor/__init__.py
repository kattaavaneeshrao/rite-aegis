"""The Supervisor: the AI agent that decides which agent runs next for a work item, following the business rules.

It decides; the graph (`aegis_sdlc.graph`) carries the decision out. The code checks only a decision's structure
(the target exists, a question has text): it never chooses a route.
"""
