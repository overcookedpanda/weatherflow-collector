#!/usr/bin/env bash
# Writes a Trivy JSON report to the GitHub run summary as tables: what blocks
# the gate, what .trivyignore accepts, what has no fix yet and what is fixable
# below the gate. Never fails the job: the gate step decides pass or fail.
#
# Usage: trivy-summary.sh REPORT.json TITLE [GATE_SEVERITIES]
# The report needs --format json and, to list accepted findings,
# TRIVY_SHOW_SUPPRESSED=true.
set -uo pipefail

report=$1
title=$2
gate=${3:-HIGH,CRITICAL}
out=${GITHUB_STEP_SUMMARY:-/dev/stdout}

if [[ ! -s "$report" ]]; then
  printf '### Trivy: %s\n\nNo report: the scan did not run.\n\n' "$title" >> "$out"
  exit 0
fi

jq -r --arg title "$title" --arg gate "$gate" '
  def esc: tostring | gsub("\\|"; "\\|") | gsub("\n"; " ");
  def sevrank: {"CRITICAL":0,"HIGH":1,"MEDIUM":2,"LOW":3,"UNKNOWN":4}[.] // 5;
  ($gate | split(",")) as $gates
  | [.Results[]? | .Target as $t | .Vulnerabilities[]? + {Target: $t}] as $vulns
  | [.Results[]? | .ExperimentalModifiedFindings[]?
      | select(.Type == "vulnerability")
      | .Finding + {Source: .Source, Statement: (.Statement // "")}] as $accepted
  # One row per CVE and version pair, with the packages it hits joined.
  | def rows($list):
      $list
      | group_by([.VulnerabilityID, .InstalledVersion, (.FixedVersion // "")])
      | map(.[0] + {Pkgs: (map(.PkgName) | unique | join(", "))})
      | sort_by([(.Severity | sevrank), .VulnerabilityID]);
    def link: "[\(.VulnerabilityID)](\(.PrimaryURL // ("https://avd.aquasec.com/nvd/" + (.VulnerabilityID | ascii_downcase))))";
    ($vulns | map(select((.FixedVersion // "") != "" and (.Severity as $s | $gates | index($s))))) as $blocking
  | ($vulns | map(select((.FixedVersion // "") == ""))) as $nofix
  | ($vulns | map(select((.FixedVersion // "") != "" and (.Severity as $s | $gates | index($s) | not)))) as $below
  | "### Trivy: \($title)",
    "",
    "Gate: fails on \($gate) findings that have a fix and are not in `.trivyignore`.",
    "",
    "| Blocking the gate | Accepted in .trivyignore | No fix yet | Fixable, below the gate |",
    "|---|---|---|---|",
    "| \(rows($blocking) | length) | \(rows($accepted) | length) | \(rows($nofix) | length) | \(rows($below) | length) |",
    "",
    (if ($blocking | length) > 0 then
      "#### Blocking the gate",
      "",
      "| CVE | Severity | Packages | Installed | Fixed in | Title |",
      "|---|---|---|---|---|---|",
      (rows($blocking)[] | "| \(link) | \(.Severity) | \(.Pkgs | esc) | \(.InstalledVersion | esc) | \(.FixedVersion | esc) | \(.Title // "" | esc) |"),
      ""
    else "No findings block the gate.", "" end),
    (if ($accepted | length) > 0 then
      "#### Accepted in .trivyignore",
      "",
      "Reasons and expiry dates are in `.trivyignore`.",
      "",
      "| CVE | Severity | Packages | Installed | Fixed in |",
      "|---|---|---|---|---|",
      (rows($accepted)[] | "| \(link) | \(.Severity) | \(.Pkgs | esc) | \(.InstalledVersion | esc) | \(.FixedVersion // "none" | esc) |"),
      ""
    else empty end),
    (if ($nofix | length) > 0 then
      "<details><summary>No fix available yet (\(rows($nofix) | length))</summary>",
      "",
      "| CVE | Severity | Packages | Installed | Status |",
      "|---|---|---|---|---|",
      (rows($nofix)[] | "| \(link) | \(.Severity) | \(.Pkgs | esc) | \(.InstalledVersion | esc) | \(.Status // "affected" | esc) |"),
      "",
      "</details>",
      ""
    else empty end),
    (if ($below | length) > 0 then
      "<details><summary>Fixable, below the gate (\(rows($below) | length))</summary>",
      "",
      "| CVE | Severity | Packages | Installed | Fixed in |",
      "|---|---|---|---|---|",
      (rows($below)[] | "| \(link) | \(.Severity) | \(.Pkgs | esc) | \(.InstalledVersion | esc) | \(.FixedVersion | esc) |"),
      "",
      "</details>",
      ""
    else empty end)
' "$report" >> "$out" || printf '### Trivy: %s\n\nCould not read the report.\n\n' "$title" >> "$out"
