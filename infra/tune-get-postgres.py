"""Reload a reversible WAL profile for a dedicated Internet Map PostgreSQL cluster."""
import argparse
import json
from pathlib import Path
import shutil
import subprocess
import time

PROFILE = {
    'max_wal_size': '8GB',
    'min_wal_size': '1GB',
    'checkpoint_timeout': '15min',
    'checkpoint_completion_target': '0.9',
    'wal_compression': 'lz4',
}


def sql(query):
    return subprocess.check_output(['runuser','-u','postgres','--','psql','-XAt','-v','ON_ERROR_STOP=1','-c',query], text=True).strip()


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply',action='store_true')
    parser.add_argument('--rollback',action='store_true')
    parser.add_argument('--memory-profile',action='store_true',help='For dedicated hosts with >=6 GiB RAM; shared_buffers needs a controlled restart')
    args=parser.parse_args()
    if args.apply and args.rollback:parser.error('Choose apply or rollback')
    if args.memory_profile:
        total=int(next(line.split()[1] for line in Path('/proc/meminfo').read_text().splitlines() if line.startswith('MemTotal:')))*1024
        if total<6*(1<<30):raise RuntimeError('Memory profile needs at least 6 GiB RAM')
        PROFILE.update(shared_buffers='1GB',effective_cache_size='4GB',work_mem='8MB')
    names=sql('SELECT datname FROM pg_database WHERE NOT datistemplate').splitlines()
    if set(names)-{'postgres','internet_map_get','get_wp_validation'}:
        raise RuntimeError('This cluster also hosts other applications; profile was not changed')
    config=Path(sql('SHOW config_file'))
    directory=config.parent/'conf.d'
    if not directory.is_dir():raise RuntimeError('Expected an existing PostgreSQL conf.d directory')
    target=directory/'90-internet-map-wal.conf'
    state=Path('/var/lib/internet-map/postgres-wal-profile.json')
    settings=sql("SELECT json_object_agg(name,setting) FROM pg_settings WHERE name IN ('"+"','".join(PROFILE)+"')")
    before=json.loads(settings)
    if not args.apply and not args.rollback:
        print(json.dumps({'current':before,'proposed':PROFILE,'restart_required':args.memory_profile}));return
    if args.rollback:
        if not state.exists():raise RuntimeError('No profile receipt available')
        saved=json.loads(state.read_text())
        if saved['previous_fragment'] is None:target.unlink(missing_ok=True)
        else:target.write_text(saved['previous_fragment'])
        sql('SELECT pg_reload_conf()')
        print(json.dumps({'rolled_back':True}));return
    if shutil.disk_usage('/var/lib/postgresql').free<32*(1<<30):
        raise RuntimeError('At least 32 GiB disk headroom required')
    previous=target.read_text() if target.exists() else None
    if not state.exists():
        state.write_text(json.dumps({'previous_fragment':previous,'before':before},indent=2)+'\n');state.chmod(0o600)
    content='# Internet Map bulk ingestion. Reload only; fsync and commit durability remain enabled.\n'
    content+=''.join(name+" = '"+value+"'\n" for name,value in PROFILE.items())
    temporary=target.with_suffix('.partial');temporary.write_text(content);temporary.chmod(0o644);temporary.replace(target)
    # PostgreSQL reports a valid postmaster-only change as unapplied until the
    # controlled restart; syntax and other configuration errors still abort.
    errors=sql("SELECT coalesce(string_agg(error,'; '),'') FROM pg_file_settings WHERE error IS NOT NULL AND NOT (name='shared_buffers' AND error='setting could not be applied')")
    if errors:
        if previous is None:target.unlink()
        else:target.write_text(previous)
        raise RuntimeError('Configuration validation failed: '+errors)
    sql('SELECT pg_reload_conf()');time.sleep(1)
    actual=json.loads(sql("SELECT json_object_agg(name,setting) FROM pg_settings WHERE name IN ('"+"','".join(PROFILE)+"')"))
    expected={'max_wal_size':'8192','min_wal_size':'1024','checkpoint_timeout':'900','checkpoint_completion_target':'0.9','wal_compression':'lz4'}
    if args.memory_profile:expected.update(effective_cache_size='524288',work_mem='8192')
    if {name:actual.get(name) for name in expected}!=expected:
        if previous is None:target.unlink()
        else:target.write_text(previous)
        sql('SELECT pg_reload_conf()')
        raise RuntimeError('Profile was overridden or not included; restored previous fragment')
    pending=sql("SELECT pending_restart FROM pg_settings WHERE name='shared_buffers'")=='t'
    print(json.dumps({'applied':True,'before':before,'after':actual,'restart_required':pending}))


if __name__=='__main__':main()
