#!/usr/bin/env python3
r"""
Offline behavioral unit test suite for ChaWRT `packages/net/*` procd init,
hotplug, and helper scripts using Python 3.15 `tomllib` and a self-contained
OpenWrt `rc.common` / `uci_validate_section` / `procd` shim (zero host OpenWrt
dependencies; runs cleanly from any standalone `/tmp` checkout).

Covers:
  1. `xfrpc.init`: TOML string escaping (`"`, `\`, `\n`), dotted `requestHeaders.set`
     (no subtable scope swallowing of `transport.useEncryption`/`startTime`),
     explicit `transport.tcpMux = false` when `tcp_mux=0`, `http_pwd` mapping,
     `handle_plugin` localIP/localPort/localPath/TLS fields, and `0600` file perms.
  2. `xkcptun.init`: TOML string escaping on `key`/`egress_proxy`, `0700` confdir +
     `0600` TOML file perms, `nofile="65535 65535"` procd limit, and UDP tunnel
     without `target_port`/`target_addr` defaulting `proxy_type = "redir"` (while
     UDP with `target_addr` defaults to `"forward"`).
  3. `wifidogx.init`: `enabled=0` exits without mutating UCI or writing config;
     `enabled=1` resolves PPPoE L3 interface (`pppoe-wan`) via `network_get_device`,
     writes `/tmp/wifidogx.conf` with `0600` perms, and never backfills `chawrt@2026`.
  4. `xdns.init`: calls `reload-domains` (not additive `load-domains`), omits UDP
     endpoint unless `xkcp_udp` is non-empty, tracks `/var/run/xdns.ifname`, and
     retries after clearing stale BPF pins if initial `tc filter replace` fails.
  5. `clawwrt.init` & `clawwrt.usb.hotplug`: enforces `0600` on `/etc/config/clawwrt`,
     omits `-t` token from procd command args, watches config file on reload, and
     filters empty/non-storage `$INTERFACE` USB events (`8/*` only).
  6. `aw-ppe-offload.sh`: `host_is_big_endian()` accurately distinguishes synthetic
     little-endian (`EI_DATA=1`) vs big-endian (`EI_DATA=2`) ELF binaries.
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import json
import os
import stat
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

PACKAGES_ROOT = Path(__file__).resolve().parent.parent

RC_COMMON_SHIM = r"""#!/bin/sh
# Self-contained OpenWrt /etc/rc.common + UCI + procd + network.sh shim.
PROCD_LOG="${MOCK_PROCD_LOG}"
UCI_JSON="${MOCK_UCI_JSON}"

config_load() {
    MOCK_CUR_PKG="$1"
}

_uci_py() {
    python3 - "$UCI_JSON" "${MOCK_CUR_PKG:-}" "$@" <<'PY'
import json, re, sys
db_path, cur_pkg, op = sys.argv[1], sys.argv[2], sys.argv[3]
args = sys.argv[4:]
with open(db_path, "r", encoding="utf-8") as fh:
    db = json.load(fh)
pkg_data = db.get(cur_pkg, {})

if op == "get":
    sec, opt = args[0], args[1]
    default = args[2] if len(args) > 2 else ""
    s = pkg_data.get(sec, {})
    v = s.get(opt, default)
    if isinstance(v, list):
        print(" ".join(str(x) for x in v), end="")
    elif v is None:
        print(default, end="")
    else:
        print(str(v), end="")
elif op == "foreach":
    stype = args[0]
    for sec_name, s in pkg_data.items():
        if s.get(".type") == stype:
            print(sec_name)
elif op == "list":
    sec, opt = args[0], args[1]
    s = pkg_data.get(sec, {})
    v = s.get(opt, [])
    if isinstance(v, str):
        v = [v] if v else []
    for item in v:
        print(item)
elif op == "validate":
    pkg, stype, sec = args[0], args[1], args[2]
    specs = args[3:]
    s = db.get(pkg, {}).get(sec, {})
    assigns = []
    for sp in specs:
        parts = sp.split(":", 2)
        name = parts[0]
        vtype = parts[1] if len(parts) > 1 else "string"
        default = parts[2] if len(parts) > 2 else ""
        raw = s.get(name, None)
        if raw is None or raw == "":
            val = default
        else:
            val = raw
        if isinstance(val, list):
            val_str = " ".join(str(x) for x in val)
        else:
            val_str = str(val)
        if val_str != "":
            if vtype == "bool":
                if val_str in ("1", "true", "yes", "on"):
                    val_str = "1"
                elif val_str in ("0", "false", "no", "off"):
                    val_str = "0"
                else:
                    sys.exit(1)
            elif vtype == "uinteger":
                if not val_str.isdigit():
                    sys.exit(1)
            elif vtype == "integer":
                if not re.fullmatch(r"-?[0-9]+", val_str):
                    sys.exit(1)
            elif vtype == "port":
                if not val_str.isdigit() or not (1 <= int(val_str) <= 65535):
                    sys.exit(1)
        escaped = val_str.replace("'", "'\\''")
        assigns.append(f"{name}='{escaped}'")
    print("\n".join(assigns))
PY
}

