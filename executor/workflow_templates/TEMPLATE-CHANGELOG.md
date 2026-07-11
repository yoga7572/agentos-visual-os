# Workflow Template Changelog

Templates are roll-forward-only. Persisted `plan.json` files keep the template and alias snapshot recorded in `operator-run.json`.

## 2026-07-11

- Added `deep-research@1.0.0`, `adversarial-review@1.0.0`, and `loop-until-dry@1.0.0`.
- Added separate render-time lane caps and runtime concurrency caps.
- Added provider/model aliases in `model-aliases.json`; templates reference roles, not volatile model identifiers.
