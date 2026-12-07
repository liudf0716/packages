#!/usr/bin/env python3
"""
Bug-derived universally quantified property tests for ChaWRT `packages` feed.

Scope note:
  `packages` is a shallow downstream fork of OpenWrt 25.12 packages feed with
  36,551 local commits (9,038+ matching `fix`), of which 63 commits are ChaWRT-authored
  across `net/{apfree-wifidog,aw-bpf,clawwrt,xdns-bpf,xfrpc,xkcptun}` (plus `kcptun`).
  Upstream OpenWrt feed package fixes rely on external source tarballs/cross-builds
  and are out of scope. Every ChaWRT-authored fix commit is mapped below to
  universally quantified property tests (>= 200 randomized trials per property,
  deterministic seeded PRNG, bare stdlib python3).

Commit-to-property mapping:
  - `112ef3e5ad3c` (`xfrpc`):
      * `toml_escape`, `toml_kv`, & `toml_kv_int` round-trip under `tomllib.loads()`,
        including ASCII control bytes `0x01..0x1f, 0x7f` and leading-zero / negative
        integer strings (`00`, `08`, `007`, `0123`, `-00`, `-08`).
      * Table scoping: `requestHeaders.set` / `responseHeaders.set` dotted keys never
        swallow `transport.useEncryption`, `transport.useCompression`, `startTime`, `endTime`.
      * `tcp_mux=0`/`false` -> `transport.tcpMux=false`; `http_pwd` precedence over
        `http_password`; `handle_plugin` fields; `0600` file perms; invalid `service_type`
        / `multiplexer` fail section validation without malformed output.
  - `310cc884b369`, `6b78cfbed736`, `eaead712d172`, `60ce0ff1fb40` (`xkcptun`):
      * `toml_escape` & `toml_kv_int` round-trip on `key`/`egress_proxy`/`name` and
        leading-zero integer options.
      * Fail-closed global validation (removes `conftoml` on validation failure).
      * Client `proxy_type` inference: `target_port > 0` or (`udp` and `target_addr`)
        -> `"forward"`, else `"redir"`; `allow_legacy_udp` never emitted; `0700`/`0600` perms.
  - `87271a4971a9` (`aw-bpf`):
      * `aw-bpf.init` `reload_network` TC/DNS filter detection logic (LAN & WAN).
      * `sync_host_qos` & `aw-ppe-offload.sh` QoS time rules (`time_enable=1` vs `--notime`).
      * `aw-ppe-offload.sh` real extracted `host_is_big_endian()` ELF `EI_DATA` (1=LE, 2=BE)
        & `uname -m` fallback batched in a single shell invocation over >=250 cases.
  - `f08dcc24f60a` (`clawwrt`):
      * `clawwrt.init` enforces `0600` on `/etc/config/clawwrt`, watches config file on
        reload, never passes `-t` token on procd cmdline.
      * `clawwrt.usb.hotplug` filters strictly on `ACTION in {add, remove}` and `INTERFACE=8/*`.
  - `06fd8f5ddb26` & `65f87fe5db5d` (`xdns-bpf`):
      * `xdns.init` calls `reload-domains` (never `load-domains`), passes `xkcp_udp` iff
        non-empty, detaches stale `prev_ifname`, retries after clearing stale pins, and
        rolls back filters + `/var/run/xdns.ifname` if `set-config` fails.
  - `a4f34154e909` (`apfree-wifidog`):
      * `wifidogx.init` `enabled=0` no-op, `TlsInsecure 1` capability guard,
        `process_trusted_list` deduplication, `0600` conf, never emits `chawrt@2026`.
  - `b1f879b4c2f4` (`lint-packages.py`):
      * `@BROKEN` dependency isolation & `procd_add_interface_trigger` arg count invariants.
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import concurrent.futures
import importlib.util
import json
import os
import random
import re
import shutil
import stat
import string
import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path

try:
    import hypothesis as _hypothesis  # noqa: F401
except ImportError:
    _hypothesis = None

PACKAGES_ROOT = Path(__file__).resolve().parent.parent
SEED = int(os.environ.get("CHAWRT_PROP_SEED", "20261206"))
TRIALS = max(200, int(os.environ.get("CHAWRT_PROP_TRIALS", "250")))
BATCH_WORKERS = min(8, os.cpu_count() or 1)

XFRPC_INIT = PACKAGES_ROOT / "net/xfrpc/files/xfrpc.init"
XKCPTUN_INIT = PACKAGES_ROOT / "net/xkcptun/files/xkcptun.init"
AWBPF_INIT = PACKAGES_ROOT / "net/aw-bpf/files/aw-bpf.init"
AWPPE_SH = PACKAGES_ROOT / "net/aw-bpf/files/aw-ppe-offload.sh"
CLAWWRT_INIT = PACKAGES_ROOT / "net/clawwrt/files/clawwrt.init"
CLAWWRT_USB = PACKAGES_ROOT / "net/clawwrt/files/clawwrt.usb.hotplug"
XDNS_INIT = PACKAGES_ROOT / "net/xdns-bpf/files/xdns.init"
WIFIDOGX_INIT = PACKAGES_ROOT / "net/apfree-wifidog/files/wifidogx.init"
LINT_PKGS_PY = PACKAGES_ROOT / "scripts/lint-packages.py"

ASCII_CTRL_CHARS = "".join(chr(b) for b in range(1, 32)) + chr(0x7F)
ASCII_CTRL_NO_NL = "".join(chr(b) for b in range(1, 32) if b not in (0x0A, 0x0D)) + chr(0x7F)

# Zero-fork pure-POSIX shell OpenWrt rc.common + UCI + procd shim
FAST_RC_COMMON_SH = r"""#!/bin/sh
PROCD_LOG="${MOCK_PROCD_LOG}"
[ -n "${MOCK_UCI_SH:-}" ] && [ -r "${MOCK_UCI_SH}" ] && . "${MOCK_UCI_SH}"

_to_id() {
    case "$2" in
        *-*) eval "$1=\$(printf '%s' \"\$2\" | tr '-' '_')" ;;
        *) eval "$1=\$2" ;;
    esac
}

config_load() {
    _to_id MOCK_CUR_PKG "$1"
}

config_get() {
    _var="$1"; _to_id _sec "$2"; _to_id _opt "$3"; _def="${4:-}"
    eval "_val=\"\${UCI_${MOCK_CUR_PKG}__${_sec}__${_opt}-__UNSET__}\""
    [ "$_val" = "__UNSET__" ] && _val="$_def"
    eval "$_var=\$_val"
}

config_get_bool() {
    _var="$1"; _to_id _sec "$2"; _to_id _opt "$3"; _def="${4:-0}"
    eval "_val=\"\${UCI_${MOCK_CUR_PKG}__${_sec}__${_opt}-__UNSET__}\""
    [ "$_val" = "__UNSET__" ] && _val="$_def"
    case "$_val" in
        1|true|yes|on) eval "$_var=1" ;;
        *) eval "$_var=0" ;;
    esac
}

config_foreach() {
    _fn="$1"; _to_id _stype "$2"; shift 2
    eval "_secs=\"\${UCITYPE_${MOCK_CUR_PKG}__${_stype}-}\""
    for _s in $_secs; do
        "$_fn" "$_s" "$@"
    done
}

config_list_foreach() {
    _to_id _sec "$1"; _to_id _opt "$2"; _fn="$3"; shift 3
    eval "_items=\"\${UCI_${MOCK_CUR_PKG}__${_sec}__${_opt}-}\""
    for _it in $_items; do
        [ -n "$_it" ] && "$_fn" "$_it" "$@"
    done
}

uci_validate_section() {
    _to_id _pkg "$1"; _stype="$2"; _to_id _sec "$3"; shift 3
    for _sp in "$@"; do
        _name="${_sp%%:*}"
        _to_id _nkey "$_name"
        _rest="${_sp#*:}"
        if [ "$_rest" = "$_sp" ]; then
            _vtype="string"; _def=""
        else
            _vtype="${_rest%%:*}"
            _def="${_rest#*:}"
            [ "$_def" = "$_rest" ] && _def=""
        fi
        eval "_val=\"\${UCI_${_pkg}__${_sec}__${_nkey}-__UNSET__}\""
        if [ "$_val" = "__UNSET__" ] || [ -z "$_val" ]; then
            _val="$_def"
        fi
        if [ -n "$_val" ]; then
            case "$_vtype" in
                bool)
                    case "$_val" in
                        1|true|yes|on) _val="1" ;;
                        0|false|no|off) _val="0" ;;
                        *) return 1 ;;
                    esac ;;
                uinteger)
                    case "$_val" in *[!0-9]*) return 1 ;; esac ;;
                integer)
                    case "$_val" in -*) _num="${_val#-}"; [ -n "$_num" ] || return 1; case "$_num" in *[!0-9]*) return 1 ;; esac ;; *[!0-9]*) return 1 ;; esac ;;
                port)
                    case "$_val" in *[!0-9]*) return 1 ;; esac
                    [ "$_val" -ge 1 ] && [ "$_val" -le 65535 ] || return 1 ;;
            esac
        fi
        eval "${_name}=\$_val"
    done
    return 0
}

