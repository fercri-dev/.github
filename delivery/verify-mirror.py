"""Compare branch and tag object IDs before moving the writable origin to Gitea."""
import argparse
import subprocess


def refs(remote):
    result = subprocess.run(['git', 'ls-remote', '--refs', '--heads', '--tags', '--', remote],
                            capture_output=True, text=True, check=True)
    return {name: sha for sha, name in (line.split('\t', 1) for line in result.stdout.splitlines())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('source')
    parser.add_argument('destination')
    args = parser.parse_args()
    source, destination = refs(args.source), refs(args.destination)
    for branch in ('refs/heads/main', 'refs/heads/dev'):
        if branch not in source:
            raise SystemExit(f'Source is missing {branch}')
    mismatches = [ref for ref in sorted(source.keys() | destination.keys()) if source.get(ref) != destination.get(ref)]
    for ref in mismatches:
        print(f'{ref}: {source.get(ref, "missing")} -> {destination.get(ref, "missing")}')
    if mismatches:
        raise SystemExit(1)
    print(f'{len(source)} branch and tag refs match.')


if __name__ == '__main__':
    main()
