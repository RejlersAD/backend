"""Which code built a proposal: git commit, uncommitted changes, and a stale-process check.

Q-102142 V25 was built by a worker that had started before the generator was edited, so the PDF
showed none of the fixes. Every build now records the commit and a "dirty" flag in the PDF
metadata, and reports when engine files changed after the building process started (the process
is running older code than the working tree and must be restarted).
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent          # backend/
ENGINE_PATHS = ('proposal_engine', 'apps/sales')
SOURCE_SUFFIXES = ('.py', '.yaml', '.yml', '.docx', '.html', '.css')


def _git(*args, timeout=60):
    try:
        # Read-only: no index refresh, so a slow or timed-out call never leaves .git/index.lock behind.
        result = subprocess.run(['git', '--no-optional-locks', *args], cwd=ROOT, capture_output=True, text=True,
                                timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return result


def process_started():
    """Start time (epoch seconds) of this process, or None when it cannot be read."""
    try:
        ticks = int(Path(f'/proc/{os.getpid()}/stat').read_text().rsplit(')', 1)[1].split()[19])
        boot = next(int(line.split()[1]) for line in Path('/proc/stat').read_text().splitlines()
                    if line.startswith('btime '))
        return boot + ticks / os.sysconf('SC_CLK_TCK')
    except (OSError, ValueError, IndexError, StopIteration, AttributeError):
        return None


def changed_since(started, root=ROOT, paths=ENGINE_PATHS):
    """Engine source files modified after `started`, newest first (relative paths)."""
    changed = []
    for base in paths:
        for path in (root / base).rglob('*'):
            if path.suffix in SOURCE_SUFFIXES and '__pycache__' not in path.parts and 'tests' not in path.parts:
                try:
                    modified = path.stat().st_mtime
                except OSError:
                    continue
                if modified > started:
                    changed.append((modified, path.relative_to(root).as_posix()))
    return [name for _, name in sorted(changed, reverse=True)]


def code_identity():
    """{'commit', 'dirty', 'process_started', 'stale_files'} for the code building this proposal."""
    head = _git('rev-parse', 'HEAD', timeout=20)
    commit = head.stdout.strip() if head is not None and head.returncode == 0 else 'unknown'
    diff = _git('diff', '--quiet', 'HEAD', '--', *ENGINE_PATHS)
    untracked = _git('ls-files', '--others', '--exclude-standard', '--', *ENGINE_PATHS)
    if diff is None or diff.returncode not in (0, 1) or untracked is None:
        dirty = 'unknown'
    else:
        dirty = diff.returncode == 1 or bool(untracked.stdout.strip())
    started = process_started()
    return {'commit': commit, 'dirty': dirty,
            'process_started': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(started)) if started else 'unknown',
            'stale_files': changed_since(started)[:20] if started else []}


def pdf_keywords(identity):
    """The identity as PDF keywords, e.g. 'proposal_engine; commit=9540189c…; dirty=true'."""
    if not identity:
        return ''
    dirty = identity.get('dirty')
    flag = str(dirty).lower() if isinstance(dirty, bool) else 'unknown'
    stale = '; stale=true' if identity.get('stale_files') else ''
    return f"proposal_engine; commit={identity.get('commit', 'unknown')}; dirty={flag}{stale}"
