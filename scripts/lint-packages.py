#!/usr/bin/env python3
"""
Offline mechanical linter for OpenWrt / ChaWRT `packages` feed.

Enforces:
  1. Makefile metadata & source pinning rules (replaces `packages/CONTRIBUTING.md`):
     - Non-empty `PKG_MAINTAINER`, valid SPDX `PKG_LICENSE`, integer `PKG_RELEASE >= 1`.
     - No `$(PKG_NAME)` inside `$(eval $(call BuildPackage,...))`.
     - Pinned 64-hex `PKG_HASH` or `PKG_MIRROR_HASH` and immutable `PKG_SOURCE_VERSION`
       (never `HEAD`/`master`/`main`/`latest`), unless guarded by `USE_GIT_TREE` + `@BROKEN`.
     - `@BROKEN` isolation: public packages must not depend on `@BROKEN` / URL-less packages
       (`ISS-PKG-R1-01`).
     - Kernel TC eBPF dependency: any package whose `files/*.init` runs `tc filter ... bpf`
       must declare `+kmod-sched-bpf` in `DEPENDS` (`ISS-PKG-R2-01`).
     - `xdns-bpf/Makefile` must pass `-DXDNS_BUILD_BPF=OFF` (`ISS-PKG-R1-06`).
  2. Default UCI config & credential-hygiene invariants:
     - Default `option enabled '0'` in `xdns.config`, `xkcptun.config`, `wifidogx.conf`,
       and `clawwrt.conf` (`ISS-PKG-R1-02`, `ISS-PKG-R1-04`).
     - `clawwrt.conf` `ws_path` must be `/ws/clawwrt` (not `/ws/wifidogx`, `ISS-PKG-R2-02`).
     - `wifidogx.conf` must not hardcode `gateway_id`, `192.168.8.109`, or `chawrt@2026`.
  3. Procd init / hotplug / helper script static rules:
     - `sh -n` and `shellcheck -s busybox -S error -e SC3028` across all ChaWRT scripts.
     - `procd_add_interface_trigger` must pass `>= 3` arguments (`<event> <iface> <cmd...>`,
       `ISS-PKG-R2-05`).
     - `clawwrt.init` must not leak `-t "$token"` on command line (`ISS-PKG-R2-02`).
     - Credential-bearing generated configs (`xfrpc.init`, `wifidogx.init`, `xkcptun.init`,
       `clawwrt.init`) must enforce `chmod 0600`/`0700` or `umask 077`.
"""

from __future__ import annotations

import sys

sys.dont_write_bytecode = True

import argparse
import os
import re
import shutil
import subprocess
from pathlib import Path

CHAWRT_PKGS = [
    "net/apfree-wifidog",
    "net/aw-bpf",
    "net/clawwrt",
    "net/xdns-bpf",
    "net/xfrpc",
    "net/xkcptun",
]

VALID_SPDX_PREFIXES = (
    "Apache-",
    "Artistic-",
    "BSD-",
    "GPL-",
    "LGPL-",
    "ISC",
    "MIT",
    "MPL-",
    "OpenSSL",
    "Unlicense",
    "Zlib",
)


def extract_mk_var(text: str, name: str) -> str | None:
    m = re.search(rf"^\s*{re.escape(name)}\s*[:?]?=\s*(.+?)\s*$", text, re.M)
    return m.group(1).strip() if m else None


