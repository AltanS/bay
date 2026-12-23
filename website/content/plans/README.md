# Plan examples

The landing page shows these three files. They are the output of Bay's own plan
renderer (`bay_cli.plan.render`), not text written by hand.
`tests/test_docs_site.py` renders the same plans again and fails when a file
differs, so the page cannot drift from the CLI.

Rewrite them after a change to the renderer:

    BAY_UPDATE_PLAN_EXAMPLES=1 uv run pytest tests/test_docs_site.py -k plan_examples
