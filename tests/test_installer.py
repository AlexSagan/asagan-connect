#!/usr/bin/env python3
"""Behaviour tests in isolated BusyBox chroots; no host network/config changes."""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

PROJECT = Path(__file__).resolve().parents[1]

UCI = r'''#!/bin/sh
quiet=0
if [ "$1" = -q ]; then quiet=1; shift; fi
op=$1; shift
arg=${1:-}; package=${arg%%.*}; key=${arg%%=*}; package=${key%%.*}
base=/etc/config/$package
pending=/fixture/pending-$package
source=$base
if [ -f "$pending" ]; then source=$pending; fi
readkey() { awk -v k="$1" 'index($0,k "=")==1 { print substr($0,length(k)+2); found=1; exit } END { if(!found) exit 1 }' "$source" 2>/dev/null; }
case "$op" in
get) readkey "$key" ;;
changes)
 if [ -f "$pending" ] && ! cmp -s "$base" "$pending"; then cat "$pending"; fi
 ;;
set|add_list|delete)
 [ -f "$base" ] || exit 1
 if [ ! -f "$pending" ]; then cp "$base" "$pending"; fi
 source=$pending
 value=${arg#*=}
 if [ "$op" = add_list ]; then
  old=$(readkey "$key" || :)
  value="${old:+$old }$value"
 fi
 if [ "$op" = delete ]; then readkey "$key" >/dev/null || exit 1; fi
 awk -v k="$key" -v remove="$op" '
  { pos=index($0,"="); name=substr($0,1,pos-1)
    if (name==k) next
    if (remove=="delete" && index(name,k ".")==1) next
    print
  }' "$pending" >/fixture/uci-next
 mv /fixture/uci-next "$pending"
 if [ "$op" != delete ]; then printf '%s=%s\n' "$key" "$value" >>"$pending"; fi
 ;;
commit)
 if [ -f "$pending" ]; then mv "$pending" "$base"; fi
 ;;
revert) rm -f "$pending" ;;
show) awk -v k="$key" 'index($0,k "=")==1 || index($0,k ".")==1' "$source" ;;
*) exit 2 ;;
esac
'''

JSONFILTER = r'''#!/bin/sh
snapshot=; expr=
while [ "$#" -gt 0 ]; do
 case "$1" in -s) snapshot=$2; shift 2;; -e) expr=$2; shift 2;; *) exit 1;; esac
done
case "$expr" in
 '@.BackendState') pattern='"BackendState"';;
 '@.ControlURL') pattern='"ControlURL"';;
 '@.AuthURL') pattern='"AuthURL"';;
 '@.Self.ID') pattern='"ID"';;
 '@.HaveNodeKey')
  printf '%s\n' "$snapshot" | sed -n 's/.*"HaveNodeKey": *\(true\|false\).*/\1/p'; exit;;
 '@.TailscaleIPs[0]')
  printf '%s\n' "$snapshot" | sed -n 's/.*"TailscaleIPs": *\["\([^"]*\)".*/\1/p'; exit;;
 *) exit 1;;
esac
printf '%s\n' "$snapshot" | sed -n "s/.*$pattern: *\"\([^\"]*\)\".*/\1/p"
'''

TAILSCALE = r'''#!/bin/sh
case "$1" in
 status)
  if [ "${2:-}" = --json ]; then cat /fixture/status.json; else echo 'fixture tailscale'; fi
  ;;
 debug) cat /fixture/prefs.json ;;
 up)
  printf '%s\n' "$*" >>/fixture/up-calls
  if [ -f /fixture/pending-login ]; then
   cp /fixture/pending.json /fixture/status.json
   echo 'To authenticate, visit:'
   echo 'https://hs.asagan.vip/register/hskey-authreq-fixture'
   exit 1
  fi
  if [ -f /fixture/up-fail ]; then echo 'SECRET-SHOULD-NOT-PRINT' >&2; exit 7; fi
  ;;
 down) touch /fixture/down-called ;;
 ip) echo 100.64.0.6 ;;
 version) echo fixture ;;
 *) exit 2 ;;
esac
'''

FW4 = r'''#!/bin/sh
if [ -f /fixture/fw4-fail ]; then echo 'fixture invalid firewall' >&2; exit 1; fi
echo 'Ruleset passes nftables check.'
'''

FIREWALL_SERVICE = r'''#!/bin/sh
echo reload >>/fixture/reloads
if [ -f /fixture/reload-fail-once ]; then rm /fixture/reload-fail-once; exit 1; fi
'''

TAILSCALE_SERVICE = r'''#!/bin/sh
case "$1" in
 enable) touch /fixture/enabled ;;
 start) touch /fixture/started ;;
 status) echo running ;;
 *) exit 1 ;;
esac
'''

