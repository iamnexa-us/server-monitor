#!/usr/bin/env python3
"""Unit tests for the unified (Windows/Linux/macOS) server-monitor."""
import importlib.util, json, pathlib, sys, tempfile
spec = importlib.util.spec_from_file_location('sm', pathlib.Path(__file__).parent.parent / 'server-monitor.py')
sm = importlib.util.module_from_spec(spec); spec.loader.exec_module(sm)

def test_version_and_registry():
    assert sm.APP_VERSION == 'v0.63.5'
    for name in ('RAM', 'GPU', 'Services', 'Uptime', 'Events', 'Ping', 'CPU', 'Ports'):
        assert name in sm.CHECK_REGISTRY, name
        assert name in sm.get_defaults()['checks'], name

def test_netstat_parser():
    text = ("  TCP    0.0.0.0:3389    0.0.0.0:0    LISTENING    1234\n"
            "  TCP    127.0.0.1:8080  127.0.0.1:50000  ESTABLISHED  99\n"
            "  UDP    0.0.0.0:53      *:*          777\n")
    entries = sm._parse_netstat_win(text)
    assert [(e['proto'], e['port'], e['scope']) for e in entries] == [('tcp', '3389', 'net'), ('udp', '53', 'net')]

def test_legacy_windows_migration_idempotent():
    with tempfile.TemporaryDirectory() as tmp:
        d = pathlib.Path(tmp)
        (d / 'settings.json').write_text(json.dumps({
            'host': {'label': 'pc'}, 'interval_seconds': 124,
            'checks': {'CPU': {'enabled': True, 'rules': [{'max_percent': 95}]},
                       'RAM': {'enabled': True, 'max_percent': 90},
                       'Ports': {'enabled': True, 'rules': []}}}))
        assert sm.migrate_legacy_windows_settings(d) is True
        assert (d / 'settings.win-legacy.json').is_file()
        data = json.loads((d / 'settings.json').read_text())
        assert data['checks']['RAM']['max_percent'] == 90
        assert data['checks']['CPU']['rules'][0]['repeat'] == 3
        assert data['checks']['Ports']['strict_listeners'] is False
        assert sm.migrate_legacy_windows_settings(d) is False

def test_version_tuple():
    assert sm._version_tuple('v0.63.0') > sm._version_tuple('v0.62.2')
    assert sm._version_tuple('win-0.2.1') == (0, 2, 1)

if __name__ == '__main__':
    for name, fn in sorted(globals().items()):
        if name.startswith('test_'):
            fn(); print('ok', name)
    print('all unified tests ok')