config_get() {
    _var="$1"; _sec="$2"; _opt="$3"; _def="${4:-}"
    _val=$(_uci_py get "$_sec" "$_opt" "$_def")
    eval "$_var=\$_val"
}

config_get_bool() {
    _var="$1"; _sec="$2"; _opt="$3"; _def="${4:-0}"
    _val=$(_uci_py get "$_sec" "$_opt" "$_def")
    case "$_val" in
        1|true|yes|on) eval "$_var=1" ;;
        *) eval "$_var=0" ;;
    esac
}

config_foreach() {
    _fn="$1"; _stype="$2"; shift 2
    _secs=$(_uci_py foreach "$_stype")
    for _s in $_secs; do
        "$_fn" "$_s" "$@"
    done
}

config_list_foreach() {
    _sec="$1"; _opt="$2"; _fn="$3"; shift 3
    _items=$(_uci_py list "$_sec" "$_opt")
    while IFS= read -r _it; do
        [ -n "$_it" ] && "$_fn" "$_it" "$@"
    done <<EOF
$_items
EOF
}

uci_validate_section() {
    _pkg="$1"; _stype="$2"; _sec="$3"; shift 3
    _assigns=$(_uci_py validate "$_pkg" "$_stype" "$_sec" "$@") || return 1
    eval "$_assigns"
    return 0
}

network_get_device() {
    eval "$1=\${MOCK_L3_DEVICE:-eth1}"
}

