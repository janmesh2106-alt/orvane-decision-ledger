# Orvane Decision Ledger

**Deterministic deal governance, tamper-evident SQLite hash-chaining, Segregation of Duties (SoD), and reliable ERP writeback.**

Built to evaluate B2B deals against strict `Decimal` margin/risk policies, verify every override against authority and quorum rules, run resilient LLM-based contract clause review with hard budget caps, and emit cryptographically chained audit receipts.

---

## Key Capabilities

- **Tamper-Evident Audit Chain (`orvane_lookout/ledger_chain.py`)**  
  Append-only SQLite ledger with per-tenant, per-record-type domain separation and SHA-256 hash chaining. Any post-hoc modification to a stored payload breaks `verify_chain()`.
- **Deterministic Deal Pipeline (`orvane_lookout/pipeline.py`)**  
  Evaluates margin, Z-score drift, payment-terms drift, and claim mismatches using strict `Decimal` math and `frozen=True` dataclasses. Supports shadow-policy evaluation, idempotent cache replays, and `ABSTAIN_DATA_GAP` on missing COGS inputs.
- **Segregation of Duties & Quorum (`orvane_lookout/authority.py`)**  
  Blocks self-approvals, peer-pool conflicts, and unauthorized de-escalations on high-value deals unless valid multi-party quorum is satisfied.
- **Resilient Contract Critic (`orvane_lookout/critic.py`)**  
  NDA-aware clause review with quote-pointer verification so only verbatim contract citations survive into the receipt.
- **ERP Outbox & Dead-Letter Queue (`orvane_lookout/outbox.py`)**  
  Transactional waiting room for downstream systems (e.g., SAP, Salesforce) with exponential backoff retries and a queryable `DEAD_LETTER` state so accepted decisions are never lost when an external API fails.
- **Evaluation Loop (`orvane_lookout/eval_loop.py`)**  
  Measures false-negative block rate (`fnr`) and override rate across customer/SKU tiers against human-labeled cases.

---

## Architecture Flow

```text
DealDraft + BaselineStats + PolicySpec
                 │
                 ▼
   ┌───────────────────────────┐
   │  Data Completeness Gate   │──(missing data)──► ABSTAIN_DATA_GAP
   └─────────────┬─────────────┘
                 │ (complete)
                 ▼
   ┌───────────────────────────┐
   │   Deterministic Policy    │  (shadow policy runs in parallel)
   │  Margin / Z-Score / Terms │
   └─────────────┬─────────────┘
                 │ (non-auto-approve + notes)
                 ▼
   ┌───────────────────────────┐
   │  Budget-Capped LLM Critic │  (verbatim quote verification)
   └─────────────┬─────────────┘
                 │
                 ▼
   ┌───────────────────────────┐     ┌───────────────────────────┐
   │   SQLite Hash-Chained     │────►│   ERP Outbox (Retries /   │
   │   Ledger (WAL + SHA-256)  │     │    Dead-Letter Queue)     │
   └───────────────────────────┘     └───────────────────────────┘
