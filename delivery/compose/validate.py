"""Validate tracked deployment manifests, including secondary environments."""
from pathlib import Path
import subprocess


def main():
    files = subprocess.check_output(['git', 'ls-files', '-z'], text=True).split('\0')
    manifests = sorted(path for path in map(Path, files) if path.suffix in {'.yml', '.yaml'}
                       and path.stem.split('.')[0] in {'compose', 'docker-compose'})
    if not manifests:
        raise SystemExit('No tracked Compose manifests were found')
    for path in manifests:
        print(f'Validating {path}', flush=True)
        subprocess.run(['docker', 'compose', '--project-name', 'delivery-check', '-f', str(path),
                        'config', '--no-interpolate', '--no-env-resolution', '--quiet'], check=True)


if __name__ == '__main__':
    main()