PACKAGE = r'''#!/bin/sh
printf '%s\n' "$*" >>/fixture/package-calls
if [ -f /fixture/package-fail ]; then exit 1; fi
case "$1" in
 add|install) cp /fixture/tailscale-template /mockbin/tailscale; chmod 755 /mockbin/tailscale ;;
esac
'''


class InstallerTests(unittest.TestCase):
    def setUp(self):
        if os.geteuid() != 0:
            self.skipTest('Tests need root to enter an isolated chroot')
        busybox = shutil.which('busybox')
        if not busybox:
            self.skipTest('Install busybox-static')
        self.temp = tempfile.TemporaryDirectory(prefix='asagan-test-')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        for directory in ('bin', 'mockbin', 'etc/config', 'etc/init.d', 'usr/sbin', 'fixture', 'tmp', 'var/lock', 'dev'):
            (self.root / directory).mkdir(parents=True, exist_ok=True)
        shutil.copyfile(busybox, self.root / 'bin/busybox')
        (self.root / 'bin/busybox').chmod(0o755)
        for applet in subprocess.check_output([busybox, '--list'], text=True).splitlines():
            if applet != 'busybox':
                (self.root / 'bin' / applet).symlink_to('/bin/busybox')
        # Regular file suffices for redirected output in this sandbox.
        self.write('dev/null', '')
        self.write('etc/openwrt_release', "DISTRIB_ID='OpenWrt'\n")
        self.original = 'firewall.defaults=defaults\nfirewall.defaults.input=REJECT\nfirewall.keep=rule\nfirewall.keep.name=Keep existing policy\n'
        self.write('etc/config/firewall', self.original)
        self.write('etc/config/tailscale', 'tailscale.settings=tailscale\n')
        self.write('fixture/status.json', json.dumps({
            'BackendState': 'Running', 'AuthURL': '', 'HaveNodeKey': True,
            'Self': {'ID': 'fixture-node'}, 'TailscaleIPs': ['100.64.0.6'],
        }))
        self.write('fixture/prefs.json', json.dumps({'ControlURL': 'https://hs.asagan.vip'}))
        self.write('fixture/pending.json', json.dumps({
            'BackendState': 'NeedsLogin', 'AuthURL': 'https://hs.asagan.vip/register/hskey-authreq-fixture',
            'HaveNodeKey': False, 'Self': {'ID': ''}, 'TailscaleIPs': [],
        }))
        for path, source in {
            'mockbin/uci': UCI, 'mockbin/jsonfilter': JSONFILTER,
            'mockbin/tailscale': TAILSCALE, 'mockbin/fw4': FW4,
            'mockbin/apk': PACKAGE, 'mockbin/opkg': PACKAGE,
            'etc/init.d/tailscale': TAILSCALE_SERVICE,
            'etc/init.d/firewall': FIREWALL_SERVICE,
            'etc/init.d/uhttpd': '#!/bin/sh\necho running\n',
            'etc/init.d/dropbear': '#!/bin/sh\necho running\n',
            'fixture/tailscale-template': TAILSCALE,
        }.items():
            self.write(path, source, executable=True)
        self.write('install.sh', (PROJECT / 'install.sh').read_text(), executable=True)
        self.write('bootstrap.sh', (PROJECT / 'bootstrap.sh').read_text(), executable=True)

    def write(self, path, value, executable=False):
        target = self.root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(value)
        if executable:
            target.chmod(0o755)

    def read(self, path):
        return (self.root / path).read_text()

    def invoke(self, *args, script='/install.sh', ok=True):
        result = subprocess.run(
            ['chroot', str(self.root), '/bin/env', 'PATH=/mockbin:/bin:/usr/sbin', '/bin/sh', script, *args],
            capture_output=True, text=True, timeout=20,
        )
        if ok:
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        else:
            self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse((self.root / 'var/lock/asagan-connect').exists(), 'lock leaked')
        return result

    def install(self):
        return self.invoke('--name', 'anastezia')

    def test_install_scoped_rule_and_preserves_other_rules(self):
        result = self.install()
        rule = self.read('etc/config/firewall')
        self.assertIn(self.original, rule)
        self.assertIn('firewall.asagan_connect_admin.device=tailscale0', rule)
        self.assertIn('firewall.asagan_connect_admin.src_ip=100.64.0.1 100.64.0.4', rule)
        self.assertIn('firewall.asagan_connect_admin.dest_port=22 80 443', rule)
        self.assertNotIn('dest_ip', rule)
        self.assertNotIn('9090', rule)
        self.assertIn('http://100.64.0.6/cgi-bin/luci/', result.stdout)
        self.assertIn('--advertise-tags=tag:router', self.read('fixture/up-calls'))
        self.assertTrue((self.root / 'fixture/enabled').exists())

    def test_repeat_is_idempotent(self):
        self.install()
        original = self.read('etc/config/firewall')
        self.install()
        self.assertEqual(original, self.read('etc/config/firewall'))

    def test_pending_registration_is_saved_without_second_command(self):
        self.write('fixture/status.json', self.read('fixture/pending.json'))
        self.write('fixture/pending-login', '')
        result = self.install()
        self.assertIn('WAITING FOR ADMIN APPROVAL', result.stdout)
        self.assertIn('hskey-authreq-fixture', result.stdout)
        self.assertNotIn('LuCI: http://', result.stdout)
        self.assertTrue((self.root / 'usr/sbin/asagan-connect').exists())
        self.assertIn('tailscale0', self.read('etc/config/firewall'))

    def test_repeat_pending_does_not_replace_registration_link(self):
        self.write('fixture/status.json', self.read('fixture/pending.json'))
        first = self.install()
        second = self.install()
        self.assertIn('hskey-authreq-fixture', first.stdout)
        self.assertIn('hskey-authreq-fixture', second.stdout)
        self.assertFalse((self.root / 'fixture/up-calls').exists())

    def test_new_authorization_request_is_printed(self):
        pending = json.loads(self.read('fixture/pending.json'))
        pending['AuthURL'] = ''
        self.write('fixture/status.json', json.dumps(pending))
        self.write('fixture/pending-login', '')
        result = self.install()
        self.assertIn('WAITING FOR ADMIN APPROVAL', result.stdout)
        self.assertIn('hskey-authreq-fixture', result.stdout)
        self.assertTrue((self.root / 'fixture/up-calls').exists())

    def test_rejects_invalid_admin_before_changes(self):
        for invalid in ('192.168.1.1', '100.63.0.1', '100.128.0.1', '100.64.0.999', '100.064.0.1', '100.64.0.4;touch /fixture/pwned'):
            self.invoke('--name', 'router-03', '--admin-ip', invalid, ok=False)
        self.assertEqual(self.original, self.read('etc/config/firewall'))
        self.assertFalse((self.root / 'fixture/up-calls').exists())

    def test_rejects_name_and_url_injection(self):
        self.invoke('--name', '$(touch /fixture/pwned)', ok=False)
        self.invoke('--name', 'router-03', '--server', 'https://hs.example.com;id', ok=False)
        self.invoke('--name', 'router-03', '--server', 'https://hs.example.com:99999', ok=False)
        self.assertFalse((self.root / 'fixture/pwned').exists())

    def test_foreign_tailnet_is_not_switched(self):
        self.write('fixture/prefs.json', json.dumps({'ControlURL': 'https://controlplane.tailscale.com'}))
        result = self.invoke('--name', 'router-03', ok=False)
        self.assertIn('another server', result.stderr)
        self.assertFalse((self.root / 'fixture/up-calls').exists())
        self.assertEqual(self.original, self.read('etc/config/firewall'))

    def test_existing_identity_unknown_server_is_rejected(self):
        self.write('fixture/prefs.json', '{}')
        self.invoke('--name', 'router-03', ok=False)
        self.assertFalse((self.root / 'fixture/up-calls').exists())

    def test_unsaved_changes_are_not_committed(self):
        self.write('fixture/pending-firewall', self.original + 'firewall.unrelated=rule\n')
        self.invoke('--name', 'router-03', ok=False)
        self.assertEqual(self.original, self.read('etc/config/firewall'))
        self.assertIn('unrelated', self.read('fixture/pending-firewall'))

    def test_firewall_check_failure_rolls_back(self):
        self.write('fixture/fw4-fail', '')
        result = self.invoke('--name', 'router-03', ok=False)
        self.assertIn('Restoring previous', result.stderr)
        self.assertEqual(self.original, self.read('etc/config/firewall'))
        self.assertFalse((self.root / 'etc/config/asagan_connect').exists())
        self.assertFalse((self.root / 'usr/sbin/asagan-connect').exists())

    def test_firewall_reload_failure_rolls_back(self):
        self.write('fixture/reload-fail-once', '')
        self.invoke('--name', 'router-03', ok=False)
        self.assertEqual(self.original, self.read('etc/config/firewall'))
        self.assertGreaterEqual(self.read('fixture/reloads').count('reload'), 2)

    def test_failed_upgrade_restores_old_agent_and_config(self):
        self.install()
        original_rule = self.read('etc/config/firewall')
        old_config = self.read('etc/config/asagan_connect')
        self.write('usr/sbin/asagan-connect', 'OLD AGENT\n', executable=True)
        self.write('fixture/fw4-fail', '')
        self.invoke('--name', 'renamed-router', '--admin-ip', '100.64.0.10', ok=False)
        self.assertEqual(original_rule, self.read('etc/config/firewall'))
        self.assertEqual(old_config, self.read('etc/config/asagan_connect'))
        self.assertEqual('OLD AGENT\n', self.read('usr/sbin/asagan-connect'))

    def test_access_replaces_all_admins(self):
        self.install()
        self.invoke('access', '--admin-ip', '100.64.0.10', script='/usr/sbin/asagan-connect')
        rule = self.read('etc/config/firewall')
        self.assertIn('src_ip=100.64.0.10\n', rule)
        self.assertNotIn('100.64.0.1 ', rule)
        self.assertNotIn('100.64.0.4', rule)
        self.assertIn('hostname=anastezia', self.read('etc/config/asagan_connect'))

    def test_uninstall_keeps_other_rules_and_vpn(self):
        self.install()
        self.invoke('uninstall', script='/usr/sbin/asagan-connect')
        self.assertEqual(self.original, self.read('etc/config/firewall'))
        self.assertTrue((self.root / 'mockbin/tailscale').exists())
        self.assertFalse((self.root / 'fixture/down-called').exists())
        self.assertFalse((self.root / 'usr/sbin/asagan-connect').exists())

    def test_uninstall_can_explicitly_disconnect(self):
        self.install()
        self.invoke('uninstall', '--disconnect', script='/usr/sbin/asagan-connect')
        self.assertTrue((self.root / 'fixture/down-called').exists())

    def test_apk_first_install(self):
        (self.root / 'mockbin/tailscale').unlink()
        self.install()
        self.assertIn('add tailscale', self.read('fixture/package-calls'))

    def test_opkg_first_install(self):
        (self.root / 'mockbin/tailscale').unlink()
        (self.root / 'mockbin/apk').unlink()
        self.install()
        self.assertIn('install tailscale', self.read('fixture/package-calls'))

    def test_package_failure_stops_before_firewall_changes(self):
        (self.root / 'mockbin/tailscale').unlink()
        self.write('fixture/package-fail', '')
        self.invoke('--name', 'router-03', ok=False)
        self.assertEqual(self.original, self.read('etc/config/firewall'))

    def test_volatile_state_is_rejected(self):
        self.write('etc/config/tailscale', 'tailscale.settings=tailscale\ntailscale.settings.state_file=/tmp/tailscaled.state\n')
        self.invoke('--name', 'router-03', ok=False)
        self.assertEqual(self.original, self.read('etc/config/firewall'))

    def test_headscale_server_is_not_modified(self):
        self.write('etc/headscale/config.yaml', 'server_url: https://hs.asagan.vip\n')
        self.invoke('--name', 'router-03', ok=False)
        self.assertFalse((self.root / 'fixture/up-calls').exists())

    def test_foreign_rule_name_collision(self):
        original = self.original + 'firewall.asagan_connect_admin=rule\nfirewall.asagan_connect_admin.name=Someone else\n'
        self.write('etc/config/firewall', original)
        self.invoke('--name', 'router-03', ok=False)
        self.assertEqual(original, self.read('etc/config/firewall'))

    def test_connection_failure_is_not_success_and_does_not_leak_output(self):
        self.write('fixture/up-fail', '')
        result = self.invoke('--name', 'router-03', ok=False)
        self.assertNotIn('SECRET-SHOULD-NOT-PRINT', result.stdout + result.stderr)
        self.assertIn('connection failed', result.stderr)
        self.assertIn('asagan_connect_admin', self.read('etc/config/firewall'))

    def test_diagnostics_do_not_change_configuration(self):
        self.install()
        original = self.read('etc/config/firewall')
        self.invoke('status', script='/usr/sbin/asagan-connect')
        result = self.invoke('doctor', script='/usr/sbin/asagan-connect')
        self.assertIn('tailscale0', result.stdout)
        self.assertEqual(original, self.read('etc/config/firewall'))

    def test_bootstrap_rejects_checksum_mismatch(self):
        self.write('fixture/payload', '#!/bin/sh\ntouch /fixture/unsafe-ran\n')
        self.write('mockbin/wget', r'''#!/bin/sh
for arg in "$@"; do
 case "$arg" in
  /tmp/asagan-download.*/install.sh) target=$arg;;
  /tmp/asagan-download.*/install.sh.sha256) target=$arg;;
 esac
done
case "$target" in
 *.sha256) printf '%064d  install.sh\n' 0 >"$target";;
 *) cp /fixture/payload "$target";;
esac
''', executable=True)
        result = subprocess.run([
            'chroot', str(self.root), '/bin/env', 'PATH=/mockbin:/bin',
            'ASAGAN_REPO=example/asagan-connect', '/bin/sh', '/bootstrap.sh',
        ], capture_output=True, text=True, timeout=20)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('checksum mismatch', result.stderr)
        self.assertFalse((self.root / 'fixture/unsafe-ran').exists())


if __name__ == '__main__':
    unittest.main(verbosity=2)
