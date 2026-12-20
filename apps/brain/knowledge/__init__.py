"""Canopy's knowledge graph: typed entities and bitemporal facts with provenance, kept in step with Brain's outputs and
canopy's records, read through core Brain's rules. See docs/architecture/brain-knowledge-graph.md.

  vocabulary  the closed types and predicates
  store       the storage boundary (`GraphStore`, `Visibility`); `postgres` is the implementation in use
  project     what each origin states, and `sync` to keep the store in step
  visibility  what one reader may see, from core Brain's rules
  read        answers for one reader: a neighborhood, a search, names"""
