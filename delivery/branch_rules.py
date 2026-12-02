"""Install the repository-specific protections without changing inherited organization rules."""
import argparse
import base64
import json
import re
import subprocess


def api(path, method='GET', payload=None):
    args = ['gh', 'api', '--method', method, path]
    if payload is not None:
        args.extend(['--input', '-'])
    response = subprocess.run(args, input=json.dumps(payload) if payload is not None else None,
                              capture_output=True, text=True, check=True)
    return json.loads(response.stdout) if response.stdout.strip() else None


def rulesets(config, publisher, renovate, checks_app):
    def rule(name, target, refs, rules, writers=()):
        return {'name': 'Delivery - ' + name, 'target': target, 'enforcement': 'active',
                'conditions': {'ref_name': {'include': refs, 'exclude': []}}, 'rules': rules,
                'bypass_actors': [{'actor_id': actor, 'actor_type': 'Integration', 'bypass_mode': 'always'} for actor in writers]}
    permanent = ['refs/heads/main', 'refs/heads/dev']
    for branch in ('main', 'dev'):
        checks = [{'context': job, 'integration_id': checks_app} for job in sorted(config['checks'])]
        checks.append({'context': 'delivery/' + branch, 'integration_id': publisher})
        yield rule(branch, 'branch', ['refs/heads/' + branch], [
            {'type': 'deletion'}, {'type': 'non_fast_forward'},
            {'type': 'pull_request', 'parameters': {'required_approving_review_count': 0,
             'dismiss_stale_reviews_on_push': True, 'require_code_owner_review': False,
             'require_last_push_approval': False, 'required_review_thread_resolution': True,
             'allowed_merge_methods': ['squash', 'merge']}},
            {'type': 'required_status_checks', 'parameters': {'required_status_checks': checks,
             'strict_required_status_checks_policy': True, 'do_not_enforce_on_create': True}}])
    yield rule('permanent branch writer', 'branch', permanent, [{'type': 'update'}], [publisher])
    yield rule('Renovate branches', 'branch', ['refs/heads/renovate/**/*'], [{'type': 'creation'}, {'type': 'update'}], [renovate])
    if config['profile'] != 'compose':
        yield rule('tag publisher', 'tag', ['~ALL'], [{'type': 'creation'}], [publisher])
        yield rule('immutable tags', 'tag', ['~ALL'], [{'type': 'deletion'}, {'type': 'update'}])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('repository', help='OWNER/REPOSITORY')
    parser.add_argument('--delivery-app-id', type=int, required=True)
    parser.add_argument('--renovate-app-id', type=int, required=True)
    parser.add_argument('--checks-app-id', type=int, required=True)
    parser.add_argument('--apply', action='store_true', help='Write only these named rulesets')
    args = parser.parse_args()
    if not re.fullmatch(r'[\w.-]+/[\w.-]+', args.repository) or any(x <= 0 for x in (
            args.delivery_app_id, args.renovate_app_id, args.checks_app_id)):
        parser.error('Supply a repository and positive GitHub App IDs')
    root = 'repos/' + args.repository
    file = api(root + '/contents/.github/delivery.json?ref=main')
    config = json.loads(base64.b64decode(file['content']))
    existing = {}
    for page in range(1, 1000):
        rows = api(f'{root}/rulesets?includes_parents=false&per_page=100&page={page}')
        existing.update({r['name']: r['id'] for r in rows if r.get('source_type') == 'Repository'})
        if len(rows) < 100:
            break
    for spec in rulesets(config, args.delivery_app_id, args.renovate_app_id, args.checks_app_id):
        name = spec['name']
        if not args.apply:
            print(json.dumps(spec, indent=2))
        elif name in existing:
            api(f"{root}/rulesets/{existing[name]}", 'PUT', spec)
            print('Updated', name)
        else:
            api(root + '/rulesets', 'POST', spec)
            print('Created', name)


if __name__ == '__main__':
    main()
