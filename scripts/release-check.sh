#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"

required=(
  README.md
  README.zh-CN.md
  CLAUDE-RESEARCH.md
  TRAE-RESEARCH.md
  skills/research-pipeline/scripts/research_state.py
  skills/research-pipeline/assets/PROJECT_STATE.template.json
  skills/research-pipeline/assets/PROJECT_STATE.schema.json
  skills/research-pipeline/assets/COMPARISON_CONTRACT.schema.json
  skills/research-pipeline/assets/EVIDENCE_REGISTRY.schema.json
  skills/research-foundation/assets/COMPARISON_CONTRACT.template.json
  skills/research-foundation/assets/project-generation.schema.json
  CONTRIBUTING.md
  SECURITY.md
  CHANGELOG.md
  CITATION.cff
  LICENSE
  NOTICE
  .claude-plugin/plugin.json
  .claude-plugin/marketplace.json
  REFORM_MAP.md
  managed-skills.txt
  retired-skills.txt
  legacy-runtime-paths.txt
  docs/getting-started.md
  assets/firm-decision-demo.png
  assets/social-preview.png
  assets/source/social-preview.html
  assets/source/firm-decision-demo.html
  firm
  install.sh
  scripts/validate_skills.py
  scripts/check-research-contract.py
  scripts/test-onboarding.sh
  scripts/generate_seed_project_folders.mjs
  scripts/validate_project_state.mjs
  scripts/lib/project-contract.mjs
  scripts/test_project_generator.mjs
  skills/experiment-operations/scripts/campaign_manifest.py
  skills/experiment-operations/tests/test_campaign_manifest.py
  skills/research-pipeline/scripts/evidence_lineage.py
  skills/research-pipeline/tests/test_evidence_lineage.py
  templates/CLAUDE_FIRM_BLOCK.md
  demo/fixture/CLAUDE.md
  demo/fixture/RESULT.md
  demo/fixture/PROMPT.md
)

for path in "${required[@]}"; do
  if [[ ! -s "${ROOT_DIR}/${path}" ]]; then
    echo "MISSING: ${path}" >&2
    exit 1
  fi
done

bash -n "${ROOT_DIR}/firm"
bash -n "${ROOT_DIR}/install.sh"
bash -n "${ROOT_DIR}/scripts/test-onboarding.sh"
bash -n "${ROOT_DIR}/scripts/verify-install.sh"
node --check "${ROOT_DIR}/scripts/generate_seed_project_folders.mjs"
node --check "${ROOT_DIR}/scripts/validate_project_state.mjs"
node --check "${ROOT_DIR}/scripts/lib/project-contract.mjs"
PYTHONDONTWRITEBYTECODE=1 python3 "${ROOT_DIR}/scripts/validate_skills.py"
PYTHONDONTWRITEBYTECODE=1 python3 "${ROOT_DIR}/scripts/check-research-contract.py"
PYTHONDONTWRITEBYTECODE=1 python3 \
  "${ROOT_DIR}/skills/research-pipeline/tests/test_research_state.py" -v
PYTHONDONTWRITEBYTECODE=1 python3 \
  "${ROOT_DIR}/skills/research-pipeline/tests/test_evidence_lineage.py" -v
PYTHONDONTWRITEBYTECODE=1 python3 \
  "${ROOT_DIR}/skills/experiment-operations/tests/test_campaign_manifest.py" -v
bash "${ROOT_DIR}/scripts/test-onboarding.sh"
node "${ROOT_DIR}/scripts/test_project_generator.mjs"
node "${ROOT_DIR}/scripts/tests/test_project_generation_prompt.mjs"

if grep -R -n -E '/Users/[^ /]+|BEGIN (RSA|OPENSSH) PRIVATE KEY|REPOSITORY_URL|YOUR_ACCOUNT' \
  "${ROOT_DIR}" --exclude='release-check.sh' --exclude='.git' --exclude-dir='.git' >/tmp/firm-release-secrets.txt; then
  echo "Possible private path, credential, or placeholder:" >&2
  cat /tmp/firm-release-secrets.txt >&2
  exit 1
fi

echo "Release check passed."
