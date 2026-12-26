"""Multi-table delivery validation: plan, rewrite, runner and ledger.

A data task may deliver several ``create_*.sql`` / ``insert_*.sql`` pairs that
depend on each other.  This package discovers those pairs, derives the
dependency edges from the SQL AST, rewrites a downstream unit so it reads the
upstream unit's scratch table, and records what was validated across turns.

The modules are pure Python except for the DataOps client calls the server
layer makes; nothing here calls a model.  ``schema_ir`` reads a session's own
CREATE TABLE files so a downstream unit can reference a table the metadata
service does not know about yet.
"""
