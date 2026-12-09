#!/usr/bin/env python3
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""Apply the repository's OpenVEX "not affected" records (security/vex/) to a scan, and check they still apply.

Process: docs/security/vulnerability-not-affected.md.

  gate --report TRIVY.json --vex FILE --artifact NAME --fail-type TYPE [--fail-type TYPE] [--summary FILE] [--today D]
      Fail when a HIGH or CRITICAL finding of a gated Trivy result type (e.g. dotnet-core) is covered by no record.
      Every other finding is counted in the summary without failing. A record covers nothing from the day after its
      review_by (status_notes `review_by=YYYY-MM-DD`): an expired decision blocks like no decision. --today (UTC date,
      default the current one) is the day the gate judges.
  due --vex-dir DIR --within DAYS [--today D]
      Print one JSON line per record whose review_by is at most DAYS days away, or already past: the re-reviews due.
  shipped --vex FILE --artifact NAME --bin DIR
      Fail when a record names a NuGet component version that no DIR/*.deps.json ships any more.

A record covers a finding only when all of these match: the vulnerability ID, the product (pkg:oci/NAME) and the
finding's exact package URL, version included, as one of the product's subcomponents. Trivy applies the same records
natively (--vex) to a published image; a PR candidate has no registry digest, which Trivy needs to match an image
product, so this gate applies them itself.
"""
import argparse
import collections
import datetime
import json
import pathlib
import re
import sys

GATED_SEVERITIES = {'HIGH', 'CRITICAL'}


def review_by(statement):
    """The statement's review date from status_notes `review_by=YYYY-MM-DD`, or None when it has none."""
    match = re.search(r'(?:^|[;\s])review_by=(\d{4}-\d{2}-\d{2})\b', statement.get('status_notes') or '')
    return datetime.date.fromisoformat(match.group(1)) if match else None


def expired(statement, today):
    """True from the day after review_by. A statement without one never expires here (the contract test requires one)."""
    date = review_by(statement)
    return today is not None and date is not None and today > date


def statements(vex_path, artifact, today=None, lapsed=None):
    """(vulnerability ID, subcomponent purl) -> statement, for not_affected statements about this artifact.

    With `today`, a statement past its review_by covers nothing; its keys go to `lapsed` (a dict) when given."""
    covered = {}
    # An artifact with no reviewed decision has no file: nothing is covered, so the gate fails every gated finding.
    if not pathlib.Path(vex_path).exists():
        return covered
    for statement in json.loads(pathlib.Path(vex_path).read_text())['statements']:
        if statement.get('status') != 'not_affected':
            continue
        target = covered
        if expired(statement, today):
            if lapsed is None:
                continue
            target = lapsed
        names = {statement['vulnerability']['name'], *statement['vulnerability'].get('aliases', [])}
        for product in statement['products']:
            if product['@id'].split('?')[0] != f'pkg:oci/{artifact}':
                continue
            for component in product.get('subcomponents', []):
                for name in names:
                    target[(name, component['@id'])] = statement
    return covered


def gate(args):
    lapsed = {}
    covered = statements(args.vex, args.artifact, today=args.today, lapsed=lapsed)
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
    if lapsed:
        lines += ['', f'### Records past their review date on {args.today} (cover nothing)', '',
                  '| Vulnerability | Package | review_by |', '| --- | --- | --- |']
        lines += [f'| {v} | {p} | {review_by(s)} |' for (v, p), s in sorted(lapsed.items())]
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


def due(args):
    horizon = args.today + datetime.timedelta(days=args.within)
    for path in sorted(pathlib.Path(args.vex_dir).glob('*.openvex.json')):
        for statement in json.loads(path.read_text())['statements']:
            date = review_by(statement)
            if statement.get('status') != 'not_affected' or date is None or date > horizon:
                continue
            print(json.dumps({'file': path.as_posix(), 'vulnerability': statement['vulnerability']['name'],
                              'products': [product['@id'].split('?')[0] for product in statement['products']],
                              'review_by': date.isoformat(), 'days_left': (date - args.today).days}))
    return 0


def utc_today():
    return datetime.datetime.now(datetime.timezone.utc).date()


def main(argv):
    parser = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    commands = parser.add_subparsers(dest='command', required=True)
    gate_parser = commands.add_parser('gate')
    gate_parser.add_argument('--report', required=True)
    gate_parser.add_argument('--vex', required=True)
    gate_parser.add_argument('--artifact', required=True)
    gate_parser.add_argument('--fail-type', action='append', required=True)
    gate_parser.add_argument('--summary')
    gate_parser.add_argument('--today', type=datetime.date.fromisoformat, default=utc_today())
    due_parser = commands.add_parser('due')
    due_parser.add_argument('--vex-dir', required=True)
    due_parser.add_argument('--within', type=int, required=True)
    due_parser.add_argument('--today', type=datetime.date.fromisoformat, default=utc_today())
    shipped_parser = commands.add_parser('shipped')
    shipped_parser.add_argument('--vex', required=True)
    shipped_parser.add_argument('--artifact', required=True)
    shipped_parser.add_argument('--bin', required=True)
    args = parser.parse_args(argv)
    return {'gate': gate, 'due': due, 'shipped': shipped}[args.command](args)


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
