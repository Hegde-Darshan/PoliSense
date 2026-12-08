# PoliSense: Data Fixes Before Retrieval Tuning

Nov 16, 2026 · @Gowri

Fix the PDF text and the embedding text first. Together they affect 270+ of the 330 Supabase rows and explain most retrieval misses. Tune ranking (rerank, boosts, pool size) only after re-embedding and re-running the eval.

## Steps in order

Ranked by how much each step affects retrieval and what depends on it. Counts are from the Supabase `policies` table (330 rows) unless marked local eval.

1. **Repair the PDF text encoding.** Urgency: now.
   - Problem: UTF-8 punctuation was decoded as CP437, so “–” is stored as `ΓÇô` and “’” as `ΓÇÖ`. It is already in `policy_documents.raw_text` (6,080 times; none of the 22 docs has a correct dash or quote). The LLM then copied it into the structured fields.
   - Reach: 191 of 330 rows, including `parent_policy_name` and `policy_name` (ids 164–184, 319, 323, 324). These are the golden label keys.
   - Fix: decode correctly at PDF text extraction, or reverse it with `text.encode('cp437').decode('utf-8')`, then re-extract. Reject any text containing `ΓÇ`.
   - Why first: every field, embedding and label is built from this text. Fixing anything else first means redoing it.
2. **Get usable text from every PDF.** Urgency: now.
   - Problem: doc 20 (Operational Guidelines for Marketing and Export Promotion, 35 pages) has no text, and 10 documents are partial. 179 policy rows rely on them.
   - Fix: OCR the empty document and the missing pages of the partial ones.
   - Why: missing text means missing incentives and weak embeddings for those rows.
3. **Rebuild the embedding text per incentive and re-embed.** Urgency: now; the biggest retrieval gain.
   - Problem: 268 of 330 rows have the same vector as a sibling incentive (41 groups; e.g. ids 62–75 share one).
   - Cause: `ingest_policy` in `postgres_utils.py` puts a long policy-level block first. bge-small reads only 512 tokens, so the incentive name and description are cut off.
   - Fix: put the incentive name, headline and description first, then a short policy context, under about 400 tokens. Build `search_vector` from the same text. Reject a policy whose rows share a vector.
   - Why: vector search is the only working retrieval channel today (BM25 returned 0 hits in the eval). In the local eval, 207 of 330 misses never reached the candidate pool.
4. **Clean names and duplicates.** Urgency: high.
   - Problem: 14 incentive names are clause numbers (`3.5.A.1.1 Rental Reimbursement`, ids 62–75). Some rows sit under the wrong parent (GCC ER&D incentives under the Engineering R&D Policy; ESDM incentives under Aerospace and Defence). 330 rows collapse to 310 (parent, incentive) keys.
   - Fix: strip section numbers, move misfiled rows to their parent, merge duplicate keys.
   - Why: copies crowd the top results (3.6 distinct parents in a top 10, local eval), and noisy names hurt BM25 and the reranker.
5. **Fix the metadata used for filters and boosts.** Urgency: medium.
   - Problem: `All` is mixed with specific sizes on 121 rows and `All Sectors` with specific industries on 38. Category is `Other` on 88 rows (27%), and many R&D grants are tagged `Capital Subsidy`.
   - Fix: make `All` and `All Sectors` exclusive values, and map categories after extraction.
   - Why: the industry (+1.0) and size (+0.5) boosts fire on almost every row, so they can't separate results.
6. **Settle validity years.** Urgency: medium.
   - Problem: `start_year` is NULL on 11 rows, `end_year` NULL on 42, and 24 rows expired before 2026. Superseded versions sit next to their replacements (EV Policy 2017 vs Clean Mobility 2025-30).
   - Fix: treat NULL `end_year` as open-ended, mark superseded policies, and flag or down-rank expired ones.
   - Why: expired schemes in a report mislead users, and a validity filter needs clean years.

## How to roll it out

- **Work on the local DB, not Supabase.** Supabase is read-only for us (see `CLAUDE.md`); moving fixed data there needs explicit sign-off.
- **Measure after steps 1–3, then after 4–6.** Run `python -m evals.ingestion_checks` and `python -m evals.retrieval_eval`, and compare with today's baseline.
- **Regenerate the golden labels after steps 1 and 4.** Labels are keyed by policy and incentive name, so renames break them. Rebuild with `evals/datasets/v2/build_g2_v2.py`.
- **Make the checks a gate.** Run `evals/ingestion_checks.py` after every ingest, and fail it on mojibake, shared vectors or out-of-range years.

## Can wait

- **Source-text faithfulness.** `eligibility_criteria.raw_text` isn't found in the PDF text for 275 of 324 rows (87%), `quantified_benefits.source_text` for 251 of 615 (42%), and `value_numeric` doesn't match its source 31 times. This matters for the paid assessment's eligibility and amounts, little for retrieval. Re-check after steps 1–2, since the stored PDF text will change.
- **Corpus coverage.** Supabase holds only Karnataka policies plus 2 National rows, so non-Karnataka businesses can't get good results. Which schemes to ingest is a product decision, not a data fix.
