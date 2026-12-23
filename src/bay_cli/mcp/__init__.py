"""The Bay MCP server (``bay mcp``): stdlib JSON-RPC 2.0 over stdio.

``protocol``   constants, envelopes, response size caps
``transport``  FD 0/1 isolation and newline-delimited framing
``config``     server modes, fleet boundary, argument checks
``scrub``      secret redaction for text and structured data
``registry``   typed tool, resource, prompt and skill specs
``server``     dispatch, concurrency, ``bay mcp`` entry point

This package is ``mypy --strict`` clean. Keep ``bay_cli`` imports to the small typed
modules (``context``, ``errors``, ``paths``); anything that touches a fleet or a box
belongs in a child process.
"""
