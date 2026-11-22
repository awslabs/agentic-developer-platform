#!/usr/bin/env bash
# stage-personas.sh — Assembles personas and skills from source trees into
# flat staging directories for the agent worker image.
#
# Usage: stage-personas.sh <source_root> <stage_root>
#
# Source layout expected:
#   <source_root>/agent-factory/personas/*.md
#   <source_root>/agent-factory/skills/<skill>/SKILL.md          — core platform-wide skills
#   <source_root>/domain-apps/<domain>/agent/personas/*.md
#   <source_root>/domain-apps/<domain>/agent/skills/<skill>/SKILL.md
#
# Output:
#   <stage_root>/personas/*.md        — all persona files (flat)
#   <stage_root>/skills/<name>/...    — all skill directories
#
# Precedence: core skills are staged first, then domain skills — so a domain
# skill with the same name overrides the core one (mirrors persona precedence).

set -euo pipefail

SOURCE_ROOT="${1:?Usage: stage-personas.sh <source_root> <stage_root>}"
STAGE_ROOT="${2:?Usage: stage-personas.sh <source_root> <stage_root>}"

mkdir -p "${STAGE_ROOT}/personas" "${STAGE_ROOT}/skills" "${STAGE_ROOT}/requirements"

if [ "${REQUIRED_DOMAIN_ASSETS:-core-domain-assets}" != core-domain-assets ]; then
    for asset in \
        package-manifest.json \
        personas/superplane-operator.md \
        skills/skypilot/SKILL.md \
        skills/skypilot/scripts/capacity_task.py \
        skills/skypilot/references/eks-hybrid.md \
        skills/skypilot/references/model-workload.json; do
        if [ ! -s "${SOURCE_ROOT}/domain-apps/superplane/agent/${asset}" ]; then
            echo "[stage] Required Superplane asset missing: ${asset}" >&2
            exit 1
        fi
    done
fi

# --- Stage core agent-factory personas ---
# Copy the top-level persona *.md files AND any persona subdirectories (e.g.
# `codex-distilled/`, issue #2891) recursively, so nested persona filesets reach
# the staged tree — a flat `*.md` glob would silently drop them.
CORE_PERSONAS="${SOURCE_ROOT}/agent-factory/personas"
if [ -d "${CORE_PERSONAS}" ]; then
    cp -f "${CORE_PERSONAS}"/*.md "${STAGE_ROOT}/personas/" 2>/dev/null || true
    for sub in "${CORE_PERSONAS}"/*/; do
        [ -d "${sub}" ] || continue
        cp -rf "${sub}" "${STAGE_ROOT}/personas/$(basename "${sub}")"
    done
    echo "[stage] Copied core personas from ${CORE_PERSONAS}"
fi

# --- Stage core agent-factory skills (platform-wide, available to every persona) ---
# Placed BEFORE the domain loop so a domain skill of the same name wins.
CORE_SKILLS="${SOURCE_ROOT}/agent-factory/skills"
if [ -d "${CORE_SKILLS}" ]; then
    for skill_dir in "${CORE_SKILLS}"/*/; do
        [ -d "${skill_dir}" ] || continue
        skill_name=$(basename "${skill_dir}")
        # Replace any existing target so a later domain skill of the same name
        # cleanly overrides (plain `cp -rf` into an existing dir would nest).
        rm -rf "${STAGE_ROOT}/skills/${skill_name}"
        cp -rf "${skill_dir}" "${STAGE_ROOT}/skills/${skill_name}"
        echo "[stage] Copied core skill: ${skill_name}"
    done
fi

# --- Stage domain-app personas and skills ---
if [ -d "${SOURCE_ROOT}/domain-apps" ]; then
    for domain_dir in "${SOURCE_ROOT}/domain-apps"/*/; do
        domain=$(basename "${domain_dir}")

        # Each domain owns the dependencies needed by its hosted skills.
        if [ -f "${domain_dir}agent/requirements.txt" ]; then
            cp -f "${domain_dir}agent/requirements.txt" "${STAGE_ROOT}/requirements/${domain}.txt"
        fi

        # Personas
        domain_personas="${domain_dir}agent/personas"
        if [ -d "${domain_personas}" ]; then
            cp -f "${domain_personas}"/*.md "${STAGE_ROOT}/personas/" 2>/dev/null || true
            echo "[stage] Copied personas from domain: ${domain}"
        fi

        # Skills
        domain_skills="${domain_dir}agent/skills"
        if [ -d "${domain_skills}" ]; then
            for skill_dir in "${domain_skills}"/*/; do
                [ -d "${skill_dir}" ] || continue
                skill_name=$(basename "${skill_dir}")
                # Replace any existing target (e.g. a core skill of the same
                # name) so domain skills win — matches persona precedence.
                rm -rf "${STAGE_ROOT}/skills/${skill_name}"
                cp -rf "${skill_dir}" "${STAGE_ROOT}/skills/${skill_name}"
                echo "[stage] Copied skill: ${domain}/${skill_name}"
            done
        fi
    done
fi

# --- Summary ---
persona_count=$(find "${STAGE_ROOT}/personas" -name "*.md" | wc -l)
skill_count=$(find "${STAGE_ROOT}/skills" -mindepth 1 -maxdepth 1 -type d | wc -l)
echo "[stage] Done: ${persona_count} personas, ${skill_count} skills staged"
