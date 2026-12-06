# Contributing Guidelines

- Package only actively maintained upstream releases, and verify runtime behavior on target OpenWrt systems beyond compilation alone.
- On upstream `openwrt-xx.yy` stabilization branches, land only bug or security fixes rather than feature upgrades.

Run `python3 ./scripts/lint-packages.py` and `python3 ./scripts/test-packages-init.py` before submitting changes.
