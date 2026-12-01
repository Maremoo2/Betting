"""Execute the workflow's actual shell guard with isolated API responses."""
import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = ROOT / '.github/workflows/core-003-shadow-pilot.yml'
BASH = shutil.which('bash') or (
    'C:/Program Files/Git/bin/bash.exe'
    if Path('C:/Program Files/Git/bin/bash.exe').is_file() else None
)


@pytest.mark.skipif(BASH is None, reason='Bash is required to execute the actual workflow guard')
@pytest.mark.parametrize('remaining,required,allowed', [
    ('99', 1, False), ('100', 1, False), ('101', 1, True),
    ('307', 208, False), ('308', 208, True),
    ('0', 1, False), ('unknown', 1, False), ('', 1, False),
])
def test_history_yields_budget_to_live_state(remaining, required, allowed):
    source = WORKFLOW.read_text(encoding='utf-8')
    guard = source.split('          github_history_budget() {', 1)[1]
    guard = 'github_history_budget() {' + guard.split('          # A fully paginated', 1)[0]
    script = (
        'gh() { printf "%s" "$TEST_REMAINING"; }\n' + guard
        + f'\nif github_history_budget {required}; then echo HISTORY_READ; else echo DEFER; fi\n'
    )
    result = subprocess.run(
        [BASH, '--noprofile', '--norc'], input=script, text=True,
        capture_output=True, check=True, env={**os.environ, 'TEST_REMAINING': remaining},
    )
    assert result.stdout.strip() == ('HISTORY_READ' if allowed else 'DEFER')
    if not allowed:
        assert 'DEV011_API_BUDGET_RESERVED_FOR_LIVE_STATE' in result.stderr


@pytest.mark.skipif(BASH is None, reason='Bash is required to execute the actual workflow guard')
def test_unavailable_rate_status_never_allows_history():
    source = WORKFLOW.read_text(encoding='utf-8')
    guard = source.split('          github_history_budget() {', 1)[1]
    guard = 'github_history_budget() {' + guard.split('          # A fully paginated', 1)[0]
    result = subprocess.run(
        [BASH, '--noprofile', '--norc'],
        input='gh() { return 1; }\n' + guard + '\ngithub_history_budget 1\n',
        text=True, capture_output=True, check=False,
    )
    assert result.returncode == 1
    assert 'DEV011_API_BUDGET_UNVERIFIED' in result.stderr


def test_deferral_preserves_uncapped_original_validation_and_failure_status():
    source = WORKFLOW.read_text(encoding='utf-8')
    step = source.split('- name: Recover cumulative DEV-011 originals for scorecard only (NO BET)', 1)[1]
    step = step.split('\n      # Only historical', 1)[0]
    assert 'github_history_budget "$((inventory_pages + 1))"' in step
    assert step.count('if ! github_history_budget 1; then') == 2
    assert 'gh api --paginate --slurp' in step
    assert 'python -m hbi.dev011_coverage plan' in step
    assert 'python -m hbi.dev011_coverage finalize' in step
    assert 'sha256sum --check -' in step
    assert '"coverage_complete": False' in step
    assert '"status": "INCOMPLETE_ORIGINAL_COVERAGE"' in step


@pytest.mark.skipif(BASH is None, reason='Bash is required to execute the actual workflow step')
@pytest.mark.parametrize('remaining', [100, 307])
def test_full_step_defers_without_partial_inventory_or_false_success(tmp_path, remaining):
    source = WORKFLOW.read_text(encoding='utf-8')
    step = source.split('- name: Recover cumulative DEV-011 originals for scorecard only (NO BET)', 1)[1]
    step = step.split('        run: |\n', 1)[1].split('\n      # Only historical', 1)[0]
    script = textwrap.dedent(step)
    # A 20,672-artifact inventory, as observed on 2026-11-29, requires 207 pages.
    # Only the size probe is permitted at 307 remaining; neither case can start
    # full pagination or downloads while maintaining the live-state headroom.
    prelude = '''
    set -e
    python() { "$TEST_PYTHON" "$@"; }
    gh() {
      if [ "$2" = rate_limit ]; then printf '%s' "$TEST_REMAINING";
      elif [ "$2" = 'repos/TEST/TEST/actions/artifacts?per_page=1' ]; then echo 20672;
      else echo 'Unexpected history request' >&2; return 17; fi
    }
    '''
    result = subprocess.run(
        [BASH, '--noprofile', '--norc'], input=prelude + script,
        cwd=tmp_path, text=True, capture_output=True, check=True,
        env={**os.environ, 'TEST_REMAINING': str(remaining),
             'TEST_PYTHON': Path(sys.executable).as_posix(),
             'RUNNER_TEMP': tmp_path.as_posix(), 'GITHUB_REPOSITORY': 'TEST/TEST'},
    )
    manifest = json.loads((tmp_path/'dev011-coverage/manifest.json').read_bytes())
    assert manifest['coverage_complete'] is False
    assert manifest['status'] == 'INCOMPLETE_ORIGINAL_COVERAGE'
    assert manifest['selected_artifacts'] == []
    assert manifest['missing_originals'] == [
        {'reason': 'PAGINATED_GITHUB_INVENTORY_UNAVAILABLE'},
    ]
    assert 'DEV011_API_BUDGET_RESERVED_FOR_LIVE_STATE' in result.stderr
    assert 'Unexpected history request' not in result.stderr