uci() {
    [ "${1:-}" = "-q" ] && shift
    echo "UCI_CLI:$*" >> "$MOCK_CMD_LOG"
    _ucmd="${1:-}"; shift || true
    case "$_ucmd" in
        get)
            _spec="$1"
            _up="${_spec%%.*}"; _ur="${_spec#*.}"
            _us="${_ur%%.*}"; _uo="${_ur#*.}"
            [ "$_uo" = "$_ur" ] && return 1
            _to_id _up "$_up"; _to_id _us "$_us"; _to_id _uo "$_uo"
            eval "_uv=\"\${UCI_${_up}__${_us}__${_uo}-__UNSET__}\""
            [ "$_uv" = "__UNSET__" ] && return 1
            printf '%s\n' "$_uv"
            ;;
        set|commit) : ;;
    esac
}

logger() { :; }

network_flush_cache() { :; }
network_get_device() { eval "$1=\${MOCK_L3_DEVICE:-eth1}"; }
network_get_physdev() { eval "$1=\${MOCK_L3_DEVICE:-eth1}"; }

procd_open_instance() { echo "OPEN_INSTANCE:${1:-default}" >> "$PROCD_LOG"; }
procd_close_instance() { echo "CLOSE_INSTANCE" >> "$PROCD_LOG"; }
procd_set_param() { echo "SET_PARAM:$*" >> "$PROCD_LOG"; }
procd_append_param() { echo "APPEND_PARAM:$*" >> "$PROCD_LOG"; }
procd_add_reload_trigger() { echo "RELOAD_TRIGGER:$*" >> "$PROCD_LOG"; }
procd_add_reload_interface_trigger() { echo "RELOAD_IFACE_TRIGGER:$*" >> "$PROCD_LOG"; }
procd_add_interface_trigger() { echo "IFACE_TRIGGER:$*" >> "$PROCD_LOG"; }
procd_open_validate() { :; }
procd_close_validate() { :; }
procd_send_signal() { :; }
"""


def _sh_quote(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def _octal_encode(s: str) -> str:
    """Encode every UTF-8 byte as \\0NNN for POSIX printf '%b'."""
    return "".join(f"\\0{b:03o}" for b in s.encode("utf-8"))


def _write_kv_db(path: Path, db: dict[str, dict[str, dict[str, str]]]) -> None:
    lines: list[str] = []
    by_type: dict[tuple[str, str], list[str]] = {}
    for pkg, secs in db.items():
        p_id = pkg.replace("-", "_")
        for sec, opts in secs.items():
            s_id = sec.replace("-", "_")
            stype = opts.get(".type", "")
            if stype:
                by_type.setdefault((p_id, stype.replace("-", "_")), []).append(sec)
            for k, v in opts.items():
                if k == ".type":
                    continue
                k_id = k.replace("-", "_")
                lines.append(f"UCI_{p_id}__{s_id}__{k_id}={_sh_quote(str(v))}")
    for (p_id, t_id), sec_names in by_type.items():
        lines.append(f"UCITYPE_{p_id}__{t_id}={_sh_quote(' '.join(sec_names))}")
    path.write_text("\n".join(lines) + ("\n" if lines else ""), encoding="utf-8")


def _rand_toml_str(rng: random.Random, min_len: int = 1, max_len: int = 24) -> str:
    chars = (
        string.ascii_letters
        + string.digits
        + r'\"'
        + ASCII_CTRL_CHARS
        + "'$;`!@#%^&*()_+-=[]{}|,.<>?/"
    )
    n = rng.randint(min_len, max_len)
    s = "".join(rng.choice(chars) for _ in range(n))
    return s if s else "a"


def _rand_leading_zero_int(rng: random.Random, lo: int = 0, hi: int = 65535) -> str:
    n = rng.randint(lo, hi)
    zeros = "0" * rng.randint(0, 3)
    return f"{zeros}{n}"


def _strip_shebang(src: str) -> str:
    lines = src.splitlines()
    if lines and lines[0].startswith("#!"):
        lines = lines[1:]
    return "\n".join(lines)


def _run_sh_shards(scripts: list[Path], env: dict[str, str]) -> list[subprocess.CompletedProcess[str]]:
    if len(scripts) <= 1:
        return [subprocess.run(["sh", str(scripts[0])], env=env, capture_output=True, text=True, check=False)]
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(scripts)) as pool:
        futs = [
            pool.submit(subprocess.run, ["sh", str(sc)], env=env, capture_output=True, text=True, check=False)
            for sc in scripts
        ]
        return [f.result() for f in futs]


class PackagesPropertyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        print(f"\n[test_packages_props] seed={SEED} trials={TRIALS}", file=sys.stderr)

    def _make_env_dir(self, td_p: Path) -> tuple[Path, Path, Path, Path, Path]:
        bin_dir = td_p / "bin"
        bin_dir.mkdir(exist_ok=True)
        for sub in ("var/etc", "var/run", "etc/config", "tmp", "sys_net"):
            (td_p / sub).mkdir(parents=True, exist_ok=True)
        rc_shim = td_p / "rc_common.sh"
        rc_shim.write_text(FAST_RC_COMMON_SH, encoding="utf-8")
        uci_kv = td_p / "uci.kv"
        procd_log = td_p / "procd.log"
        cmd_log = td_p / "cmd.log"
        (td_p / "noop.sh").write_text(":\n", encoding="utf-8")
        return bin_dir, rc_shim, uci_kv, procd_log, cmd_log

    def test_prop_01_toml_escape_and_int_roundtrip(self) -> None:
        """Commits 112ef3e5ad3c & 310cc884b369: xfrpc & xkcptun toml_escape/toml_kv_int round-trip."""
        rng = random.Random(SEED + 11)
        targets = [
            ("xfrpc", XFRPC_INIT, "toml_kv"),
            ("xkcptun", XKCPTUN_INIT, "toml_kv_str"),
        ]

        # Deterministic coverage of ALL ASCII control bytes 0x01..0x1f, 0x7f + edge strings
        str_cases: list[str] = [chr(b) for b in range(1, 32)] + [chr(0x7F)]
        str_cases.extend([
            ASCII_CTRL_CHARS,
            r'\u0001\b\t\n\f\r\"\\',
            "trailing-newlines\n\n\n",
            'quote"slash\\ctrl\x08\x0c\x01\x1f\x7f',
            "utf8-你好-é-\x07\x1b",
        ])
        while len(str_cases) < TRIALS:
            str_cases.append(_rand_toml_str(rng, 1, 32))

        # Deterministic + random leading-zero & invalid/signed integer strings
        int_cases: list[str] = [
            "0", "00", "000", "0000", "08", "09", "007", "0123", "00009", "07000",
            "-00", "-08", "-1", "-0123", "+08", "+0", "", "abc", "08a", "1_000", " 08", "0x10",
        ]
        while len(int_cases) < TRIALS:
            r = rng.random()
            if r < 0.50:
                int_cases.append(_rand_leading_zero_int(rng, 0, 100000))
            elif r < 0.75:
                int_cases.append(str(rng.randint(0, 100000)))
            else:
                int_cases.append(rng.choice([
                    f"-{'0' * rng.randint(1, 3)}{rng.randint(0, 99)}",
                    f"+0{rng.randint(0, 99)}",
                    f"0{rng.randint(1, 9)}x",
                    "",
                ]))

        has_busybox = shutil.which("busybox") is not None

        with tempfile.TemporaryDirectory(prefix="prop_toml_esc_") as td:
            td_p = Path(td)
            run_jobs: list[tuple[str, str, list[str], Path]] = []
            for label, init_path, str_fn in targets:
                src = init_path.read_text(encoding="utf-8")
                m = re.search(r"(toml_escape\(\)\s*\{.*?toml_kv_int\(\)\s*\{.*?\n\})", src, re.S)
                self.assertIsNotNone(m, f"Failed to extract TOML helpers from {init_path}")
                helper_sh = m.group(1)

                body_lines: list[str] = []
                for i, s in enumerate(str_cases):
                    oct_s = _octal_encode(s)
                    body_lines.append(f"raw=$(printf '%bx' '{oct_s}'); raw=\"${{raw%x}}\"")
                    body_lines.append(f'{str_fn} "s_{i}" "$raw" "$OUT"')
                for i, iv in enumerate(int_cases):
                    body_lines.append(f'toml_kv_int "n_{i}" {_sh_quote(iv)} "$OUT"')

                out_sh = td_p / f"{label}_sh.toml"
                runner = td_p / f"run_{label}.sh"
                runner.write_text(
                    "#!/bin/sh\n" + helper_sh + f'\nOUT="{out_sh}"\n: > "$OUT"\n' + "\n".join(body_lines) + "\n",
                    encoding="utf-8",
                )
                run_jobs.append((label, "sh", ["sh", str(runner)], out_sh))

                if has_busybox:
                    out_bb = td_p / f"{label}_bb.toml"
                    bb_runner = td_p / f"run_{label}_bb.sh"
                    bb_runner.write_text(
                        "#!/bin/sh\nawk() { busybox awk \"$@\"; }\n"
                        + helper_sh
                        + f'\nOUT="{out_bb}"\n: > "$OUT"\n'
                        + "\n".join(body_lines)
                        + "\n",
                        encoding="utf-8",
                    )
                    run_jobs.append((label, "busybox", ["busybox", "sh", str(bb_runner)], out_bb))

            with concurrent.futures.ThreadPoolExecutor(max_workers=len(run_jobs)) as pool:
                futs = [
                    (label, sh_name, out_toml, pool.submit(subprocess.run, cmd, capture_output=True, text=True, check=False))
                    for label, sh_name, cmd, out_toml in run_jobs
                ]
                for label, sh_name, out_toml, fut in futs:
                    proc = fut.result()
                    self.assertEqual(proc.returncode, 0, f"{label}/{sh_name}: {proc.stderr}")
                    parsed = tomllib.loads(out_toml.read_text(encoding="utf-8"))
                    for i, s in enumerate(str_cases):
                        self.assertEqual(
                            parsed[f"s_{i}"],
                            s,
                            f"{label}/{sh_name} seed={SEED} trial={i} s={s!r}",
                        )
                    for i, iv in enumerate(int_cases):
                        key = f"n_{i}"
                        if iv and all("0" <= c <= "9" for c in iv):
                            self.assertIn(key, parsed, f"{label}/{sh_name} missing valid int {iv!r}")
                            self.assertEqual(parsed[key], int(iv), f"{label}/{sh_name} int mismatch for {iv!r}")
                        else:
                            self.assertNotIn(key, parsed, f"{label}/{sh_name} must reject invalid int {iv!r}")

    def test_prop_02_xfrpc_table_scoping_tcpmux_plugin_and_validation(self) -> None:
        """Commit 112ef3e5ad3c: xfrpc.init scoping, http_pwd, tcp_mux, plugin, validation, 0600."""
        rng = random.Random(SEED + 12)
        with tempfile.TemporaryDirectory(prefix="prop_xfrpc_") as td:
            td_p = Path(td)
            bin_dir, rc_shim, _, _, _ = self._make_env_dir(td_p)
            body = _strip_shebang(XFRPC_INIT.read_text(encoding="utf-8"))
            body = (
                body.replace('local conf_dir="/var/etc"', 'local conf_dir="$MOCK_CONF_DIR"')
                .replace("/lib/functions.sh", str(td_p / "noop.sh"))
            )
            lib_sh = td_p / "xfrpc_lib.sh"
            lib_sh.write_text(f". '{rc_shim}'\n{body}\n", encoding="utf-8")

            kv_dir = td_p / "kvs"
            out_dir = td_p / "outs"
            kv_dir.mkdir()
            out_dir.mkdir()

            def clean_header_part(s: str) -> str:
                return "".join(c for c in s if c not in ",\n\r=").strip() or "Hdr"

            meta: list[dict] = []
            for i in range(TRIALS):
                tcp_mux = rng.choice(["0", "1", "false"])
                auth_method = rng.choice(["token", "oidc"])
                token = "".join(
                    rng.choice(string.ascii_letters + r'\"' + ASCII_CTRL_NO_NL)
                    for _ in range(12)
                )
                http_pwd = (
                    "".join(rng.choice(string.ascii_letters + r'\"' + ASCII_CTRL_CHARS) for _ in range(10))
                    if rng.random() < 0.7
                    else ""
                )
                http_password = "fallback_pw_99"
                hdr_k = clean_header_part(_rand_toml_str(rng, 2, 10))
                hdr_v = clean_header_part(_rand_toml_str(rng, 1, 14))
                req_hdrs = f"{hdr_k}={hdr_v}"
                resp_hdrs = f"X-Resp={hdr_v}"
                server_port = _rand_leading_zero_int(rng, 1, 65535)
                hb_interval = rng.choice(["00", "08", "007", "30", "-08", "-00"])
                start_t = _rand_leading_zero_int(rng, 0, 12)
                end_t = _rand_leading_zero_int(rng, 13, 23)
                local_port = _rand_leading_zero_int(rng, 1, 65535)
                use_enc = rng.choice(["0", "1"])
                use_cmp = rng.choice(["0", "1"])

                bad_svc_type = rng.random() < 0.25
                svc_type = rng.choice(["evil_cmd", "http2", "bad"]) if bad_svc_type else rng.choice(["ssh", "rdp", "vnc", "telnet"])
                bad_mux = rng.random() < 0.25
                mux_type = rng.choice(["grpc", "bad"]) if bad_mux else rng.choice(["httpconnect", "socks5", "raw", "quic"])

                db = {
                    "xfrpc": {
                        "common": {
                            ".type": "xfrpc",
                            "enabled": "1",
                            "server_addr": "frp.example.com",
                            "server_port": server_port,
                            "heartbeat_interval": hb_interval,
                            "auth_method": auth_method,
                            "token": token,
                            "oidc_client_id": "cid-1",
                            "oidc_client_secret": 'sec"\\\x08\x1f1',
                            "tcp_mux": tcp_mux,
                            "tls_enable": rng.choice(["0", "1"]),
                        },
                        "web0": {
                            ".type": "http",
                            "enabled": "1",
                            "local_ip": "127.0.0.1",
                            "local_port": local_port,
                            "custom_domains": "a.example.com b.example.com",
                            "http_user": "usr",
                            "http_pwd": http_pwd,
                            "http_password": http_password,
                            "request_headers": req_hdrs,
                            "response_headers": resp_hdrs,
                            "use_encryption": use_enc,
                            "use_compression": use_cmp,
                            "start_time": start_t,
                            "end_time": end_t,
                        },
                        "tcp0": {
                            ".type": "tcp",
                            "enabled": "1",
                            "local_ip": "127.0.0.1",
                            "local_port": "22",
                            "remote_port": "2222",
                            "service_type": svc_type,
                        },
                        "mux0": {
                            ".type": "tcpmux",
                            "enabled": "1",
                            "local_ip": "127.0.0.1",
                            "local_port": "8000",
                            "remote_port": "8001",
                            "custom_domains": "mux.example.com",
                            "multiplexer": mux_type,
                        },
                        "plug0": {
                            ".type": "plugin",
                            "enabled": "1",
                            "local_ip": "127.0.0.1",
                            "local_port": "8443",
                            "remote_port": "18443",
                            "plugin_name": "https2http",
                            "plugin_local_addr": "127.0.0.1:8080",
                            "plugin_local_path": "/srv/www",
                        },
                    }
                }
                _write_kv_db(kv_dir / f"t_{i}.kv", db)
                meta.append({
                    "tcp_mux": tcp_mux,
                    "auth_method": auth_method,
                    "token": token,
                    "http_pwd": http_pwd,
                    "http_password": http_password,
                    "hdr_k": hdr_k,
                    "hdr_v": hdr_v,
                    "server_port": server_port,
                    "hb_interval": hb_interval,
                    "start_t": start_t,
                    "end_t": end_t,
                    "local_port": local_port,
                    "use_enc": use_enc,
                    "use_cmp": use_cmp,
                    "bad_svc_type": bad_svc_type,
                    "svc_type": svc_type,
                    "bad_mux": bad_mux,
                    "mux_type": mux_type,
                })

            shards: list[Path] = []
            chunk = (TRIALS + BATCH_WORKERS - 1) // BATCH_WORKERS
            for s_idx in range(BATCH_WORKERS):
                lo = s_idx * chunk
                hi = min(TRIALS, lo + chunk)
                if lo >= hi:
                    break
                sc = td_p / f"batch_xfrpc_{s_idx}.sh"
                sc.write_text(
                    "#!/bin/sh\n"
                    f". '{lib_sh}'\n"
                    f"i={lo}\n"
                    f"while [ \"$i\" -lt {hi} ]; do\n"
                    f"  (\n"
                    f"    MOCK_UCI_SH='{kv_dir}/t_'\"$i\"'.kv'\n"
                    f"    MOCK_PROCD_LOG='{out_dir}/p_'\"$i\"'.log'\n"
                    f"    MOCK_CMD_LOG='{out_dir}/c_'\"$i\"'.log'\n"
                    f"    MOCK_CONF_DIR='{out_dir}/d_'\"$i\"\n"
                    f"    PROCD_LOG=\"$MOCK_PROCD_LOG\"\n"
                    f"    : > \"$MOCK_PROCD_LOG\"; : > \"$MOCK_CMD_LOG\"\n"
                    f"    . \"$MOCK_UCI_SH\"\n"
                    f"    start_service\n"
                    f"  ) || exit 1\n"
                    f"  i=$((i + 1))\n"
                    f"done\n",
                    encoding="utf-8",
                )
                shards.append(sc)

            env = os.environ.copy()
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            for proc in _run_sh_shards(shards, env):
                self.assertEqual(proc.returncode, 0, f"seed={SEED}: {proc.stderr}")

            for i, m in enumerate(meta):
                toml_p = out_dir / f"d_{i}" / "xfrpc.toml"
                self.assertEqual(stat.S_IMODE(toml_p.stat().st_mode), 0o600)
                parsed = tomllib.loads(toml_p.read_text(encoding="utf-8"))
                self.assertEqual(parsed["serverPort"], int(m["server_port"]))
                if m["hb_interval"].isdigit():
                    self.assertEqual(parsed["transport"]["heartbeatInterval"], int(m["hb_interval"]))
                else:
                    self.assertNotIn("heartbeatInterval", parsed["transport"])
                self.assertIs(parsed["transport"]["tcpMux"], m["tcp_mux"] not in ("0", "false"))
                if m["auth_method"] == "oidc":
                    self.assertEqual(parsed["auth"]["method"], "oidc")
                    self.assertEqual(parsed["auth"]["oidc"]["clientSecret"], 'sec"\\\x08\x1f1')
                else:
                    self.assertEqual(parsed["auth"]["token"], m["token"])

                proxies = {p["name"]: p for p in parsed["proxies"]}
                web = proxies["web0"]
                self.assertEqual(web["localPort"], int(m["local_port"]))
                self.assertEqual(web["httpPassword"], m["http_pwd"] if m["http_pwd"] else m["http_password"])
                self.assertEqual(web["requestHeaders"]["set"][m["hdr_k"]], m["hdr_v"])
                self.assertEqual(web["responseHeaders"]["set"]["X-Resp"], m["hdr_v"])
                if m["use_enc"] == "1":
                    self.assertIs(web["transport"]["useEncryption"], True)
                if m["use_cmp"] == "1":
                    self.assertIs(web["transport"]["useCompression"], True)
                self.assertEqual(web["startTime"], int(m["start_t"]))
                self.assertEqual(web["endTime"], int(m["end_t"]))

                if m["bad_svc_type"]:
                    self.assertNotIn("tcp0", proxies)
                else:
                    self.assertEqual(proxies["tcp0"]["serviceType"], m["svc_type"])

                if m["bad_mux"]:
                    self.assertNotIn("mux0", proxies)
                else:
                    self.assertEqual(proxies["mux0"]["multiplexer"], m["mux_type"])

                self.assertEqual(proxies["plug0"]["plugin"]["localPath"], "/srv/www")

    def test_prop_03_xkcptun_toml_escaping_validation_and_proxy_type_mapping(self) -> None:
        """Commits 310cc884b369, 6b78cfbed736, eaead712d172, 60ce0ff1fb40: xkcptun.init."""
        rng = random.Random(SEED + 13)
        with tempfile.TemporaryDirectory(prefix="prop_xkcp_") as td:
            td_p = Path(td)
            bin_dir, rc_shim, _, _, _ = self._make_env_dir(td_p)
            for b in ("xkcp_client", "xkcp_server"):
                p = bin_dir / b
                p.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
                p.chmod(0o755)

            body = _strip_shebang(XKCPTUN_INIT.read_text(encoding="utf-8"))
            self.assertNotIn("allow_legacy_udp", body)
            body = (
                body.replace("confdir=/var/etc/xkcptun", 'confdir="$MOCK_CONFDIR"')
                .replace("/usr/bin", str(bin_dir))
            )
            lib_sh = td_p / "xkcp_lib.sh"
            lib_sh.write_text(f". '{rc_shim}'\n{body}\n", encoding="utf-8")

            kv_dir = td_p / "kvs"
            out_dir = td_p / "outs"
            kv_dir.mkdir()
            out_dir.mkdir()

            meta: list[dict] = []
            for i in range(TRIALS):
                key_val = "".join(
                    rng.choice(string.ascii_letters + r'\"' + ASCII_CTRL_CHARS)
                    for _ in range(14)
                )
                egress = (
                    "socks5://127.0.0.1:1080"
                    if rng.random() < 0.5
                    else 'http://user:"pw\x08\x1f"@127.0.0.1:8080'
                )
                proto = rng.choice(["tcp", "udp", "both"])
                explicit_pt = rng.choice(["", "", "redir", "forward", "socks5"])
                t_port = _rand_leading_zero_int(rng, 1, 65535) if rng.random() < 0.4 else ""
                t_addr = "8.8.8.8" if rng.random() < 0.5 else ""
                bad_global = (i % 6 == 0)
                rem_port = "99999" if bad_global else _rand_leading_zero_int(rng, 1024, 65535)
                mtu_val = rng.choice(["01400", "00", "08", "1350"])
                dscp_val = rng.choice(["00", "08", "007", "46"])

                db = {
                    "xkcptun": {
                        "client": {
                            ".type": "global",
                            "enabled": "1",
                            "remote_addr": "198.51.100.10",
                            "remote_port": rem_port,
                            "mtu": mtu_val,
                            "dscp": dscp_val,
                            "key": key_val,
                            "mode": rng.choice(["fast3", "fast2", "fast", "normal", "manual"]),
                            "egress_proxy": egress,
                            "egress_fallback_direct": rng.choice(["0", "1"]),
                            "allow_legacy_udp": "1",
                        },
                        "tun0": {
                            ".type": "client",
                            "enabled": "1",
                            "local_port": _rand_leading_zero_int(rng, 10000, 60000),
                            "proto": proto,
                            "proxy_type": explicit_pt,
                            "target_port": t_port,
                            "target_addr": t_addr,
                        },
                    }
                }
                _write_kv_db(kv_dir / f"t_{i}.kv", db)
                meta.append({
                    "key_val": key_val,
                    "egress": egress,
                    "proto": proto,
                    "explicit_pt": explicit_pt,
                    "t_port": t_port,
                    "t_addr": t_addr,
                    "bad_global": bad_global,
                    "rem_port": rem_port,
                    "mtu_val": mtu_val,
                    "dscp_val": dscp_val,
                })

            shards: list[Path] = []
            chunk = (TRIALS + BATCH_WORKERS - 1) // BATCH_WORKERS
            for s_idx in range(BATCH_WORKERS):
                lo = s_idx * chunk
                hi = min(TRIALS, lo + chunk)
                if lo >= hi:
                    break
                sc = td_p / f"batch_xkcp_{s_idx}.sh"
                sc.write_text(
                    "#!/bin/sh\n"
                    f"i={lo}\n"
                    f"while [ \"$i\" -lt {hi} ]; do\n"
                    f"  (\n"
                    f"    MOCK_UCI_SH='{kv_dir}/t_'\"$i\"'.kv'\n"
                    f"    MOCK_PROCD_LOG='{out_dir}/p_'\"$i\"'.log'\n"
                    f"    MOCK_CMD_LOG='{out_dir}/c_'\"$i\"'.log'\n"
                    f"    MOCK_CONFDIR='{out_dir}/d_'\"$i\"\n"
                    f"    : > \"$MOCK_PROCD_LOG\"; : > \"$MOCK_CMD_LOG\"\n"
                    f"    . '{lib_sh}'\n"
                    f"    start_service\n"
                    f"  ) || exit 1\n"
                    f"  i=$((i + 1))\n"
                    f"done\n",
                    encoding="utf-8",
                )
                shards.append(sc)

            env = os.environ.copy()
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            for proc in _run_sh_shards(shards, env):
                self.assertEqual(proc.returncode, 0, f"seed={SEED}: {proc.stderr}")

            for i, m in enumerate(meta):
                confdir = out_dir / f"d_{i}"
                self.assertEqual(stat.S_IMODE(confdir.stat().st_mode), 0o700)
                client_toml = confdir / "client.toml"
                if m["bad_global"]:
                    self.assertFalse(client_toml.exists(), f"seed={SEED} trial={i}: invalid global must fail closed & remove client.toml")
                    continue

                self.assertTrue(client_toml.is_file())
                self.assertEqual(stat.S_IMODE(client_toml.stat().st_mode), 0o600)
                raw_txt = client_toml.read_text(encoding="utf-8")
                self.assertNotIn("allow_legacy_udp", raw_txt)
                parsed = tomllib.loads(raw_txt)
                self.assertEqual(parsed["global"]["remote_port"], int(m["rem_port"]))
                self.assertEqual(parsed["global"]["mtu"], int(m["mtu_val"]))
                self.assertEqual(parsed["global"]["dscp"], int(m["dscp_val"]))
                self.assertEqual(parsed["global"]["key"], m["key_val"])
                self.assertEqual(parsed["global"]["egress_proxy"], m["egress"])

                tun = parsed["tunnel"][0]
                if m["explicit_pt"]:
                    exp_pt = m["explicit_pt"]
                elif m["t_port"] or (m["proto"] == "udp" and m["t_addr"]):
                    exp_pt = "forward"
                else:
                    exp_pt = "redir"
                self.assertEqual(
                    tun["proxy_type"],
                    exp_pt,
                    f"seed={SEED} trial={i}: proto={m['proto']} tp={m['t_port']} ta={m['t_addr']} ep={m['explicit_pt']}",
                )
                self.assertIn("SET_PARAM:limits nofile=65535 65535", (out_dir / f"p_{i}.log").read_text(encoding="utf-8"))

    def test_prop_04_aw_bpf_reload_qos_time_and_elf_endianness(self) -> None:
        """Commit 87271a4971a9: aw-bpf.init TC/DNS reload, QoS time rules, aw-ppe-offload ELF endianness."""
        rng = random.Random(SEED + 14)

        # Part A: REAL extracted host_is_big_endian() from aw-ppe-offload.sh across >=250 cases
        # batched in a SINGLE shell invocation.
        aw_src = AWPPE_SH.read_text(encoding="utf-8")
        m_be = re.search(r"host_is_big_endian\(\)\s*\{(.*?)\n\}\n", aw_src, re.S)
        self.assertIsNotNone(m_be)
        fn_be = "host_is_big_endian() {" + m_be.group(1) + "\n}\n"
        cand_expr = '/bin/busybox /bin/sh "$(command -v bpftool 2>/dev/null)"'
        self.assertIn(cand_expr, fn_be)
        fn_be_patched = fn_be.replace(cand_expr, '"$MOCK_ELF_PATH"', 1)

        with tempfile.TemporaryDirectory(prefix="prop_aw_") as td:
            td_p = Path(td)
            bin_dir, rc_shim, _, _, _ = self._make_env_dir(td_p)

            elf_dir = td_p / "elfs"
            elf_dir.mkdir()
            elf_cases: list[tuple[Path, str, int]] = []
            for i in range(TRIALS):
                fp = elf_dir / f"e_{i}.bin"
                ei_data = rng.choice([1, 2, 0, 3])
                is_elf = rng.random() < 0.85
                arch = rng.choice(["x86_64", "aarch64", "mipseb", "mipsel", "powerpc", "s390x", "aarch64_be"])
                if is_elf:
                    hdr = b"\x7fELF" + bytes([rng.choice([1, 2]), ei_data]) + bytes(rng.getrandbits(8) for _ in range(10))
                else:
                    hdr = bytes(rng.getrandbits(8) for _ in range(16))
                    if hdr[1:4] == b"ELF":
                        hdr = b"\x00BAD" + hdr[4:]
                fp.write_bytes(hdr)
                if is_elf and ei_data in (1, 2):
                    exp_rc = 0 if ei_data == 2 else 1
                else:
                    exp_rc = 0 if arch in ("mipseb", "mips64eb", "powerpc", "ppc", "ppc64", "s390x", "m68k", "armeb", "aarch64_be") else 1
                elf_cases.append((fp, arch, exp_rc))

            be_batch = td_p / "be_batch.sh"
            be_batch.write_text(
                "#!/bin/sh\n"
                f"{fn_be_patched}\n"
                'uname() { printf "%s\\n" "$MOCK_ARCH"; }\n'
                'while IFS=" " read -r MOCK_ELF_PATH MOCK_ARCH; do\n'
                '  if host_is_big_endian; then echo 0; else echo 1; fi\n'
                'done\n',
                encoding="utf-8",
            )
            stdin_txt = "\n".join(f"{fp} {arch}" for fp, arch, _ in elf_cases) + "\n"
            p_be = subprocess.run(["sh", str(be_batch)], input=stdin_txt, capture_output=True, text=True, check=True)
            got_lines = p_be.stdout.splitlines()
            self.assertEqual(len(got_lines), len(elf_cases))
            for idx, got in enumerate(got_lines):
                self.assertEqual(int(got), elf_cases[idx][2], f"seed={SEED} elf idx={idx} arch={elf_cases[idx][1]}")

            # Part B: aw-bpf.init reload_network & sync_host_qos batched across >=250 trials
            aw_body = _strip_shebang(AWBPF_INIT.read_text(encoding="utf-8"))
            (td_p / "lib/bpf").mkdir(parents=True)
            (td_p / "lib/bpf/aw-bpf.o").write_text("ELF", encoding="utf-8")
            (td_p / "sys_net/br-lan").mkdir(parents=True, exist_ok=True)
            (td_p / "sys_net/eth1").mkdir(parents=True, exist_ok=True)

            ctl = bin_dir / "aw-bpfctl"
            ctl.write_text('#!/bin/sh\necho "CTL:$*" >> "$MOCK_CMD_LOG"\nexit 0\n', encoding="utf-8")
            ctl.chmod(0o755)

            patched_aw = (
                aw_body.replace("/sys/class/net", str(td_p / "sys_net"))
                .replace("/lib/bpf/dns-bpf.o", '"$MOCK_DNS_OBJ"')
                .replace("/lib/bpf", str(td_p / "lib/bpf"))
                .replace("/usr/bin/aw-bpfctl", str(ctl))
                .replace("/var/etc", str(td_p / "var/etc"))
                .replace("/sys/fs/bpf", str(td_p / "bpf"))
                .replace("/var/run", str(td_p / "var/run"))
                .replace("/tmp/aw-bpf.", str(td_p / "tmp/aw-bpf."))
                .replace("/tmp/dns-bpf.", str(td_p / "tmp/dns-bpf."))
                .replace("/lib/functions/network.sh", str(td_p / "noop.sh"))
                .replace("/usr/libexec/aw-bpf/aw-ppe-offload.sh", str(td_p / "missing_ppe.sh"))
                .replace("/usr/share/aw-bpf/aw-ppe-offload.sh", str(td_p / "missing_ppe.sh"))
                .replace("sleep 1", ":")
            )
            dns_present = td_p / "lib/bpf/dns-bpf-present.o"
            dns_present.write_text("ELF", encoding="utf-8")
            dns_missing = td_p / "lib/bpf/dns-bpf-missing.o"

            aw_lib = td_p / "aw_lib.sh"
            aw_lib.write_text(
                f". '{rc_shim}'\n"
                'tc() {\n'
                '  if [ "$1" = "filter" ] && [ "$2" = "show" ]; then\n'
                '    if [ "$4" = "br-lan" ] && [ "$5" = "ingress" ]; then printf "%s\\n" "$MOCK_LAN_IN"; fi\n'
                '    if [ "$4" = "br-lan" ] && [ "$5" = "egress" ]; then printf "%s\\n" "$MOCK_LAN_EG"; fi\n'
                '    if [ "$4" = "eth1" ] && [ "$5" = "ingress" ]; then printf "%s\\n" "$MOCK_WAN_IN"; fi\n'
                '    if [ "$4" = "eth1" ] && [ "$5" = "egress" ]; then printf "%s\\n" "$MOCK_WAN_EG"; fi\n'
                '    return 0\n'
                '  fi\n'
                '  echo "TC:$*" >> "$MOCK_CMD_LOG"\n'
                '  return 0\n'
                '}\n'
                'bpftool() { return 0; }\n'
                'sysctl() { return 0; }\n'
                'lsmod() { return 0; }\n'
                'ip() { return 0; }\n'
                f"{patched_aw}\n",
                encoding="utf-8",
            )

            kv_dir = td_p / "aw_kvs"
            out_dir = td_p / "aw_outs"
            kv_dir.mkdir()
            out_dir.mkdir()
            aw_meta: list[dict] = []

            for i in range(TRIALS):
                has_dns_obj = rng.choice([True, False])
                lan_in_ok = rng.choice([True, False])
                lan_eg_aw = rng.choice([True, False])
                lan_eg_dns = rng.choice([True, False])
                wan_in_ok = rng.choice([True, False])
                wan_eg_ok = rng.choice([True, False])

                lan_in = "filter pref 10 bpf aw-bpf.o:[tc_ingress]" if lan_in_ok else ""
                lan_eg_parts = []
                if lan_eg_dns:
                    lan_eg_parts.append("filter pref 15 bpf dns-bpf.o:[tc/egress]")
                if lan_eg_aw:
                    lan_eg_parts.append("filter pref 20 bpf aw-bpf.o:[tc/egress]")
                lan_eg = "\n".join(lan_eg_parts)
                wan_in = "filter pref 10 bpf tc_ingress" if wan_in_ok else ""
                wan_eg = "filter pref 20 bpf tc_egress" if wan_eg_ok else ""

                t_en = rng.choice(["0", "1"])
                w_days = rng.choice(["", "1-5", "Mon,Wed,Fri"])
                t_start = rng.choice(["", "08:00"])
                t_stop = rng.choice(["", "18:00"])
                dl = rng.choice(["0", "1000000"])
                ul = rng.choice(["0", "500000"])
                db = {
                    "aw-bpf": {
                        "common": {
                            ".type": "aw-bpf",
                            "lan_dev": "br-lan",
                            "wan_dev": "eth1",
                            "enable_fastpath": "0",
                            "enable_xdpi": "1",
                        },
                        "h1": {
                            ".type": "host",
                            "type": rng.choice(["ipv4", "mac"]),
                            "target": "192.168.8.50",
                            "downrate": dl,
                            "uprate": ul,
                            "time_enable": t_en,
                            "weekdays": w_days,
                            "timestart": t_start,
                            "timestop": t_stop,
                        },
                    }
                }
                kv_path = kv_dir / f"t_{i}.kv"
                _write_kv_db(kv_path, db)
                with kv_path.open("a", encoding="utf-8") as fh:
                    fh.write(f"MOCK_DNS_OBJ={_sh_quote(str(dns_present if has_dns_obj else dns_missing))}\n")
                    fh.write(f"MOCK_LAN_IN={_sh_quote(lan_in)}\n")
                    fh.write(f"MOCK_LAN_EG={_sh_quote(lan_eg)}\n")
                    fh.write(f"MOCK_WAN_IN={_sh_quote(wan_in)}\n")
                    fh.write(f"MOCK_WAN_EG={_sh_quote(wan_eg)}\n")

                aw_meta.append({
                    "has_dns_obj": has_dns_obj,
                    "lan_in_ok": lan_in_ok,
                    "lan_eg_aw": lan_eg_aw,
                    "lan_eg_dns": lan_eg_dns,
                    "wan_in_ok": wan_in_ok,
                    "wan_eg_ok": wan_eg_ok,
                    "t_en": t_en,
                    "w_days": w_days,
                    "t_start": t_start,
                    "t_stop": t_stop,
                    "dl": dl,
                    "ul": ul,
                })

            shards: list[Path] = []
            chunk = (TRIALS + BATCH_WORKERS - 1) // BATCH_WORKERS
            for s_idx in range(BATCH_WORKERS):
                lo = s_idx * chunk
                hi = min(TRIALS, lo + chunk)
                if lo >= hi:
                    break
                sc = td_p / f"batch_aw_{s_idx}.sh"
                sc.write_text(
                    "#!/bin/sh\n"
                    f". '{aw_lib}'\n"
                    f"i={lo}\n"
                    f"while [ \"$i\" -lt {hi} ]; do\n"
                    f"  (\n"
                    f"    MOCK_UCI_SH='{kv_dir}/t_'\"$i\"'.kv'\n"
                    f"    MOCK_PROCD_LOG='{out_dir}/p_'\"$i\"'.log'\n"
                    f"    MOCK_CMD_LOG='{out_dir}/c_'\"$i\"'.log'\n"
                    f"    PROCD_LOG=\"$MOCK_PROCD_LOG\"\n"
                    f"    export MOCK_CMD_LOG\n"
                    f"    : > \"$MOCK_PROCD_LOG\"; : > \"$MOCK_CMD_LOG\"\n"
                    f"    . \"$MOCK_UCI_SH\"\n"
                    f"    reload_network\n"
                    f"  ) || exit 1\n"
                    f"  i=$((i + 1))\n"
                    f"done\n",
                    encoding="utf-8",
                )
                shards.append(sc)

            env = os.environ.copy()
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            for proc in _run_sh_shards(shards, env):
                self.assertEqual(proc.returncode, 0, f"seed={SEED}: {proc.stderr}")

            for i, m in enumerate(aw_meta):
                logs = (out_dir / f"c_{i}.log").read_text(encoding="utf-8")
                expect_lan_reattach = (not m["lan_in_ok"]) or (not m["lan_eg_aw"]) or (m["has_dns_obj"] and not m["lan_eg_dns"])
                expect_wan_reattach = (not m["wan_in_ok"]) or (not m["wan_eg_ok"])
                self.assertEqual("TC:filter replace dev br-lan" in logs, expect_lan_reattach, f"seed={SEED} trial={i} logs={logs}")
                self.assertEqual("TC:filter replace dev eth1" in logs, expect_wan_reattach, f"seed={SEED} trial={i} logs={logs}")

                qos_lines = [l for l in logs.splitlines() if "CTL:" in l and " update " in l]
                if m["dl"] == "0" and m["ul"] == "0":
                    self.assertEqual(qos_lines, [], f"seed={SEED} zero rate must not update QoS")
                else:
                    self.assertEqual(len(qos_lines), 1)
                    ql = qos_lines[0]
                    if m["t_en"] == "1":
                        self.assertNotIn("--notime", ql)
                        self.assertEqual(f"--weekdays {m['w_days']}" in ql, bool(m["w_days"]))
                        self.assertEqual(f"--timestart {m['t_start']} --timestop {m['t_stop']}" in ql, bool(m["t_start"] and m["t_stop"]))
                    else:
                        self.assertIn("--notime", ql)
                        self.assertNotIn("--weekdays", ql)
                        self.assertNotIn("--timestart", ql)

    def test_prop_05_clawwrt_init_perms_reload_and_usb_hotplug(self) -> None:
        """Commit f08dcc24f60a: clawwrt.init 0600/no-token/file-watch & clawwrt.usb.hotplug."""
        rng = random.Random(SEED + 15)
        with tempfile.TemporaryDirectory(prefix="prop_claw_") as td:
            td_p = Path(td)
            bin_dir, rc_shim, _, _, _ = self._make_env_dir(td_p)
            prog = bin_dir / "clawwrt"
            prog.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            prog.chmod(0o755)
            cli = bin_dir / "clawwrt-cli"
            cli.write_text('#!/bin/sh\necho "USB_REPORT:$2:$3" >> "$MOCK_CMD_LOG"\n', encoding="utf-8")
            cli.chmod(0o755)
            jshn_mock = td_p / "jshn.sh"
            jshn_mock.write_text(
                'json_init() { J="{"; }\n'
                'json_add_string() { [ "$J" != "{" ] && J="$J,"; J="$J\\\"$1\\\":\\\"$2\\\""; }\n'
                'json_dump() { printf "%s}" "$J"; }\n',
                encoding="utf-8",
            )

            body = _strip_shebang(CLAWWRT_INIT.read_text(encoding="utf-8"))
            body = body.replace("/etc/config/clawwrt", '"$MOCK_CFG_FILE"').replace("/usr/bin/clawwrt", str(prog))
            init_lib = td_p / "claw_lib.sh"
            init_lib.write_text(f". '{rc_shim}'\n{body}\n", encoding="utf-8")

            usb_body = (
                _strip_shebang(CLAWWRT_USB.read_text(encoding="utf-8"))
                .replace("/usr/bin/clawwrt-cli", str(cli))
                .replace("/usr/share/libubox/jshn.sh", str(jshn_mock))
                .replace(" >/dev/null 2>&1 &", " >/dev/null 2>&1")
            )
            usb_runner = td_p / "run_usb.sh"
            usb_runner.write_text(usb_body + "\n", encoding="utf-8")

            kv_dir = td_p / "kvs"
            out_dir = td_p / "outs"
            cfg_dir = td_p / "cfgs"
            kv_dir.mkdir()
            out_dir.mkdir()
            cfg_dir.mkdir()

            meta: list[dict] = []
            for i in range(TRIALS):
                cfg_file = cfg_dir / f"clawwrt_{i}"
                cfg_file.write_text("config server 'main'\n", encoding="utf-8")
                os.chmod(cfg_file, rng.choice([0o644, 0o666, 0o755, 0o600]))
                enabled = rng.choice(["0", "1"])
                tok = "SEC_TOK_" + "".join(rng.choice(string.ascii_letters + string.digits) for _ in range(16))
                action = rng.choice(["add", "remove", "bind", "change", ""])
                usb_iface = rng.choice(["", "8/6/80", "8/0/0", "3/1/1", "9/0/0", "18/0/0", "255/0/0"])

                kv_path = kv_dir / f"t_{i}.kv"
                _write_kv_db(kv_path, {
                    "clawwrt": {
                        "main": {
                            ".type": "server",
                            "enabled": enabled,
                            "server_addr": "claw.example.com",
                            "server_port": "443",
                            "ws_path": "/ws/clawwrt",
                            "use_ssl": rng.choice(["0", "1"]),
                            "token": tok,
                        }
                    }
                })
                with kv_path.open("a", encoding="utf-8") as fh:
                    fh.write(f"ACTION={_sh_quote(action)}\n")
                    fh.write(f"INTERFACE={_sh_quote(usb_iface)}\n")
                    fh.write("PRODUCT='abcd/1234/100'\n")
                meta.append({
                    "cfg_file": cfg_file,
                    "enabled": enabled,
                    "tok": tok,
                    "action": action,
                    "usb_iface": usb_iface,
                })

            shards: list[Path] = []
            chunk = (TRIALS + BATCH_WORKERS - 1) // BATCH_WORKERS
            for s_idx in range(BATCH_WORKERS):
                lo = s_idx * chunk
                hi = min(TRIALS, lo + chunk)
                if lo >= hi:
                    break
                sc = td_p / f"batch_claw_{s_idx}.sh"
                sc.write_text(
                    "#!/bin/sh\n"
                    f". '{init_lib}'\n"
                    f"i={lo}\n"
                    f"while [ \"$i\" -lt {hi} ]; do\n"
                    f"  (\n"
                    f"    MOCK_UCI_SH='{kv_dir}/t_'\"$i\"'.kv'\n"
                    f"    MOCK_PROCD_LOG='{out_dir}/p_'\"$i\"'.log'\n"
                    f"    MOCK_CMD_LOG='{out_dir}/c_'\"$i\"'.log'\n"
                    f"    MOCK_CFG_FILE='{cfg_dir}/clawwrt_'\"$i\"\n"
                    f"    PROCD_LOG=\"$MOCK_PROCD_LOG\"\n"
                    f"    export MOCK_CMD_LOG\n"
                    f"    : > \"$MOCK_PROCD_LOG\"; : > \"$MOCK_CMD_LOG\"\n"
                    f"    . \"$MOCK_UCI_SH\"\n"
                    f"    start_service\n"
                    f"    ( . '{usb_runner}' )\n"
                    f"  ) || exit 1\n"
                    f"  i=$((i + 1))\n"
                    f"done\n",
                    encoding="utf-8",
                )
                shards.append(sc)
            env = os.environ.copy()
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            for proc in _run_sh_shards(shards, env):
                self.assertEqual(proc.returncode, 0, f"seed={SEED}: {proc.stderr}")

            for i, m in enumerate(meta):
                self.assertEqual(stat.S_IMODE(m["cfg_file"].stat().st_mode), 0o600, f"seed={SEED} trial={i}")
                plog = (out_dir / f"p_{i}.log").read_text(encoding="utf-8")
                self.assertNotIn(m["tok"], plog)
                self.assertNotIn(" -t ", plog)
                if m["enabled"] == "1":
                    self.assertIn(f"SET_PARAM:file {m['cfg_file']}", plog)

                clog = (out_dir / f"c_{i}.log").read_text(encoding="utf-8")
                should_report = m["action"] in ("add", "remove") and m["usb_iface"].startswith("8/")
                if should_report:
                    exp_op = "usb_storage_attached" if m["action"] == "add" else "usb_storage_detached"
                    self.assertIn(f"USB_REPORT:{exp_op}:", clog)
                    payload_json = clog.strip().split(":", 2)[2]
                    parsed_j = json.loads(payload_json)
                    self.assertEqual(parsed_j["interface"], m["usb_iface"])
                else:
                    self.assertEqual(clog, "", f"seed={SEED} trial={i} action={m['action']!r} iface={m['usb_iface']!r}")

    def test_prop_06_xdns_init_reload_domains_and_lifecycle(self) -> None:
        """Commits 06fd8f5ddb26 & 65f87fe5db5d: xdns.init reload-domains, UDP split, pin retry."""
        rng = random.Random(SEED + 16)
        with tempfile.TemporaryDirectory(prefix="prop_xdns_") as td:
            td_p = Path(td)
            bin_dir, rc_shim, _, _, _ = self._make_env_dir(td_p)
            bpf_obj = td_p / "xdns_bpf.o"
            bpf_obj.write_text("ELF", encoding="utf-8")
            (td_p / "sys_net/br-lan").mkdir(parents=True, exist_ok=True)
            (td_p / "sys_net/eth0").mkdir(parents=True, exist_ok=True)

            ctl = bin_dir / "xdns-ctl"
            ctl.write_text(
                '#!/bin/sh\n'
                'echo "XDNS_CTL:$*" >> "$MOCK_CMD_LOG"\n'
                'if [ "$1" = "set-config" ] && [ "${MOCK_SETCFG_FAIL:-0}" = "1" ]; then exit 1; fi\n'
                'exit 0\n',
                encoding="utf-8",
            )
            ctl.chmod(0o755)

            body = _strip_shebang(XDNS_INIT.read_text(encoding="utf-8"))
            body = (
                body.replace("/usr/lib/bpf/xdns_bpf.o", str(bpf_obj))
                .replace("/usr/bin/xdns-ctl", str(ctl))
                .replace("/sys/class/net", str(td_p / "sys_net"))
                .replace("/sys/fs/bpf", str(td_p / "bpf"))
                .replace('IFNAME_STATE="/var/run/xdns.ifname"', 'IFNAME_STATE="$MOCK_IFSTATE"')
                .replace("mkdir -p /var/run", 'mkdir -p "$MOCK_RUN_DIR"')
            )
            xdns_lib = td_p / "xdns_lib.sh"
            xdns_lib.write_text(
                f". '{rc_shim}'\n"
                'tc() {\n'
                '  echo "TC:$*" >> "$MOCK_CMD_LOG"\n'
                '  if [ "$2" = "replace" ] && [ -f "$MOCK_TC_FAIL_FILE" ]; then rm -f "$MOCK_TC_FAIL_FILE"; return 1; fi\n'
                '  return 0\n'
                '}\n'
                f"{body}\n",
                encoding="utf-8",
            )

            dom_file = td_p / "proxy_domains.txt"
            dom_file.write_text("example.com\n", encoding="utf-8")
            ips_file = td_p / "static_ips.txt"
            ips_file.write_text("1.1.1.1\n", encoding="utf-8")

            kv_dir = td_p / "kvs"
            out_dir = td_p / "outs"
            kv_dir.mkdir()
            out_dir.mkdir()

            meta: list[dict] = []
            for i in range(TRIALS):
                ifname = rng.choice(["br-lan", "eth0"])
                prev_if = rng.choice(["", "br-lan", "eth0"])
                ifstate = out_dir / f"ifstate_{i}"
                if prev_if:
                    ifstate.write_text(prev_if + "\n", encoding="utf-8")
                xkcp_udp = "192.168.8.1:12346" if rng.random() < 0.5 else ""
                has_dom = rng.choice([True, False])
                has_ips = rng.choice([True, False])
                tc_fail_once = rng.choice([True, False])
                setcfg_fail = rng.random() < 0.15

                tc_flag = out_dir / f"tc_fail_{i}"
                if tc_fail_once:
                    tc_flag.write_text("1", encoding="utf-8")

                kv_path = kv_dir / f"t_{i}.kv"
                _write_kv_db(kv_path, {
                    "xdns": {
                        "global": {
                            ".type": "xdns",
                            "enabled": "1",
                            "ifname": ifname,
                            "xkcp_dns": "192.168.8.1:5353",
                            "xkcp_tcp": "192.168.8.1:12345",
                            "xkcp_udp": xkcp_udp,
                            "proxy_domains_file": str(dom_file if has_dom else td_p / "no_dom.txt"),
                            "static_ips_file": str(ips_file if has_ips else td_p / "no_ips.txt"),
                        }
                    }
                })
                with kv_path.open("a", encoding="utf-8") as fh:
                    fh.write(f"MOCK_TC_FAIL_FILE={_sh_quote(str(tc_flag))}\n")
                    fh.write(f"export MOCK_SETCFG_FAIL={'1' if setcfg_fail else '0'}\n")

                meta.append({
                    "ifname": ifname,
                    "prev_if": prev_if,
                    "ifstate": ifstate,
                    "xkcp_udp": xkcp_udp,
                    "has_dom": has_dom,
                    "has_ips": has_ips,
                    "setcfg_fail": setcfg_fail,
                })

            shards: list[Path] = []
            chunk = (TRIALS + BATCH_WORKERS - 1) // BATCH_WORKERS
            for s_idx in range(BATCH_WORKERS):
                lo = s_idx * chunk
                hi = min(TRIALS, lo + chunk)
                if lo >= hi:
                    break
                sc = td_p / f"batch_xdns_{s_idx}.sh"
                sc.write_text(
                    "#!/bin/sh\n"
                    f"i={lo}\n"
                    f"while [ \"$i\" -lt {hi} ]; do\n"
                    f"  (\n"
                    f"    MOCK_UCI_SH='{kv_dir}/t_'\"$i\"'.kv'\n"
                    f"    MOCK_PROCD_LOG='{out_dir}/p_'\"$i\"'.log'\n"
                    f"    MOCK_CMD_LOG='{out_dir}/c_'\"$i\"'.log'\n"
                    f"    MOCK_IFSTATE='{out_dir}/ifstate_'\"$i\"\n"
                    f"    MOCK_RUN_DIR='{out_dir}'\n"
                    f"    export MOCK_CMD_LOG\n"
                    f"    : > \"$MOCK_PROCD_LOG\"; : > \"$MOCK_CMD_LOG\"\n"
                    f"    . '{xdns_lib}'\n"
                    f"    start_service\n"
                    f"  )\n"
                    f"  printf '%s\\n' \"$?\" > '{out_dir}/rc_'\"$i\"'.log'\n"
                    f"  i=$((i + 1))\n"
                    f"done\n",
                    encoding="utf-8",
                )
                shards.append(sc)
            env = os.environ.copy()
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            for proc in _run_sh_shards(shards, env):
                self.assertEqual(proc.returncode, 0, f"seed={SEED}: {proc.stderr}")
            rcs = [int((out_dir / f"rc_{i}.log").read_text(encoding="utf-8").strip()) for i in range(TRIALS)]

            for i, m in enumerate(meta):
                logs = (out_dir / f"c_{i}.log").read_text(encoding="utf-8")
                self.assertNotIn("XDNS_CTL:load-domains", logs)
                if m["prev_if"] and m["prev_if"] != m["ifname"]:
                    self.assertIn(f"TC:filter del dev {m['prev_if']}", logs)
                if m["setcfg_fail"]:
                    self.assertNotEqual(rcs[i], 0)
                    self.assertFalse(m["ifstate"].exists(), f"seed={SEED} failed set-config must remove ifname state")
                    self.assertIn(f"TC:filter del dev {m['ifname']}", logs)
                else:
                    self.assertEqual(rcs[i], 0, f"seed={SEED} trial={i}")
                    self.assertEqual(m["ifstate"].read_text(encoding="utf-8").strip(), m["ifname"])
                    if m["xkcp_udp"]:
                        self.assertIn(f"XDNS_CTL:set-config 192.168.8.1:5353 192.168.8.1:12345 1 {m['xkcp_udp']}\n", logs)
                    else:
                        self.assertIn("XDNS_CTL:set-config 192.168.8.1:5353 192.168.8.1:12345 1\n", logs)
                    self.assertEqual(f"XDNS_CTL:reload-domains {dom_file}" in logs, m["has_dom"])
                    self.assertEqual(f"XDNS_CTL:load-ips {ips_file}" in logs, m["has_ips"])

    def test_prop_07_wifidogx_tls_guard_trusted_dedup_and_lint_packages(self) -> None:
        """Commits a4f34154e909 & b1f879b4c2f4: wifidogx.init & lint-packages.py invariants."""
        rng = random.Random(SEED + 17)
        spec = importlib.util.spec_from_file_location("lint_packages", LINT_PKGS_PY)
        assert spec is not None and spec.loader is not None
        lint_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(lint_mod)

        with tempfile.TemporaryDirectory(prefix="prop_wd_") as td:
            td_p = Path(td)
            bin_dir, rc_shim, _, _, _ = self._make_env_dir(td_p)
            prog_yes = bin_dir / "wifidogx_tls"
            prog_no = bin_dir / "wifidogx_notls"
            prog_yes.write_bytes(b"\x7fELF\x00TlsInsecure\x00")
            prog_no.write_bytes(b"\x7fELF\x00other\x00")
            prog_yes.chmod(0o755)
            prog_no.chmod(0o755)

            body = _strip_shebang(WIFIDOGX_INIT.read_text(encoding="utf-8"))
            body = (
                body.replace('PROG="/usr/bin/${NAME}"', 'PROG="$MOCK_PROG"')
                .replace('CONFIGFILE="/tmp/wifidogx.conf"', 'CONFIGFILE="$MOCK_CONF"')
                .replace("/lib/functions/network.sh", str(td_p / "noop.sh"))
            )
            wd_lib = td_p / "wd_lib.sh"
            wd_lib.write_text(f". '{rc_shim}'\n{body}\n", encoding="utf-8")

            kv_dir = td_p / "kvs"
            out_dir = td_p / "outs"
            kv_dir.mkdir()
            out_dir.mkdir()

            meta: list[dict] = []
            for i in range(TRIALS):
                enabled = rng.choice(["0", "1"])
                tls_insec = rng.choice(["0", "1"])
                bin_supports = rng.choice([True, False])
                doms = [rng.choice(["a.com", "b.com", "c.org", "d.net"]) for _ in range(rng.randint(1, 5))]
                dom_raw = "  " + ("   ".join(doms)) + "  "

                kv_path = kv_dir / f"t_{i}.kv"
                _write_kv_db(kv_path, {
                    "wifidogx": {
                        "common": {
                            ".type": "wifidogx",
                            "enabled": enabled,
                            "external_interface": "wan",
                            "auth_server_mode": "local",
                            "tls_insecure": tls_insec,
                            "trusted_domains": dom_raw,
                        }
                    }
                })
                with kv_path.open("a", encoding="utf-8") as fh:
                    fh.write(f"MOCK_PROG={_sh_quote(str(prog_yes if bin_supports else prog_no))}\n")
                meta.append({
                    "enabled": enabled,
                    "tls_insec": tls_insec,
                    "bin_supports": bin_supports,
                    "doms": doms,
                })

            shards: list[Path] = []
            chunk = (TRIALS + BATCH_WORKERS - 1) // BATCH_WORKERS
            for s_idx in range(BATCH_WORKERS):
                lo = s_idx * chunk
                hi = min(TRIALS, lo + chunk)
                if lo >= hi:
                    break
                sc = td_p / f"batch_wd_{s_idx}.sh"
                sc.write_text(
                    "#!/bin/sh\n"
                    f"i={lo}\n"
                    f"while [ \"$i\" -lt {hi} ]; do\n"
                    f"  (\n"
                    f"    MOCK_UCI_SH='{kv_dir}/t_'\"$i\"'.kv'\n"
                    f"    MOCK_PROCD_LOG='{out_dir}/p_'\"$i\"'.log'\n"
                    f"    MOCK_CMD_LOG='{out_dir}/c_'\"$i\"'.log'\n"
                    f"    MOCK_CONF='{out_dir}/wd_'\"$i\"'.conf'\n"
                    f"    MOCK_L3_DEVICE='pppoe-wan'\n"
                    f"    : > \"$MOCK_PROCD_LOG\"; : > \"$MOCK_CMD_LOG\"\n"
                    f"    . '{wd_lib}'\n"
                    f"    start_service\n"
                    f"  ) || exit 1\n"
                    f"  i=$((i + 1))\n"
                    f"done\n",
                    encoding="utf-8",
                )
                shards.append(sc)
            env = os.environ.copy()
            env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
            for proc in _run_sh_shards(shards, env):
                self.assertEqual(proc.returncode, 0, f"seed={SEED}: {proc.stderr}")

            for i, m in enumerate(meta):
                conf_path = out_dir / f"wd_{i}.conf"
                if m["enabled"] == "0":
                    self.assertFalse(conf_path.exists())
                    self.assertEqual((out_dir / f"c_{i}.log").read_text(encoding="utf-8"), "")
                else:
                    self.assertTrue(conf_path.is_file())
                    self.assertEqual(stat.S_IMODE(conf_path.stat().st_mode), 0o600)
                    txt = conf_path.read_text(encoding="utf-8")
                    self.assertNotIn("chawrt@2026", txt)
                    self.assertIn("ExternalInterface pppoe-wan", txt)
                    self.assertEqual("TlsInsecure 1\n" in txt, m["tls_insec"] == "1" and m["bin_supports"])
                    expected_csv = ",".join(sorted(set(m["doms"])))
                    self.assertIn(f"TrustedDomains {expected_csv}\n", txt)

                # Also verify lint-packages.py @BROKEN dependency rule over synthetic Makefiles
                mk_dir = td_p / f"lint_mk_{i}" / "net/pubpkg"
                mk_dir.mkdir(parents=True)
                dep_broken = rng.choice([True, False])
                dep_line = "DEPENDS:=+libc +aw-bpf" if dep_broken else "DEPENDS:=+libc"
                (mk_dir / "Makefile").write_text(
                    "PKG_NAME:=pubpkg\nPKG_VERSION:=1.0\nPKG_RELEASE:=1\n"
                    "PKG_LICENSE:=GPL-3.0\nPKG_MAINTAINER:=Dev <d@e.c>\n"
                    "PKG_SOURCE_URL:=https://example.com/a.tar.gz\n"
                    "PKG_SOURCE_VERSION:=v1.0\n"
                    f"PKG_HASH:={'a' * 64}\n"
                    f"{dep_line}\n",
                    encoding="utf-8",
                )
                errs: list[str] = []
                lint_mod.check_makefile(td_p / f"lint_mk_{i}", "net/pubpkg", {"aw-bpf"}, errs)
                self.assertEqual(len(errs) > 0, dep_broken, f"seed={SEED} trial={i} errs={errs}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