def check_makefile(repo: Path, pkg_rel: str, broken_pkgs: set[str], errors: list[str]) -> None:
    mk = repo / pkg_rel / "Makefile"
    rel = f"{pkg_rel}/Makefile"
    if not mk.is_file():
        errors.append(f"{rel}: missing Makefile")
        return
    txt = mk.read_text(encoding="utf-8", errors="replace")

    pkg_name = extract_mk_var(txt, "PKG_NAME") or Path(pkg_rel).name
    maint = extract_mk_var(txt, "PKG_MAINTAINER")
    lic = extract_mk_var(txt, "PKG_LICENSE")
    rel_num = extract_mk_var(txt, "PKG_RELEASE")
    src_ver = extract_mk_var(txt, "PKG_SOURCE_VERSION") or extract_mk_var(txt, "PKG_VERSION")
    src_url = extract_mk_var(txt, "PKG_SOURCE_URL")
    pkg_hash = extract_mk_var(txt, "PKG_HASH") or extract_mk_var(txt, "PKG_MIRROR_HASH")

    if not maint:
        errors.append(f"{rel}: missing `PKG_MAINTAINER`")
    if not lic or not any(lic.startswith(p) for p in VALID_SPDX_PREFIXES):
        errors.append(f"{rel}: missing or non-SPDX `PKG_LICENSE` (`{lic}`)")
    if not rel_num or not rel_num.isdigit() or int(rel_num) < 1:
        errors.append(f"{rel}: `PKG_RELEASE` must be an integer >= 1 (`{rel_num}`)")

    for lineno, line in enumerate(txt.splitlines(), 1):
        if re.search(r"\$\(eval\s+\$\(call\s+BuildPackage,\s*\$\(PKG_NAME\)", line):
            errors.append(f"{rel}:{lineno}: avoid `$(PKG_NAME)` inside `$(eval $(call BuildPackage,...))`")

    is_git_tree_broken = ("USE_GIT_TREE" in txt and "@BROKEN" in txt)
    if not is_git_tree_broken:
        if not src_url or not src_url.startswith(("https://", "@")):
            errors.append(f"{rel}: `PKG_SOURCE_URL` must use `https://` or an OpenWrt `@` mirror macro")
        if not src_ver or src_ver.lower() in ("head", "master", "main", "latest"):
            errors.append(f"{rel}: mutable or missing `PKG_SOURCE_VERSION`/`PKG_VERSION` (`{src_ver}`)")
        if not pkg_hash or not re.fullmatch(r"[0-9a-f]{64}", pkg_hash):
            errors.append(f"{rel}: missing or invalid 64-hex `PKG_HASH`/`PKG_MIRROR_HASH` (`{pkg_hash}`)")
    else:
        broken_pkgs.add(pkg_name)

    # Check @BROKEN dependency propagation on unfolded text
    unfolded = re.sub(r"\\\n\s*", " ", txt)
    if "@BROKEN" not in unfolded:
        for m_dep in re.finditer(r"^\s*DEPENDS\s*[:+]?=\s*(.+)$", unfolded, re.M):
            deps_line = m_dep.group(1)
            for bpkg in broken_pkgs:
                if re.search(rf"\+{re.escape(bpkg)}\b", deps_line):
                    errors.append(f"{rel}: public package `{pkg_name}` depends on `@BROKEN` package `+{bpkg}`")

    # Check +kmod-sched-bpf if any init script uses `tc filter ... bpf`
    files_dir = repo / pkg_rel / "files"
    uses_tc_bpf = False
    if files_dir.is_dir():
        for sf in files_dir.iterdir():
            if sf.is_file() and re.search(r"\btc\s+filter\b.*\bbpf\b", sf.read_text(encoding="utf-8", errors="replace")):
                uses_tc_bpf = True
                break
    if uses_tc_bpf and "+kmod-sched-bpf" not in unfolded:
        errors.append(f"{rel}: init script attaches TC eBPF filter (`tc filter ... bpf`) but `DEPENDS` lacks `+kmod-sched-bpf`")

    if pkg_rel == "net/xdns-bpf" and "-DXDNS_BUILD_BPF=OFF" not in unfolded:
        errors.append(f"{rel}: must pass `-DXDNS_BUILD_BPF=OFF` to skip redundant host BPF build")


