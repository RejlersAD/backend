"""Run the legend model fleet through MLflow. Local only: production reads the released files and never needs MLflow.

Run from the RADAI folder (needs Docker and `pip install mlflow`):

    python -m ai.legend_models.orchestrate status                 what is approved, in use and reachable
    python -m ai.legend_models.orchestrate run [--only valve]     train, test, record; releases nothing
    python -m ai.legend_models.orchestrate run --release          the same, and release what passes the gate
    python -m ai.legend_models.orchestrate rollback line_list 9   put an earlier version back (tag previous_version)

A released model is copied to ai/legend_models/data (local backend, after its next restart) and to
backend/ai/legend_models/data (production, after that is committed and deployed).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from . import config

ROOT = config.REPO_ROOT
IMAGE = os.environ.get('LEGEND_TRAIN_IMAGE', 'radai-backend_local')
SERVED = [ROOT / 'ai' / 'legend_models' / 'data', ROOT / 'backend' / 'ai' / 'legend_models' / 'data']


def _mlflow():
    # MLflow prints an emoji when a run ends; a Windows console that cannot show it fails the run.
    os.environ.setdefault('MLFLOW_SUPPRESS_PRINTING_URL_TO_STDOUT', 'true')
    os.environ.setdefault('MLFLOW_ENABLE_ARTIFACTS_PROGRESS_BAR', 'false')
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors='replace')
    import logging
    import mlflow
    logging.getLogger('mlflow').setLevel(logging.WARNING)
    mlflow.set_tracking_uri(os.environ.get('MLFLOW_TRACKING_URI', 'http://localhost:5000'))
    return mlflow, mlflow.MlflowClient()


def fingerprint(folder: Path) -> str:
    """Same model, same fingerprint; line endings changed by git do not count."""
    digest = hashlib.sha256()
    for path in sorted(p for p in folder.rglob('*') if p.is_file()):
        data = path.read_bytes()
        digest.update(path.relative_to(folder).as_posix().encode())
        digest.update(data.replace(b'\r\n', b'\n') if path.suffix == '.json' else data)
    return digest.hexdigest()[:16]


def release(key: str, source: Path) -> None:
    """Replace the served files one by one (OneDrive often holds the folder open), then drop files the model no longer has."""
    files = sorted(path.relative_to(source) for path in source.rglob('*') if path.is_file())
    for base in SERVED:
        target = base / key / config.EXPORT_DIRNAME
        for name in files:
            (target / name).parent.mkdir(parents=True, exist_ok=True)
            fresh = target / f'{name}.new'
            shutil.copyfile(source / name, fresh)
            for attempt in range(10):
                try:
                    fresh.replace(target / name)
                    break
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.5)
        for path in list(target.rglob('*')):
            if path.is_file() and path.relative_to(target) not in files:
                path.unlink()
        if fingerprint(target) != fingerprint(source):
            raise RuntimeError(f'{target} does not match the released model; run the command again.')


def champion(client, name: str):
    from mlflow.exceptions import MlflowException
    try:
        return client.get_model_version_by_alias(name, config.CHAMPION_ALIAS)
    except MlflowException as exc:
        if exc.error_code in ('RESOURCE_DOES_NOT_EXIST', 'INVALID_PARAMETER_VALUE'):
            return None
        raise


def drop_alias(client, name: str, alias: str) -> None:
    if alias in client.get_registered_model(name).aliases:
        client.delete_registered_model_alias(name, alias)


def register(client, name: str, run, artifact: str, folder: Path, score) -> str:
    version = client.create_model_version(name, f'{run.info.artifact_uri}/{artifact}', run.info.run_id, tags={
        'fingerprint': fingerprint(folder), 'score': str(score)})
    return version.version


def record(client, mlflow, row: dict, staging: Path, releasing: bool) -> None:
    """One nested MLflow run per model, then the registry: champion = approved and released, challenger = not yet."""
    key, name = row['key'], config.model_name(row['key'])
    new, current = staging / key / config.EXPORT_DIRNAME, SERVED[0] / key / config.EXPORT_DIRNAME
    decision = row['decision'] if releasing or row['decision'] != 'promote' else 'ready'
    with mlflow.start_run(run_name=key, nested=True, tags={'model': key, 'format': row['format'], 'decision': decision,
                                                           'reason': row['reason'], 'in_use_by_radai': str(key in config.IN_USE)}) as run:
        mlflow.log_params({f'hp_{k}': str(v)[:500] for k, v in config.MODEL_PARAMS.get(row['format'], {}).items()})
        mlflow.log_metrics({**{f'new_{k}': v for k, v in row['new'].items()},
                            **{f'current_{k}': v for k, v in (row['current'] or {}).items()}, **row['training'],
                            **{k: row[k] for k in ('score', 'current_score') if row[k] is not None}})
        mlflow.log_artifacts(str(new), config.EXPORT_DIRNAME)
        from mlflow.exceptions import MlflowException
        try:
            client.get_registered_model(name)
        except MlflowException:
            client.create_registered_model(name)
        for tag, value in (('format', row['format']), ('in_use_by_radai', str(key in config.IN_USE)), ('last_decision', decision)):
            client.set_registered_model_tag(name, tag, value)

        def save_in_use() -> str:
            """The version holding the model in use, registered now if MLflow never had it."""
            mark = fingerprint(current)
            for version in client.search_model_versions(f"name='{name}'"):
                if version.tags.get('fingerprint') == mark:
                    return version.version
            mlflow.log_artifacts(str(current), 'in_use')
            return register(client, name, run, 'in_use', current, row['current_score'])

        if decision == 'promote':
            if current.exists():
                client.set_registered_model_tag(name, 'previous_version', save_in_use())
            version = register(client, name, run, config.EXPORT_DIRNAME, new, row['score'])
            release(key, new)
            client.set_registered_model_alias(name, config.CHAMPION_ALIAS, version)
            drop_alias(client, name, config.CHALLENGER_ALIAS)
            return
        if decision == 'keep':  # make the registry's champion the model that is really in use
            client.set_registered_model_alias(name, config.CHAMPION_ALIAS, save_in_use())
            return
        version = register(client, name, run, config.EXPORT_DIRNAME, new, row['score'])
        client.set_registered_model_alias(name, config.CHALLENGER_ALIAS, version)
        if row['decision'] == 'block':
            drop_alias(client, name, config.CHAMPION_ALIAS)


def train(staging: Path, only: list[str] | None) -> dict:
    """Train in a throwaway container of the backend image; it can write only to the staging folder."""
    command = ['docker', 'run', '--rm', '--network', 'none', '--entrypoint', 'python', '-w', '/work',
               '-v', f'{ROOT / "ai"}:/work/ai:ro', '-v', f'{config.LEGENDS_DIR}:/work/Documents/Process/Legends:ro',
               '-v', f'{staging}:/staging', '-e', 'PYTHONDONTWRITEBYTECODE=1', IMAGE,
               '-W', 'ignore', '-m', 'ai.legend_models.train', '--out', '/staging', *(['--only', *only] if only else [])]
    code = subprocess.run(command, timeout=3600).returncode
    results = staging / 'results.json'
    if not results.exists():
        raise SystemExit(f'Training did not finish (exit code {code}). Nothing was released.')
    return json.loads(results.read_text(encoding='utf-8'))


def run(only: list[str] | None, releasing: bool) -> int:
    mlflow, client = _mlflow()
    if client.get_experiment_by_name(config.FLEET_EXPERIMENT) is None:
        # mlflow-artifacts: the server stores the files, so the web page and every client can open them.
        client.create_experiment(config.FLEET_EXPERIMENT, artifact_location=f'mlflow-artifacts:/{config.FLEET_EXPERIMENT}')
    mlflow.set_experiment(config.FLEET_EXPERIMENT)
    commit = subprocess.run(['git', '-C', str(ROOT / 'backend'), 'rev-parse', '--short', 'HEAD'], capture_output=True, text=True).stdout.strip()
    with tempfile.TemporaryDirectory(prefix='legend_') as folder:
        staging = Path(folder)
        result = train(staging, only)
        with mlflow.start_run(run_name='cycle', tags={'kind': 'cycle', 'released': str(releasing)}):
            mlflow.log_params({'backend_commit': commit, 'image': IMAGE, **result['environment'],
                               **{f'sha256_{name}': value for name, value in result['workbooks'].items()}})
            for row in result['models']:
                record(client, mlflow, row, staging, releasing)
            decisions = [row['decision'] for row in result['models']]
            mlflow.log_metrics({'approved': decisions.count('promote') + decisions.count('keep'),
                                'blocked': decisions.count('block'), 'failed': len(result['failures'])})
            mlflow.log_artifact(str(staging / 'results.json'))
    for failure in result['failures']:
        print('FAILED', failure['key'], failure['error'])
    return 1 if result['failures'] else 0


def rollback(key: str, version: str) -> int:
    mlflow, client = _mlflow()
    name = config.model_name(key)
    with tempfile.TemporaryDirectory(prefix='legend_') as folder:
        source = Path(mlflow.artifacts.download_artifacts(f'models:/{name}/{version}', dst_path=folder))
        if not (source / 'meta.json').exists():
            raise SystemExit(f'{name} version {version} has no model files.')
        release(key, source)
    client.set_registered_model_alias(name, config.CHAMPION_ALIAS, version)
    print(f'{name} version {version} is in place. Restart the local backend to load it.')
    return 0


def status() -> int:
    """Exit code 1 when a model RADAI uses is not the approved one, or the approved files cannot be opened."""
    mlflow, client = _mlflow()
    wrong = 0
    print(f'{"model":34}{"approved":10}{"score":8}{"files":10}{"local":10}{"production copy":17}used by RADAI')
    for model in client.search_registered_models("name LIKE 'legend_%'", max_results=1000):
        key = model.name.removeprefix('legend_')
        if model.tags.get('retired'):
            continue
        held, files, places = champion(client, model.name), '-', ['-', '-']
        if held:
            with tempfile.TemporaryDirectory(prefix='legend_') as folder:
                try:
                    stored = fingerprint(Path(mlflow.artifacts.download_artifacts(f'models:/{model.name}/{held.version}', dst_path=folder)))
                    files = 'ok'
                except Exception:  # noqa: BLE001 - reported in the table
                    stored, files = None, 'missing'
            served = [base / key / config.EXPORT_DIRNAME for base in SERVED]
            places = ['same' if path.exists() and fingerprint(path) == stored else 'DIFFERENT' for path in served]
        used = key in config.IN_USE
        wrong += used and (files != 'ok' or 'DIFFERENT' in places)
        print(f'{key:34}{"v" + str(held.version) if held else "no":10}{held.tags.get("score", "-") if held else "-":8}'
              f'{files:10}{places[0]:10}{places[1]:17}{"yes" if used else ""}')
    return 1 if wrong else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('status')
    cycle = commands.add_parser('run')
    cycle.add_argument('--only', nargs='+', help='model keys, e.g. valve line_list')
    cycle.add_argument('--release', action='store_true', help='release models that pass the gate')
    back = commands.add_parser('rollback')
    back.add_argument('key')
    back.add_argument('version')
    args = parser.parse_args(argv)
    if not (ROOT / 'backend').is_dir():
        parser.error('run this from the RADAI folder (the one that holds backend/ and ai/)')
    if args.command == 'run':
        return run(args.only, args.release)
    return rollback(args.key, args.version) if args.command == 'rollback' else status()


if __name__ == '__main__':
    sys.exit(main())
