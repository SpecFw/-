#!/usr/bin/env python3
"""Interactive installation behind an existing Caddy on Ubuntu."""
import getpass
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parent
CADDY = Path('/etc/caddy/Caddyfile')
DOMAIN = re.compile(r'(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}')
COMPOSE = ['docker', 'compose', '--profile', 'existing-caddy']


def run(*args, capture=False):
    return subprocess.run(args, check=True, text=True, stdout=subprocess.PIPE if capture else None).stdout


def yes(prompt):
    return input(prompt + ' [y/N] ').strip().lower() in ('y', 'yes', 'д', 'да')


def prepare():
    if not shutil.which('docker'):
        if not yes('Установить docker.io и docker-compose-v2 из пакетов Ubuntu?'):
            raise SystemExit('Требуется Docker с Compose v2.')
        run('apt-get', 'update')
        run('apt-get', 'install', '-y', 'docker.io', 'docker-compose-v2')
        run('systemctl', 'enable', '--now', 'docker')
    run('docker', 'compose', 'version')
    run('docker', 'info', '--format', 'Docker {{.ServerVersion}}')


def configure():
    path = Path('.env')
    if path.is_symlink():
        raise SystemExit('Проверьте .env — обнаружена символическая ссылка.')
    if path.exists():
        print('Использую прежний .env и ключ шифрования.')
        values = {}
        for line in path.read_text().splitlines():
            key, _, value = line.partition('=')
            values[key.strip()] = value.strip().strip('"').strip("'")
    else:
        values = {
            'DOMAIN': input('Поддомен без https:// (например kb.example.org): ').strip().lower(),
            'OWNER_ID': input('Ваш числовой Telegram ID: ').strip(),
            'BOT_TOKEN': getpass.getpass('Токен от BotFather (ввод скрыт): ').strip(),
            'DATA_KEY': secrets.token_hex(32),
        }
    patterns = {'DOMAIN':DOMAIN, 'OWNER_ID':r'[1-9][0-9]{0,15}',
                'BOT_TOKEN':r'[0-9]+:[A-Za-z0-9_-]{20,}', 'DATA_KEY':r'[a-fA-F0-9]{64}'}
    for key, pattern in patterns.items():
        if not re.fullmatch(pattern, values.get(key, '')):
            raise SystemExit(f'Проверьте поле {key} и повторите запуск.')
    if not path.exists():
        with path.open('x') as out:
            for key, value in values.items():
                print(key+'='+value, file=out)
        print('Создан .env. Сохраните DATA_KEY отдельно в менеджере паролей.')
    path.chmod(0o600)
    return values['DOMAIN']


def proxy_block(domain, upstream):
    return f"""{domain} {{
    request_body {{
        max_size 15MB
    }}
    header Cache-Control no-store
    reverse_proxy {upstream}
}}
"""


def system_proxy(domain, block):
    if CADDY.is_symlink() or not CADDY.is_file():
        raise SystemExit('Для нестандартного Caddyfile используйте ручной режим.')
    original = CADDY.read_bytes()
    if block.encode() in original:
        print('Блок уже подключён.')
        return
    if domain in original.decode().lower():
        raise SystemExit('Домен уже упоминается в Caddyfile. Проверьте конфигурацию вручную.')
    run('systemctl','is-active','--quiet','caddy')
    if not yes(f'Добавить этот блок в {CADDY} и выполнить reload службы caddy?'):
        return
    metadata = CADDY.stat()
    backup = Path('/var/backups') / ('vault-caddy-' + time.strftime('%Y%m%d-%H%M%S') + '.bak')
    backup.parent.mkdir(exist_ok=True)
    with backup.open('xb') as f:
        f.write(original)
    print('Резервная копия:',backup)
    with tempfile.NamedTemporaryFile(dir=CADDY.parent, prefix='.vault-', delete=False) as out:
        candidate = Path(out.name)
        out.write(original + b'\n\n' + block.encode())
    try:
        os.chown(candidate, metadata.st_uid, metadata.st_gid)
        candidate.chmod(stat.S_IMODE(metadata.st_mode))
        run('runuser','-u','caddy','--','caddy','validate','--adapter','caddyfile','--config',str(candidate))
        if CADDY.read_bytes()!=original:
            raise SystemExit('Caddyfile изменён во время проверки. Повторите запуск.')
        candidate.replace(CADDY)
        try:
            run('systemctl','reload','caddy')
        except (OSError,subprocess.CalledProcessError,KeyboardInterrupt):
            shutil.copyfile(backup,candidate)
            os.chown(candidate,metadata.st_uid,metadata.st_gid)
            candidate.chmod(stat.S_IMODE(metadata.st_mode))
            candidate.replace(CADDY)
            print('Вернул исходный Caddyfile.')
            run('systemctl','reload','caddy')
            raise
    finally:
        candidate.unlink(missing_ok=True)


def setup_network():
    override = Path('compose.override.yaml')
    if override.exists():
        raise SystemExit('Проверьте существующий compose.override.yaml перед подключением сети.')
    network = input('Имя существующей пользовательской сети Docker с Caddy: ').strip()
    if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', network) or network in ('bridge','none','host'):
        raise SystemExit('Укажите пользовательскую сеть Docker.')
    run('docker','network','inspect','--format','{{.Name}}',network)
    content = {'services':{'api':{'networks':{'proxy':{'aliases':['vault-miniapp']}}}},
               'networks':{'proxy':{'external':True,'name':network}}}
    with override.open('x') as out:
        json.dump(content,out,indent=2)


def main():
    if os.geteuid()!=0:
        raise SystemExit('Запустите sudo python3 install.py')
    os.chdir(ROOT)
    os.umask(0o077)
    print('Установка базы знаний «?» с существующим Caddy')
    prepare()
    domain = configure()
    override = Path('compose.override.yaml')
    if override.exists() and 'vault-miniapp' in override.read_text():
        mode = '2'
    else:
        mode = input('Caddy: 1 — systemd, 2 — Docker, 3 — настрою вручную [1]: ').strip() or '1'
        if mode not in ('1','2','3'):
            raise SystemExit('Выберите режим от 1 до 3.')
        if mode=='2':
            setup_network()
    upstream = 'vault-miniapp:8000' if mode=='2' else '127.0.0.1:18765'
    block = proxy_block(domain,upstream)
    print('\nБлок для Caddyfile\n\n'+block)
    run(*COMPOSE,'config','--quiet')
    run(*COMPOSE,'up','-d','--build','api','bot')
    for _ in range(40):
        try:
            with urllib.request.urlopen('http://127.0.0.1:18765/',timeout=2) as response:
                if b'telegram-web-app.js' in response.read():
                    break
        except OSError:
            pass
        time.sleep(1)
    else:
        raise SystemExit('API не ответил. Проверьте sudo docker compose logs --tail 40 api')
    print('Локальный API отвечает.')
    if mode=='1':
        system_proxy(domain,block)
    else:
        print('Добавьте указанный блок в Caddyfile и выполните reload Caddy.')
    print('Адрес Mini App: https://'+domain)
    print('Проверьте DNS и HTTPS. Отправьте /start боту в личном чате.')
    print('Журнал: sudo docker compose logs --tail 40 bot api')


if __name__=='__main__':
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(f'Ошибка выполнения {error.cmd[0]}. Проверьте вывод выше.')
    except (OSError,EOFError,KeyboardInterrupt) as error:
        sys.exit(f'Установка прервана. {error}')
