# Projection store

Owns normalized application projections, event cursors, health, and canonical-event
reduction. It is deliberately transport-neutral. Fetch/SSE lifecycle belongs to a
platform adapter; backend mutations remain behind application services and commands.

The store never exposes mutable references and rejects duplicate canonical events.
