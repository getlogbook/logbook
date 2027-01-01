``DedupHandler.flush()`` can emit a batch while the handler is bound without recapturing its own output or discarding new messages logged during delivery.
