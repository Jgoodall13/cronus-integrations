# cronus-integrations

CRONUS USA, Inc.'s partner integrations (fictional; Business Central demo company). One folder per
partner under `partners/`, each built by the ERP Integrator on the CRONUS adapter template, reviewed by
its review panel, and merged only after an integration engineer approves.

CI (`.github/workflows/partner-ci.yml`) runs on every pull request: pytest with coverage (at least 85%)
for every partner, and a gitleaks secret scan. The agent's token can write partner code and pull
requests, but not workflows, so it can't change its own CI.
