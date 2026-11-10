"""Select the existing legacy fixture credential from a mixed webhook registry."""
import json
import os
import sys


def fixture_secret(raw: str, project_id: int) -> str:
    if not raw or project_id < 1:
        raise ValueError('GitLab fixture configuration is incomplete')
    if not raw.lstrip().startswith(('{', '[')):
        return raw
    try:
        registry = json.loads(raw)
    except ValueError:
        raise ValueError('Invalid GitLab webhook registry') from None
    if (
        not isinstance(registry, dict)
        or set(registry) != {'version', 'legacy_token', 'projects'}
        or type(registry['version']) is not int
        or registry['version'] != 1
        or not isinstance(registry['legacy_token'], str)
        or not registry['legacy_token']
        or not isinstance(registry['projects'], list)
        or any(not isinstance(row, dict) or type(row.get('project_id')) is not int for row in registry['projects'])
    ):
        raise ValueError('Legacy fixture requires a valid mixed GitLab registry')
    if any(row['project_id'] == project_id for row in registry['projects']):
        raise ValueError('Registered Product requires native human event verification; legacy synthetic fixtures cannot authenticate it')
    return registry['legacy_token']


if __name__ == '__main__':
    print(fixture_secret(os.environ['GITLAB_WEBHOOK_REGISTRY'], int(sys.argv[1])))