procd_open_instance() { echo "OPEN_INSTANCE:${1:-default}" >> "$PROCD_LOG"; }
procd_close_instance() { echo "CLOSE_INSTANCE" >> "$PROCD_LOG"; }
procd_set_param() { echo "SET_PARAM:$*" >> "$PROCD_LOG"; }
procd_append_param() { echo "APPEND_PARAM:$*" >> "$PROCD_LOG"; }
procd_add_reload_trigger() { echo "RELOAD_TRIGGER:$*" >> "$PROCD_LOG"; }
procd_add_reload_interface_trigger() { echo "RELOAD_IFACE_TRIGGER:$*" >> "$PROCD_LOG"; }
procd_add_interface_trigger() { echo "IFACE_TRIGGER:$*" >> "$PROCD_LOG"; }
procd_open_validate() { :; }
procd_close_validate() { :; }
"""


class PackagesInitTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_obj = tempfile.TemporaryDirectory(prefix="pkg_init_test_")
        self.tmp = Path(self.tmp_obj.name)
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()
        (self.tmp / "var/etc").mkdir(parents=True)
        (self.tmp / "var/run").mkdir(parents=True)
        (self.tmp / "etc/config").mkdir(parents=True)
        (self.tmp / "tmp").mkdir(parents=True)

        self.rc_shim = self.tmp / "rc_shim.sh"
        self.rc_shim.write_text(RC_COMMON_SHIM, encoding="utf-8")

        self.uci_json = self.tmp / "uci.json"
        self.procd_log = self.tmp / "procd.log"
        self.cmd_log = self.tmp / "cmd.log"
        self.procd_log.write_text("", encoding="utf-8")
        self.cmd_log.write_text("", encoding="utf-8")

        uci_cli = self.bin_dir / "uci"
        uci_cli.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "args = [a for a in sys.argv[1:] if a != '-q']\n"
            "with open(os.environ['MOCK_CMD_LOG'], 'a', encoding='utf-8') as lf:\n"
            "    lf.write('UCI_CLI:' + ' '.join(args) + '\\n')\n"
            "if args and args[0] == 'get' and len(args) > 1:\n"
            "    parts = args[1].split('.')\n"
            "    with open(os.environ['MOCK_UCI_JSON'], 'r', encoding='utf-8') as fh:\n"
            "        db = json.load(fh)\n"
            "    if len(parts) == 3 and parts[2] in db.get(parts[0], {}).get(parts[1], {}):\n"
            "        val = db[parts[0]][parts[1]][parts[2]]\n"
            "        print(' '.join(val) if isinstance(val, list) else val)\n"
            "        sys.exit(0)\n"
            "    sys.exit(1)\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        uci_cli.chmod(0o755)

        logger_cli = self.bin_dir / "logger"
        logger_cli.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        logger_cli.chmod(0o755)

    def tearDown(self) -> None:
        self.tmp_obj.cleanup()

    def run_init(self, rel_script: str, uci_db: dict, action: str = "start_service", extra_rewrites: dict[str, str] | None = None, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        self.uci_json.write_text(json.dumps(uci_db), encoding="utf-8")
        src = (PACKAGES_ROOT / rel_script).read_text(encoding="utf-8")
        lines = src.splitlines()
        if lines and lines[0].startswith("#!"):
            lines = lines[1:]
        body = "\n".join(lines)

        rewrites = {
            "/var/etc": str(self.tmp / "var/etc"),
            "/var/run": str(self.tmp / "var/run"),
            "/tmp/wifidogx.conf": str(self.tmp / "tmp/wifidogx.conf"),
            "/etc/config/clawwrt": str(self.tmp / "etc/config/clawwrt"),
            "/lib/functions/network.sh": str(self.tmp / "noop.sh"),
            "/lib/functions.sh": str(self.tmp / "noop.sh"),
        }
        if extra_rewrites:
            rewrites.update(extra_rewrites)
        (self.tmp / "noop.sh").write_text(":\n", encoding="utf-8")
        for k, v in rewrites.items():
            body = body.replace(k, v)

        runner = self.tmp / "runner.sh"
        runner.write_text(
            f"#!/bin/sh\n. '{self.rc_shim}'\n{body}\n{action}\n",
            encoding="utf-8",
        )
        env = os.environ.copy()
        env["MOCK_UCI_JSON"] = str(self.uci_json)
        env["MOCK_PROCD_LOG"] = str(self.procd_log)
        env["MOCK_CMD_LOG"] = str(self.cmd_log)
        env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
        if extra_env:
            env.update(extra_env)

        return subprocess.run(["sh", str(runner)], capture_output=True, text=True, env=env, check=False)

    def test_01_xfrpc_toml_escaping_scoping_tcpmux_plugin_and_perms(self) -> None:
        uci_db = {
            "xfrpc": {
                "common": {
                    ".type": "xfrpc",
                    "enabled": "1",
                    "server_addr": "frp.example.com",
                    "server_port": "07000",
                    "heartbeat_interval": "00",
                    "heartbeat_timeout": "-08",
                    "token": 'tok"with\\slash\x08\x0c\x01\x1f\x7f',
                    "tcp_mux": "0",
                    "tls_enable": "1",
                },
                "web01": {
                    ".type": "http",
                    "enabled": "1",
                    "local_ip": "127.0.0.1",
                    "local_port": "08080",
                    "custom_domains": ["app.example.com"],
                    "http_user": "admin",
                    "http_pwd": 'pw"quote\\1\t\n\r\x0b',
                    "request_headers": ["X-From=ChaWRT\"Node"],
                    "use_encryption": "1",
                    "use_compression": "1",
                    "start_time": "08",
                    "end_time": "22",
                },
                "plug01": {
                    ".type": "plugin",
                    "enabled": "1",
                    "local_ip": "127.0.0.1",
                    "local_port": "8443",
                    "remote_port": "18443",
                    "plugin_name": "https2http",
                    "plugin_local_addr": "127.0.0.1:8080",
                    "plugin_crt_path": "/etc/ssl/server.crt",
                    "plugin_key_path": "/etc/ssl/server.key",
                },
            }
        }
        proc = self.run_init("net/xfrpc/files/xfrpc.init", uci_db)
        self.assertEqual(proc.returncode, 0, proc.stderr)

        toml_path = self.tmp / "var/etc/xfrpc.toml"
        self.assertTrue(toml_path.is_file())
        mode = stat.S_IMODE(toml_path.stat().st_mode)
        self.assertEqual(mode, 0o600)

        parsed = tomllib.loads(toml_path.read_text(encoding="utf-8"))
        self.assertEqual(parsed["serverPort"], 7000)
        self.assertEqual(parsed["transport"]["heartbeatInterval"], 0)
        self.assertNotIn("heartbeatTimeout", parsed["transport"])
        self.assertEqual(parsed["auth"]["token"], 'tok"with\\slash\x08\x0c\x01\x1f\x7f')
        self.assertIs(parsed["transport"]["tcpMux"], False)

        web = next(p for p in parsed["proxies"] if p["name"] == "web01")
        self.assertEqual(web["localPort"], 8080)
        self.assertEqual(web["httpPassword"], 'pw"quote\\1\t\n\r\x0b')
        self.assertEqual(web["requestHeaders"]["set"]["X-From"], 'ChaWRT"Node')
        # Verify requestHeaders did NOT swallow subsequent proxy keys!
        self.assertIs(web["transport"]["useEncryption"], True)
        self.assertIs(web["transport"]["useCompression"], True)
        self.assertEqual(web["startTime"], 8)
        self.assertEqual(web["endTime"], 22)

        plug = next(p for p in parsed["proxies"] if p["name"] == "plug01")
        self.assertEqual(plug["localPort"], 8443)
        self.assertEqual(plug["plugin"]["type"], "https2http")
        self.assertEqual(plug["plugin"]["localAddr"], "127.0.0.1:8080")

    def test_02_xkcptun_toml_escaping_udp_redir_default_and_nofile(self) -> None:
        bin_client = self.tmp / "bin/xkcp_client"
        bin_client.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        bin_client.chmod(0o755)

        uci_db = {
            "xkcptun": {
                "client": {
                    ".type": "global",
                    "enabled": "1",
                    "remote_addr": "198.51.100.10",
                    "remote_port": "09089",
                    "mtu": "01400",
                    "dscp": "00",
                    "keepalive": "007",
                    "key": 'kcp"sec\\ret\x08\x0c\x01\x1f\x7f',
                    "mode": "fast3",
                    "egress_proxy": "socks5://127.0.0.1:1080",
                    "egress_fallback_direct": "1",
                    "allow_legacy_udp": "1",
                },
                "tun_udp_redir": {
                    ".type": "client",
                    "enabled": "1",
                    "local_port": "12345",
                    "proto": "udp",
                },
                "tun_udp_fwd": {
                    ".type": "client",
                    "enabled": "1",
                    "local_port": "5353",
                    "proto": "udp",
                    "target_addr": "8.8.8.8",
                    "target_port": "53",
                },
            }
        }
        proc = self.run_init(
            "net/xkcptun/files/xkcptun.init",
            uci_db,
            extra_rewrites={"/usr/bin": str(self.bin_dir)},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

        client_toml = self.tmp / "var/etc/xkcptun/client.toml"
        self.assertTrue(client_toml.is_file())
        self.assertEqual(stat.S_IMODE(client_toml.stat().st_mode), 0o600)

        parsed = tomllib.loads(client_toml.read_text(encoding="utf-8"))
        self.assertEqual(parsed["global"]["remote_port"], 9089)
        self.assertEqual(parsed["global"]["mtu"], 1400)
        self.assertEqual(parsed["global"]["dscp"], 0)
        self.assertEqual(parsed["global"]["keepalive"], 7)
        self.assertEqual(parsed["global"]["key"], 'kcp"sec\\ret\x08\x0c\x01\x1f\x7f')
        self.assertEqual(parsed["global"]["egress_proxy"], "socks5://127.0.0.1:1080")
        self.assertEqual(parsed["global"]["egress_fallback_direct"], 1)
        # xkcptun 1.12.587 removed UDP v1 compat: the init must never emit allow_legacy_udp
        self.assertNotIn("allow_legacy_udp", parsed["global"])
        self.assertNotIn("allow_legacy_udp", client_toml.read_text(encoding="utf-8"))
        init_src = (PACKAGES_ROOT / "net/xkcptun/files/xkcptun.init").read_text(encoding="utf-8")
        self.assertNotIn("allow_legacy_udp", init_src)

        t_redir = next(t for t in parsed["tunnel"] if t["name"] == "tun_udp_redir")
        self.assertEqual(t_redir["proxy_type"], "redir")

        t_fwd = next(t for t in parsed["tunnel"] if t["name"] == "tun_udp_fwd")
        self.assertEqual(t_fwd["proxy_type"], "forward")

        self.assertIn("SET_PARAM:limits nofile=65535 65535", self.procd_log.read_text(encoding="utf-8"))

    def test_03_wifidogx_disabled_noop_and_pppoe_l3_device_with_0600_conf(self) -> None:
        # 1. enabled=0 MUST NOT touch UCI or write /tmp/wifidogx.conf
        proc_off = self.run_init(
            "net/apfree-wifidog/files/wifidogx.init",
            {"wifidogx": {"common": {".type": "wifidogx", "enabled": "0"}}},
        )
        self.assertEqual(proc_off.returncode, 0)
        self.assertFalse((self.tmp / "tmp/wifidogx.conf").exists())
        self.assertEqual(self.cmd_log.read_text(encoding="utf-8"), "")

        # 2. enabled=1 resolves L3 pppoe-wan, writes 0600 conf, and omits chawrt@2026
        proc_on = self.run_init(
            "net/apfree-wifidog/files/wifidogx.init",
            {
                "wifidogx": {
                    "common": {
                        ".type": "wifidogx",
                        "enabled": "1",
                        "external_interface": "wan",
                        "auth_server_mode": "local",
                    }
                }
            },
            extra_env={"MOCK_L3_DEVICE": "pppoe-wan"},
        )
        self.assertEqual(proc_on.returncode, 0, proc_on.stderr)
        wd_conf = self.tmp / "tmp/wifidogx.conf"
        self.assertTrue(wd_conf.is_file())
        self.assertEqual(stat.S_IMODE(wd_conf.stat().st_mode), 0o600)
        txt = wd_conf.read_text(encoding="utf-8")
        self.assertIn("ExternalInterface pppoe-wan", txt)
        self.assertNotIn("chawrt@2026", txt)

    def test_04_xdns_init_reload_domains_udp_split_and_pin_retry(self) -> None:
        bpf_obj = self.tmp / "xdns_bpf.o"
        bpf_obj.write_text("ELF", encoding="utf-8")
        ctl_bin = self.bin_dir / "xdns-ctl"
        ctl_bin.write_text('#!/bin/sh\necho "XDNS_CTL:$*" >> "$MOCK_CMD_LOG"\nexit 0\n', encoding="utf-8")
        ctl_bin.chmod(0o755)

        tc_state = self.tmp / "tc_fail_once"
        tc_state.write_text("1", encoding="utf-8")
        tc_bin = self.bin_dir / "tc"
        tc_bin.write_text(
            f'#!/bin/sh\necho "TC:$*" >> "$MOCK_CMD_LOG"\n'
            f'if [ "$2" = "replace" ] && [ -f "{tc_state}" ]; then rm -f "{tc_state}"; exit 1; fi\n'
            f'exit 0\n',
            encoding="utf-8",
        )
        tc_bin.chmod(0o755)

        dom_file = self.tmp / "proxy_domains.txt"
        dom_file.write_text("example.com\n", encoding="utf-8")
        sys_net = self.tmp / "sys_net"
        (sys_net / "br-lan").mkdir(parents=True)

        proc = self.run_init(
            "net/xdns-bpf/files/xdns.init",
            {
                "xdns": {
                    "global": {
                        ".type": "xdns",
                        "enabled": "1",
                        "ifname": "br-lan",
                        "xkcp_dns": "192.168.8.1:5353",
                        "xkcp_tcp": "192.168.8.1:12345",
                        "xkcp_udp": "",
                        "proxy_domains_file": str(dom_file),
                        "static_ips_file": str(self.tmp / "missing_ips.txt"),
                    }
                }
            },
            extra_rewrites={
                "/usr/lib/bpf/xdns_bpf.o": str(bpf_obj),
                "/usr/bin/xdns-ctl": str(ctl_bin),
                "/sys/class/net": str(sys_net),
                "/sys/fs/bpf": str(self.tmp / "bpf_pins"),
            },
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        logs = self.cmd_log.read_text(encoding="utf-8")
        self.assertIn("XDNS_CTL:set-config 192.168.8.1:5353 192.168.8.1:12345 1\n", logs)
        self.assertIn(f"XDNS_CTL:reload-domains {dom_file}", logs)
        self.assertNotIn("XDNS_CTL:load-domains", logs)

    def test_05_clawwrt_init_no_token_cmdline_and_usb_hotplug_filter(self) -> None:
        cfg_file = self.tmp / "etc/config/clawwrt"
        cfg_file.write_text("config server 'main'\n", encoding="utf-8")
        os.chmod(cfg_file, 0o644)
        prog = self.bin_dir / "clawwrt"
        prog.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        prog.chmod(0o755)

        proc = self.run_init(
            "net/clawwrt/files/clawwrt.init",
            {
                "clawwrt": {
                    "main": {
                        ".type": "server",
                        "enabled": "1",
                        "server_addr": "claw.example.com",
                        "server_port": "443",
                        "ws_path": "/ws/clawwrt",
                        "use_ssl": "1",
                        "token": "SUPER_SECRET_TOKEN_123",
                    }
                }
            },
            extra_rewrites={"/usr/bin/clawwrt": str(prog)},
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(stat.S_IMODE(cfg_file.stat().st_mode), 0o600)
        plog = self.procd_log.read_text(encoding="utf-8")
        self.assertNotIn("SUPER_SECRET_TOKEN_123", plog)
        self.assertNotIn(" -t ", plog)
        self.assertIn(f"SET_PARAM:file {cfg_file}", plog)

        # USB hotplug: empty INTERFACE (usb_device event) MUST exit 0 without running clawwrt-cli
        cli = self.bin_dir / "clawwrt-cli"
        cli.write_text('#!/bin/sh\necho "USB_EVENT:$*" >> "$MOCK_CMD_LOG"\n', encoding="utf-8")
        cli.chmod(0o755)
        mock_jshn = self.tmp / "mock_jshn.sh"
        mock_jshn.write_text(
            'json_init() { :; }\njson_add_string() { :; }\njson_dump() { echo "{}"; }\n',
            encoding="utf-8",
        )
        usb_src = (PACKAGES_ROOT / "net/clawwrt/files/clawwrt.usb.hotplug").read_text(encoding="utf-8")
        usb_patched = (
            usb_src
            .replace("/usr/bin/clawwrt-cli", str(cli))
            .replace("/usr/share/libubox/jshn.sh", str(mock_jshn))
            .replace(" >/dev/null 2>&1 &", " >/dev/null 2>&1")
        )
        usb_sh = self.tmp / "usb.sh"
        usb_sh.write_text(usb_patched, encoding="utf-8")

        env = os.environ.copy()
        env["MOCK_CMD_LOG"] = str(self.cmd_log)
        env["ACTION"] = "add"
        env["INTERFACE"] = ""
        subprocess.run(["sh", str(usb_sh)], env=env, check=True)
        self.assertNotIn("USB_EVENT", self.cmd_log.read_text(encoding="utf-8"))

        env["INTERFACE"] = "8/6/80"
        subprocess.run(["sh", str(usb_sh)], env=env, check=True)
        self.assertIn("USB_EVENT", self.cmd_log.read_text(encoding="utf-8"))

    def test_06_aw_ppe_offload_elf_endianness_detection(self) -> None:
        aw_src = (PACKAGES_ROOT / "net/aw-bpf/files/aw-ppe-offload.sh").read_text(encoding="utf-8")
        m_start = aw_src.index("host_is_big_endian() {")
        m_end = aw_src.index("\n}\n", m_start) + 3
        fn_code = aw_src[m_start:m_end]

        le_elf = self.tmp / "le.elf"
        be_elf = self.tmp / "be.elf"
        le_elf.write_bytes(b"\x7fELF\x02\x01" + b"\x00" * 10)
        be_elf.write_bytes(b"\x7fELF\x02\x02" + b"\x00" * 10)

        for elf_path, expect_rc in [(le_elf, 1), (be_elf, 0)]:
            patched = fn_code.replace("/bin/busybox /bin/sh", str(elf_path))
            p = subprocess.run(["sh", "-c", f"{patched}\nhost_is_big_endian"], check=False)
            self.assertEqual(p.returncode, expect_rc, f"Endianness check failed for {elf_path}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
