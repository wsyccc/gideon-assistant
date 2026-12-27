# -*- coding: utf-8 -*-
"""Unified incoming message queue (manual docs/design/msg-queue.md).

Inbound adapters normalise to `envelope.Envelope` → `store.PgStore` (NAS PG gideon.msg_queue; falls back to `spool.Spool` when down) →
`pool.Pool` claims by conversation key (same conversation serial, different ones parallel) → `flow.BatchFlow` graph → outbound adapter back to the channel.
"""
