"""Build or restore only the reviewed public sccache recipe. No private job saves a cache."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import zipfile

VERSION = '0.23.0'
SOURCE = '3aa20ac35a1bfc89460ce4aa8a596d3f2159d798'
TOOLS = {
    ('Linux', 'X64'): ('x86_64-unknown-linux-musl', '14a7dbbc66390341a5107c442d01e2c79b384d9730eaa5e480c7fbb75133fecb'),
    ('macOS', 'ARM64'): ('aarch64-apple-darwin', '7fb58b9f629842d2922912ba81ef27b06c41f32e2b5b44db389b4a98da55753b'),
    ('Windows', 'X64'): ('x86_64-pc-windows-msvc', '46af930d69ee37e5a2153813d726b77597517c77a01d0744c56e2d19a4e7bc9d'),
}


def digest(path):
    with path.open('rb') as f:
        h = hashlib.sha256()
        for block in iter(lambda: f.read(1 << 20), b''):
            h.update(block)
        return h.hexdigest()


def identity():
    # The recipe changes with its workflow, not the consuming repository's revision.
    workflow = Path(__file__).resolve().parents[1] / 'workflows' / 'public-rust-seed.yml'
    return dict(source=SOURCE, recipe=digest(workflow), tool=VERSION, image=os.environ['ImageOS'],
                version=os.environ['ImageVersion'], arch=os.environ['RUNNER_ARCH'], runner=os.environ['SEED_RUNNER'])


def tool(root):
    triple, expected = TOOLS[os.environ['RUNNER_OS'], os.environ['RUNNER_ARCH']]
    name = f'sccache-v{VERSION}-{triple}'
    url = f'https://github.com/mozilla/sccache/releases/download/v{VERSION}/{name}.tar.gz'
    archive = root / 'tool.tar.gz'
    subprocess.run(['curl', '-fsSL', '--max-time', '30', '-o', str(archive), url], check=True)
    if digest(archive) != expected:
        raise ValueError('tool digest')
    exe = root / ('sccache.exe' if os.name == 'nt' else 'sccache')
    with tarfile.open(archive) as tar:
        member = tar.getmember(f'{name}/{exe.name}')
        if not member.isfile():
            raise ValueError('tool member')
        with tar.extractfile(member) as src, exe.open('xb') as dst:
            shutil.copyfileobj(src, dst)
    exe.chmod(0o700)
    return exe


def unpack(archive, expected, dest):
    if digest(archive) != expected:
        raise ValueError('seed digest')
    with zipfile.ZipFile(archive) as z:
        if json.loads(z.read('recipe.json')) != identity():
            raise ValueError('different recipe or runner image')
        if sum(m.file_size for m in z.infolist()) > min(8 << 30, shutil.disk_usage(dest).free // 2):
            raise ValueError('cache too large')
        count = 0
        for member in z.infolist():
            if member.filename == 'recipe.json' or member.is_dir():
                continue
            parts = member.filename.split('/')
            if parts[0] != 'cache' or any(p in ('', '.', '..') or '\\' in p or ':' in p for p in parts):
                raise ValueError('unexpected seed path')
            path = dest.joinpath(*parts)
            path.parent.mkdir(parents=True, exist_ok=True)
            with z.open(member) as src, path.open('xb') as dst:
                shutil.copyfileobj(src, dst)
            count += 1
        if not count:
            raise ValueError('empty cache')


def restore(root, pin):
    # Pin the immutable Actions artifact id AND its digest out of band. No latest, PR, prefix or cache-name lookup.
    repo = os.environ['GITHUB_REPOSITORY']
    artifact = int(pin['artifact'])
    api = f'repos/{repo}/actions'
    run = json.loads(subprocess.check_output(['gh', 'api', f"{api}/runs/{int(pin['run'])}"], timeout=12))
    if (run['event'], run['head_branch'], run['path'], run['conclusion'], run['head_sha'], run['head_repository']['full_name']) != (
            'workflow_dispatch', 'main', '.github/workflows/public-rust-seed.yml', 'success', pin['commit'], repo):
        raise ValueError('untrusted seed run')
    meta = json.loads(subprocess.check_output(['gh', 'api', f'{api}/artifacts/{artifact}'], timeout=12))
    if (meta['workflow_run']['id'] != int(pin['run']) or meta['digest'] != 'sha256:' + pin['sha256'] or meta['expired']
            or meta['name'] != 'public-rust-' + os.environ['SEED_RUNNER']):
        raise ValueError('untrusted seed artifact')
    archive = root / 'seed.zip'
    with archive.open('xb') as f:
        subprocess.run(['gh', 'api', f'{api}/artifacts/{artifact}/zip'], stdout=f, check=True, timeout=90)
    unpack(archive, pin['sha256'], root)
    archive.unlink()


def main():
    producing = sys.argv[1] == 'produce'
    if not producing:
        if sys.argv[1] != 'restore':
            raise ValueError('expected restore or produce')
        pins = json.loads(Path(__file__).with_name('public-seeds.json').read_text())
        pin = pins.get(os.environ['GITHUB_REPOSITORY'], {}).get(os.environ['SEED_RUNNER'])
        if not pin:
            return
    root = Path(tempfile.mkdtemp(dir=os.environ['RUNNER_TEMP'], prefix='public-seed-'))
    if producing:
        (root / 'bundle' / 'cache').mkdir(parents=True)
        (root / 'bundle' / 'recipe.json').write_text(json.dumps(identity()))
    else:
        restore(root, pin)
    os.environ.pop('GH_TOKEN', None)
    exe = tool(root)
    dest = (root / 'bundle' if producing else root) / 'cache'
    # Export only after the whole restore has succeeded. Never start a server with a GitHub token.
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as out:
        if producing:
            print(f'bundle={dest.parent.as_posix()}', file=out)
        print(f'wrapper={exe.as_posix()}\ncache={dest.as_posix()}', file=out)


if __name__ == '__main__':
    main()
