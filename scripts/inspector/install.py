"""Install this user's local-only inspector on macOS, without copying any credentials."""
import os
from pathlib import Path
import plistlib
import shutil
import subprocess

LABEL = 'local.shennai.inspector'


def install():
    source = Path(__file__).resolve().parent
    home = Path.home()
    root = home / 'Library/Application Support/ShennaiInspector'
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    root.chmod(0o700)
    for name in ('app.js', 'index.html', 'style.css', 'server.py', 'read_traces.py'):
        tmp = root / (name + '.new')
        shutil.copyfile(source / name, tmp)
        tmp.chmod(0o600)
        tmp.replace(root / name)
    path = home / 'Library/LaunchAgents' / (LABEL + '.plist')
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(plistlib.dumps(dict(Label=LABEL, RunAtLoad=True, KeepAlive=True,
        ThrottleInterval=10, ProgramArguments=['/usr/bin/python3', '-I', '-B', str(root / 'server.py')],
        WorkingDirectory=str(root))))
    path.chmod(0o600)
    domain = f'gui/{os.getuid()}'
    subprocess.run(['launchctl', 'bootout', domain+'/'+LABEL], capture_output=True)
    subprocess.run(['launchctl', 'bootstrap', domain, str(path)], check=True)


if __name__ == '__main__':
    install()
