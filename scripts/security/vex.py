#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Apply the repository's OpenVEX "not affected" records (security/vex/) to a scan, and check they still apply.

Process: docs/security/vulnerability-not-affected.md.

  gate --report TRIVY.json --vex FILE --artifact NAME --fail-type TYPE [--fail-type TYPE] [--summary FILE]
      Fail when a HIGH or CRITICAL finding of a gated Trivy result type (e.g. dotnet-core) is covered by no record.
      Every other finding is counted in the summary without failing.
  shipped --vex FILE --artifact NAME --bin DIR
      Fail when a record names a NuGet component version that no DIR/*.deps.json ships any more.

A record covers a finding only when all of these match: the vulnerability ID, the product (pkg:oci/NAME) and the
finding's exact package URL, version included, as one of the product's subcomponents. Trivy applies the same records
natively (--vex) to a published image; a PR candidate has no registry digest, which Trivy needs to match an image
product, so this gate applies them itself.
"""
import argparse
import collections
import json
import pathlib
import sys

GATED_SEVERITIES = {'HIGH', 'CRITICAL'}


def statements(vex_path, artifact):
    """(vulnerability ID, subcomponent purl) -> statement, for not_affected statements about this artifact."""
    covered = {}
    # An artifact with no reviewed decision has no file: nothing is covered, so the gate fails every gated finding.
    if not pathlib.Path(vex_path).exists():
        return covered
    for statement in json.loads(pathlib.Path(vex_path).read_text())['statements']:
        if statement.get('status') != 'not_affected':
            continue
        names = {statement['vulnerability']['name'], *statement['vulnerability'].get('aliases', [])}
        for product in statement['products']:
            if product['@id'].split('?')[0] != f'pkg:oci/{artifact}':
                continue
            for component in product.get('subcomponents', []):
                for name in names:
                    covered[(name, component['@id'])] = statement
    return covered


def gate(args):
    covered = statements(args.vex, args.artifact)
    report = json.loads(pathlib.Path(args.report).read_text())
    counts = collections.Counter()
    uncovered, accepted, used = [], [], set()
    for result in report.get('Results') or []:
        kind = result.get('Type', '?')
        for finding in result.get('ExperimentalModifiedFindings') or []:
            counts[(kind, 'not_affected (Trivy)')] += 1
        for vuln in result.get('Vulnerabilities') or []:
            if vuln.get('Severity') not in GATED_SEVERITIES:
                continue
            key = (vuln['VulnerabilityID'], (vuln.get('PkgIdentifier') or {}).get('PURL'))
            if key in covered:
                used.add(key)
                counts[(kind, 'not_affected')] += 1
                accepted.append((result.get('Target', ''), key, covered[key]))
            elif kind in args.fail_type:
                counts[(kind, 'FAIL')] += 1
                uncovered.append((result.get('Target', ''), key, vuln.get('Severity'), vuln.get('FixedVersion', '')))
            else:
                counts[(kind, 'reported')] += 1

    lines = [f'## Vulnerability gate: {args.artifact}', '',
             f'Gated types: {", ".join(sorted(args.fail_type))}. HIGH and CRITICAL only.', '',
             '| Type | Outcome | Findings |', '| --- | --- | ---: |']
    lines += [f'| {kind} | {outcome} | {n} |' for (kind, outcome), n in sorted(counts.items())]
    if uncovered:
        lines += ['', '### Not covered by a not-affected record (fails)', '',
                  '| Target | Vulnerability | Package | Severity | Fixed in |', '| --- | --- | --- | --- | --- |']
        lines += [f'| {t} | {v} | {p} | {s} | {f} |' for t, (v, p), s, f in uncovered]
    if accepted:
        lines += ['', '### Covered by not-affected records', '', '| Target | Vulnerability | Package | Justification |',
                  '| --- | --- | --- | --- |']
        lines += [f'| {t} | {v} | {p} | {s["justification"]} |' for t, (v, p), s in accepted]
    stale = sorted(set(covered) - used)
    if stale:
        lines += ['', '### Records that matched nothing in this scan', '']
        lines += [f'- {v} {p}' for v, p in stale]
    summary = '\n'.join(lines) + '\n'
    if args.summary:
        with open(args.summary, 'a') as handle:
            handle.write(summary)
    print(summary)
    if uncovered:
        print(f'{len(uncovered)} gated finding(s) have no not-affected record: upgrade, or record a reviewed decision '
              f'(docs/security/vulnerability-not-affected.md)', file=sys.stderr)
        return 1
    return 0


def shipped(args):
    libraries = set()
    for path in pathlib.Path(args.bin).glob('*.deps.json'):
        for key in json.loads(path.read_text()).get('libraries', {}):
            name, _, version = key.partition('/')
            libraries.add((name.removeprefix('runtimepack.'), version))
    missing = []
    for _, purl in statements(args.vex, args.artifact):
        if not purl.startswith('pkg:nuget/'):
            continue
        name, _, version = purl.removeprefix('pkg:nuget/').partition('@')
        if (name, version) not in libraries:
            missing.append(f'{name}@{version}')
    if missing:
        print(f'{args.vex} names {", ".join(sorted(set(missing)))}, which {args.bin} no longer ships: '
              'delete or re-review those statements', file=sys.stderr)
        return 1
    print(f'PASS every {args.artifact} not-affected record names a component version the image ships')
    return 0


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    commands = parser.add_subparsers(dest='command', required=True)
    gate_parser = commands.add_parser('gate')
    gate_parser.add_argument('--report', required=True)
    gate_parser.add_argument('--vex', required=True)
    gate_parser.add_argument('--artifact', required=True)
    gate_parser.add_argument('--fail-type', action='append', required=True)
    gate_parser.add_argument('--summary')
    shipped_parser = commands.add_parser('shipped')
    shipped_parser.add_argument('--vex', required=True)
    shipped_parser.add_argument('--artifact', required=True)
    shipped_parser.add_argument('--bin', required=True)
    args = parser.parse_args(argv)
    return gate(args) if args.command == 'gate' else shipped(args)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
