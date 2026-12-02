#!/usr/bin/env bash
# The release gate's image check for one chart: every image its values pin by digest must be signed by the release
# workflow packaging/<chart>/release.env names (its full identity, since the chart is released from another repository
# than the images), and the repository's OpenVEX gate (scripts/security/vex.py) must pass its Trivy scan: every HIGH or
# CRITICAL finding, fixed or not, fails the release unless a reviewed not-affected statement in
# security/vex/<artifact>.openvex.json covers it, and an unfixed finding stays visible in the release summary
# (docs/security/vulnerability-not-affected.md; issue 9585). The artifact is the image repository's last path segment.
#
#   gate.sh <chart>
set -euo pipefail
export BASH_COMPAT=50

chart=${1:?usage: gate.sh <chart>}
REPO=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)
# shellcheck source=/dev/null
source "$REPO/packaging/$chart/release.env"

images=$(yq -r '.. | select(type == "!!map" and has("repository") and has("digest")) | .repository + ":" + .tag + "@" + .digest' \
  "$REPO/packaging/$chart/helm/values.yaml")
[[ -n $images ]] || { echo "packaging/$chart/helm/values.yaml pins no image" >&2; exit 1; }
work=$(mktemp -d "${RUNNER_TEMP:-${TMPDIR:-/tmp}}/chart-gate.XXXXXX")
trap 'rm -rf "$work"' EXIT
for image in $images; do
  repository=${image%%:*} tag=${image#*:} digest=${image##*@}
  tag=${tag%@*}
  signer=
  for entry in "${IMAGE_SIGNERS[@]}"; do [[ ${entry%%=*} == "$repository" ]] && signer=${entry#*=}; done
  [[ -n $signer ]] || { echo "$repository has no signer in packaging/$chart/release.env" >&2; exit 1; }
  cosign verify "$repository@$digest" --certificate-identity "$signer$tag" \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com >/dev/null
  artifact=${repository##*/}
  report="$work/$artifact.json"
  trivy image --quiet --scanners vuln --severity HIGH,CRITICAL --format json --output "$report" "$repository@$digest"
  # Every result type the scan reports is gated: a chart image has no type whose findings may pass unreviewed.
  fail_types=()
  while IFS= read -r type; do [[ -n $type ]] && fail_types+=(--fail-type "$type"); done \
    < <(python3 -c 'import json, sys; print("\n".join(sorted({r.get("Type", "?") for r in json.load(open(sys.argv[1])).get("Results") or []})))' "$report")
  ((${#fail_types[@]})) || fail_types=(--fail-type none)
  python3 "$REPO/scripts/security/vex.py" gate --report "$report" --vex "$REPO/security/vex/$artifact.openvex.json" \
    --artifact "$artifact" "${fail_types[@]}" --summary "${GITHUB_STEP_SUMMARY:-/dev/null}"
  echo "$repository@$digest: signed by $signer$tag; every HIGH or CRITICAL finding is covered by a reviewed record"
done