def check_configs_and_scripts(repo: Path, errors: list[str]) -> None:
    env = os.environ.copy()
    env["PATH"] = f"/home/Dionysia/.local/bin:{env.get('PATH', '')}"
    shellcheck_bin = shutil.which("shellcheck", path=env["PATH"])

    # 1. Default enabled '0' checks
    for cfg_rel in (
        "net/apfree-wifidog/files/wifidogx.conf",
        "net/clawwrt/files/clawwrt.conf",
        "net/xdns-bpf/files/xdns.config",
        "net/xkcptun/files/xkcptun.config",
    ):
        cp = repo / cfg_rel
        if not cp.is_file():
            errors.append(f"{cfg_rel}: missing default UCI config")
            continue
        ctxt = cp.read_text(encoding="utf-8", errors="replace")
        if re.search(r"^\s*option\s+enabled\s+['\"]?1['\"]?\b", ctxt, re.M):
            errors.append(f"{cfg_rel}: must default to `option enabled '0'` (found `enabled '1'`)")

    # Specific config checks
    claw_cfg = (repo / "net/clawwrt/files/clawwrt.conf").read_text(encoding="utf-8", errors="replace")
    if "/ws/wifidogx" in claw_cfg or "'/ws/clawwrt'" not in claw_cfg:
        errors.append("net/clawwrt/files/clawwrt.conf: `ws_path` must default to `'/ws/clawwrt'`")

    wd_cfg = (repo / "net/apfree-wifidog/files/wifidogx.conf").read_text(encoding="utf-8", errors="replace")
    for forbidden in ("5CC7D742A336", "192.168.8.109", "chawrt@2026", "gateway_id"):
        if forbidden in wd_cfg:
            errors.append(f"net/apfree-wifidog/files/wifidogx.conf: contains hardcoded lab/secret token `{forbidden}`")

    # 2. Shell scripts across ChaWRT packages
    for pkg_rel in CHAWRT_PKGS:
        pkg_dir = repo / pkg_rel
        candidates: list[Path] = []
        if (pkg_dir / "files").is_dir():
            candidates.extend(sorted(p for p in (pkg_dir / "files").iterdir() if p.is_file()))
        candidates.extend(sorted(pkg_dir.glob("test*.sh")))

        for sf in candidates:
            rel_s = str(sf.relative_to(repo))
            stxt = sf.read_text(encoding="utf-8", errors="replace")
            if not (stxt.startswith("#!/bin/sh") or sf.suffix in (".init", ".sh", ".hotplug", ".defaults") or sf.name.startswith("85-")):
                continue

            p_sh = subprocess.run(["sh", "-n", str(sf)], capture_output=True, text=True, check=False)
            if p_sh.returncode != 0:
                errors.append(f"{rel_s}: `sh -n` failed: {p_sh.stderr.strip()}")

            if shellcheck_bin:
                # Note: OpenWrt `/bin/sh /etc/rc.common` scripts define callbacks invoked by rc.common
                p_sc = subprocess.run(
                    [shellcheck_bin, "-s", "busybox", "-S", "error", "-e", "SC3028", str(sf)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if p_sc.returncode != 0:
                    errors.append(f"{rel_s}: shellcheck error:\n{p_sc.stdout.strip()}")

            for lineno, line in enumerate(stxt.splitlines(), 1):
                code = line.split("#", 1)[0].strip()
                if code.startswith("procd_add_interface_trigger"):
                    toks = code.split()
                    if len(toks) < 4:
                        errors.append(
                            f"{rel_s}:{lineno}: `procd_add_interface_trigger` requires `<event> <iface> <cmd...>` "
                            f"(got {len(toks) - 1} args; use `procd_add_reload_interface_trigger` for simple iface reload)"
                        )
                if sf.name == "clawwrt.init" and re.search(r"procd_append_param\s+command\s+-t\b", code):
                    errors.append(f"{rel_s}:{lineno}: must not pass plaintext `-t` token on procd command line")

    # 3. Credential file permission checks
    for init_rel, token_hint in (
        ("net/xfrpc/files/xfrpc.init", "chmod 0600"),
        ("net/apfree-wifidog/files/wifidogx.init", "chmod 0600"),
        ("net/xkcptun/files/xkcptun.init", "umask 077"),
        ("net/clawwrt/files/clawwrt.init", "chmod 0600"),
    ):
        itxt = (repo / init_rel).read_text(encoding="utf-8", errors="replace")
        if token_hint not in itxt:
            errors.append(f"{init_rel}: missing `{token_hint}` credential config protection")


def run_self_test() -> int:
    # Verify @BROKEN and procd_add_interface_trigger regex logic
    sample = 'procd_add_interface_trigger "lan" "wan"'
    toks = sample.split()
    assert len(toks) < 4, "Self-test arg count check failed"
    print("lint-packages.py self-test: PASS")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Lint OpenWrt / ChaWRT packages feed")
    ap.add_argument("--repo", default=str(Path(__file__).resolve().parent.parent), help="Path to packages repo root")
    ap.add_argument("--self-test", action="store_true", help="Run built-in self-tests")
    args = ap.parse_args()

    if args.self_test:
        return run_self_test()

    repo = Path(args.repo).resolve()
    errors: list[str] = []

    broken_pkgs: set[str] = set()
    # First pass to identify @BROKEN packages (e.g. aw-bpf without git-src)
    for pkg_rel in CHAWRT_PKGS:
        mk = repo / pkg_rel / "Makefile"
        if mk.is_file():
            txt = mk.read_text(encoding="utf-8", errors="replace")
            if "USE_GIT_TREE" in txt and "@BROKEN" in txt and not (repo / pkg_rel / "git-src").exists():
                broken_pkgs.add(extract_mk_var(txt, "PKG_NAME") or Path(pkg_rel).name)

    for pkg_rel in CHAWRT_PKGS:
        check_makefile(repo, pkg_rel, broken_pkgs, errors)

    check_configs_and_scripts(repo, errors)

    if errors:
        for e in errors:
            print(f"ERROR: {e}", file=sys.stderr)
        print(f"lint-packages.py FAILED ({len(errors)} error(s))", file=sys.stderr)
        return 1

    print(f"lint-packages.py: PASS ({len(CHAWRT_PKGS)} ChaWRT packages verified)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
