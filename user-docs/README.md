# User documentation

Documentation for the 1+1 MicroShift failover CI, which continuously validates [KCS 7127121](https://access.redhat.com/solutions/7127121) on real hardware.

| Document | Read it to… |
|---|---|
| [HLD.md](HLD.md) | understand what the system is for, its architecture, main flows and the design decisions behind it |
| [LLD.md](LLD.md) | change or debug something: Ansible roles, keepalived configuration, the workloads (including the runaway app), the tests and their metrics, reports, the CI workflow |
| [REFERENCES.md](REFERENCES.md) | look up a term (OPC UA, PLC, industrial edge, VRRP, epoch, RTO/RPO…) and its public source: Tanenbaum's books, OPC UA and IEC standards, IETF RFCs, NIST |
| [FAILURES.md](FAILURES.md) | see every failure observed so far: symptom, root cause, fix, and the test that guards against a regression |
| [OPERATIONS.md](OPERATIONS.md) | run it day to day: start and pause runs, view the dashboard, rotate secrets, re-register the runner, troubleshoot known issues |
| [IMAGE-MODE.md](IMAGE-MODE.md) | build image-mode (bootc) nodes on a RHEL bastion and boot them in the local KVM lab |

Suggested order for newcomers: the top-level [README](../README.md) (why and TL;DR of the guidance), then the HLD, then the LLD for the parts you touch. Keep OPERATIONS.md at hand while running it.
