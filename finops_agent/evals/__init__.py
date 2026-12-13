"""Offline evaluation: golden questions, retrieval metrics, security cases, judge metrics.

    python -m finops_agent.evals

Expected cost figures come from hand-written SQL in ``reference.py`` that reads
the fact view directly and does not use the query service or its SQL builder,
so a builder bug cannot make its own answer look right.

What this cannot measure: a real model's choice of tools and wording, real
latency and cost, and a real LLM-as-judge. The models here are scripted.
"""
