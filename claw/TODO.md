---
doc_id: claw-todo
title: ✅ Research TODO
zone: code
kind: guide
status: active
owner: m
created: '2026-03-26'
last_updated: '2026-03-26'
last_verified: '2026-07-09'
tags:
- code
- guide
- experimental
- claw
depends_on:
- kind: doc
  target: claw-readme
---
# ✅ Research TODO

> **Last Updated:** 2026-03-26
> **Open Items:** 24 | **Completed:** 6

---

## 🔴 Immediate — This Week

- [ ] 📄 Read A-MEM paper in full
  - *arXiv:2502.12110 — "Agentic Memory for LLM Agents" (NeurIPS 2025)*
  - Domain: memory-and-knowledge — key for Zettelkasten-style memory evolution
- [ ] 📄 Read MAGMA paper in full
  - *arXiv:2601.03236 — "Multi-Graph Agentic Memory Architecture"*
  - Domain: memory-and-knowledge — best retrieval results seen; understand dual-stream write
- [ ] 📄 Read episodic memory position paper
  - *arXiv:2502.06975 — "Episodic Memory is the Missing Piece for Long-Term LLM Agents"*
  - Domain: memory-and-knowledge
- [ ] 🗄️ Backfill importance_score on existing findings (6 findings need scoring)
  - Run: `UPDATE research.findings SET importance_score = <score> WHERE id = <id>;`
- [ ] 📊 Populate `research.refs` table with papers surveyed today
  - At least 17 new refs from the memory architecture session
- [ ] 📄 Read CoALA paper (foundational vocabulary for agent architectures)
  - *arXiv:2309.02427 — "Cognitive Architectures for Language Agents"*
  - Domain: agent-architectures
- [ ] 📄 Read MemGPT paper
  - *arXiv:2310.08560 — "Towards LLMs as Operating Systems"*
  - Domain: memory-and-knowledge (now higher priority)
- [ ] 🔍 Evaluate Letta, Mem0, and Zep hands-on
  - Install and test each with a simple agent scenario
  - Domain: memory-and-knowledge

---

## 🟡 Short-Term — This Month

- [ ] 📄 Read top 10 foundational papers across all domains
  - See papers/to-read/ for the full list
- [ ] 🧪 First experiment: compare ReAct vs Plan-and-Execute on a multi-step task
  - Domain: agent-architectures
- [ ] 🧪 Experiment: test MCP server setup and tool integration
  - Domain: tool-use-and-protocols
- [ ] 📊 Build a comparison matrix of multi-agent frameworks
  - Test LangGraph, CrewAI, and OpenAI Agents SDK
  - Domain: multi-agent-systems
- [ ] 📝 Write first knowledge synthesis: "Agent Architecture Decision Guide"
  - When to use which architecture pattern
  - Domain: agent-architectures, knowledge/frameworks/
- [ ] 🔍 Set up experiment tracking infrastructure
  - MLflow local instance or simple logging
  - Domain: development-practices
- [ ] 📄 Read Agentic RAG survey (arXiv:2501.09136)
  - Domain: memory-and-knowledge
- [ ] 📄 Read GraphRAG paper (arXiv:2404.16130)
  - Domain: memory-and-knowledge
- [ ] 🔍 Survey OpenTelemetry GenAI semantic conventions
  - Domain: observability-and-cost
- [ ] 📊 Map the protocol stack: MCP + A2A + ACP + ANP
  - Create a layered architecture diagram
  - Domain: tool-use-and-protocols

---

## 🟢 Long-Term — Someday / Maybe

- [ ] 🧪 Build a multi-agent system with shared memory using Temporal for orchestration
  - Cross-domain: multi-agent-systems, orchestration-and-automation, memory-and-knowledge
- [ ] 📝 Write a comprehensive survey: "Memory Architectures for Agentic AI"
  - Domain: memory-and-knowledge
- [ ] 🧪 Experiment: GraphRAG vs traditional RAG for research synthesis
  - Domain: memory-and-knowledge
- [ ] 🔍 Investigate formal verification approaches for agent behavior
  - Domain: safety-and-alignment
- [ ] 🧪 Build a self-improving agent that manages its own memory
  - Domain: memory-and-knowledge, agent-architectures
- [ ] 📝 Create an evaluation framework beyond CLASSic for agentic systems
  - Domain: evaluation-and-benchmarks
- [ ] 🧪 Prototype an agent-native CI/CD pipeline
  - Domain: development-practices
- [ ] 🔍 Study cost-performance Pareto frontiers across model families
  - Domain: observability-and-cost
- [ ] 📝 Write "The Agentic AI Researcher's Handbook" — synthesis of all domains
  - Cross-domain knowledge artifact

---

## ✅ Completed

- [x] 🏗️ Set up research workspace directory structure — 2026-03-25
- [x] 🗄️ Create PostgreSQL research schema with all tables — 2026-03-25
- [x] 🔍 Initial landscape survey across all research topics — 2026-03-25
- [x] 🔍 Memory architecture deep dive — 17+ sources, NeurIPS/arXiv/production systems — 2026-03-26
- [x] 📝 First knowledge synthesis: `knowledge/frameworks/agentic-knowledge-management.md` — 2026-03-26
- [x] 🗄️ DB schema upgrade: `importance_score`, `related_finding_ids`, `superseded_by`, `session_context` view — 2026-03-26
- [x] 🏗️ Session bootstrap script: `tools/session-context` (DB-driven cold-start brief) — 2026-03-26
- [x] 🏗️ Updated CLAUDE.md: new session protocol with DB-first orientation — 2026-03-26

---

## 📌 Legend

| Icon | Type |
|------|------|
| 📄 | Paper to read |
| 🔍 | Investigation / survey |
| 🧪 | Experiment to run |
| 📝 | Document to write |
| 📊 | Analysis to perform |
| 🏗️ | Infrastructure task |
| 🗄️ | Database task |

---

*Items are moved to Completed with date when done. Review and reprioritize weekly.*
