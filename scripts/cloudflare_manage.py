"""Run Django commands against the PostgreSQL/R2 configuration in .dev.vars."""

import os
from pathlib import Path
import sys
import tomllib

from dotenv import load_dotenv


def main():
    project_root = Path(__file__).resolve().parent.parent
    load_dotenv(project_root / '.dev.vars')
    with (project_root / 'wrangler.toml').open('rb') as config_file:
        for name, value in tomllib.load(config_file).get('vars', {}).items():
            os.environ.setdefault(name, str(value))

    # Always target the strict production settings, even from a development shell.
    os.environ['DJANGO_SETTINGS_MODULE'] = 'inventory_system.settings_cloudflare'
    sys.path.insert(0, str(project_root))
    from django.core.management import execute_from_command_line
    execute_from_command_line([str(project_root / 'manage.py'), *sys.argv[1:]])


if __name__ == '__main__':
    main()
