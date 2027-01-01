# Glossary and references

Public references for the concepts used in this project. Citations in the [HLD](HLD.md) and [LLD](LLD.md) use the keys in brackets, e.g. **[DS4 §Fault tolerance]**. Where a textbook covers a concept, it's cited first, with Tanenbaum's books as the main source for distributed-systems and networking fundamentals.

## Glossary

| Term | Meaning in this project |
|---|---|
| **1+1 redundancy** | Two independent nodes, one active and one standby, with a virtual IP in front. Not a cluster: no shared state, no consensus. [KCS] |
| **Industrial edge** | Compute placed in the plant (factory floor, substation), close to machines and controllers, managed centrally (here MicroShift / Red Hat Device Edge, GitOps). [RHDE], [VP-IE] |
| **PLC** (programmable logic controller) | Industrial controller that runs a control program cyclically over its I/O. Our "simulated PLC" runs a 10 Hz cycle (a production counter) and accepts setpoints. [IEC61131] |
| **SCADA / MES** | Supervisory control and data acquisition / manufacturing execution system: the layers above the controllers that read process data and write setpoints. Our OPC-UA client plays this role. [ISA95] |
| **OPC UA** | OPC Unified Architecture (IEC 62541): platform-independent industrial interoperability with an information model, services (Read/Write/Call), subscriptions and security. [OPCUA-P1], [IEC62541] |
| **OPC UA redundancy** | Part 4 §6.6: transparent redundancy (failover invisible to the client, sessions preserved) vs non-transparent (the client handles failover: Cold, Warm, Hot, HotAndMirrored). [OPCUA-P4-6.6] |
| **ServiceLevel** | Byte on the Server object telling clients how healthy a server is: Maintenance 0, NoData 1, Degraded 2–199, Healthy 200–255. [OPCUA-P4-SL] |
| **VRRP** | Virtual Router Redundancy Protocol: routers elect one master for a virtual IP by priority; on loss of adverts or a priority-0 advert, a backup takes over. keepalived implements VRRPv2 by default. [RFC3768], [RFC9568], [KEEPALIVED] |
| **PRP** (Parallel Redundancy Protocol) | A node sends every frame on two independent LANs and the receiver drops the duplicate, so one LAN can fail with no loss and no recovery time. Here `prp0`, the Linux `hsr` driver in PRP mode, carries a shadow VRRP instance and a ping stream for T27. A *DAN* is a node attached to both LANs; a *RedBox* attaches single-homed devices. [IEC62439-3], [LINUX-HSR] |
| **Gratuitous ARP** (ARP announcement) | Unsolicited ARP that tells the network which MAC now owns an IP; sent by the new VRRP master. [RFC5227], [RFC5798], [CN6 §Network layer] |
| **Primary-backup replication** | One primary executes writes and forwards them to backups; on failure a backup is promoted. Our store and PLC use it. [DS4 §Consistency and replication] |
| **Epoch** (term) | Number increased at each promotion, used to order histories and resolve divergence: the higher epoch wins. Same idea as terms and view numbers in replication and consensus protocols. [DS4 §Fault tolerance], [RAFT] |
| **Split brain** | Both nodes believe they're active (e.g. the VRRP link is cut). VRRP doesn't prevent it; the application resolves it on heal, by discarding one side's writes (single-writer) or merging both (islands). Tested by T24. [DS4 §Fault tolerance], [CAP] |
| **Islands** | Operating mode where, during a split, each node keeps serving its own plant segment and accepts writes; the two histories are merged when the link returns. [DYNAMO], [CRDT] |
| **Version vector** | One counter per origin node ("I hold entries 1..n from node01, 1..m from node02"). Two vectors tell what each side lacks and whether two writes were concurrent. [VV], [DS4 §Consistency and replication] |
| **Anti-entropy** | Replicas periodically exchange what the other lacks until they hold the same data. Here, both directions in one `Replicate` call, whatever the role. [DYNAMO] |
| **G-counter** | Grow-only counter replicated as one count per node; the value is the sum, merged by taking each node's maximum. Used for the production counter in islands mode. [CRDT] |
| **Last write wins (LWW)** | A register resolved by the latest timestamp (node ID as tie-break). Simple and convergent; the losing concurrent write is logged, not kept. Needs synchronized clocks. [CRDT], [RFC5905] |
| **RTO** (recovery time objective) | Here, measured from the client: fault → service usable again. [NIST-800-34] |
| **RPO** (recovery point objective) | Here, measured from the client: how much acknowledged data is lost across a failure (writes, counter increments, seconds of process data). [NIST-800-34] |
| **Availability-first** | Keep accepting writes when the peer is unreachable, reconcile later: availability over consistency during a partition. [CAP], [DS4 §Consistency and replication] |
| **Clock synchronization** | Nodes agree on time so that events on different machines can be compared. Here, chrony and NTP. [DS4 §Coordination], [RFC5905] |
| **GitOps** | Desired state in Git, reconciled continuously by an agent (Argo CD) on each node. [KCS], [MS-GITOPS] |
| **Hardened / distroless image** | Minimal container image without a shell or package manager, signed and with an SBOM; a builder variant adds tooling for build steps. [RHHI] |

## Concept → where it's used → reference

| Concept | Where in this project | Reference |
|---|---|---|
| Fault models, failure detection, process resilience | Health check every 2 s, FAULT state, failover tests T04–T08 | [DS4 §Fault tolerance] |
| Primary-backup and replication protocols | replicated-store and PLC: synchronous push, background re-send, catch-up | [DS4 §Consistency and replication] |
| Consistency vs availability under partition | Availability-first writes, link-cut tests T17/T21 | [CAP], [DS4 §Consistency and replication] |
| Recovery, divergent histories | Single-writer: standby defers to the active, else the epoch rule; discarded entries reported (T20, T24) | [DS4 §Fault tolerance], [RAFT] |
| Optimistic replication, merge on heal | Islands mode: per-origin sequence numbers, version vectors, anti-entropy, G-counter, LWW setpoint (T24) | [VV], [DYNAMO], [CRDT] |
| Resource accounting | Per-layer CPU, memory and IO from cgroup v2 (`tools/node_sampler.py`) | [CGROUPV2] |
| Election by priority | VRRP master election (100 vs 99), preemption on failback | [RFC3768], [DS4 §Coordination] |
| Clock synchronization | `timesync` role; cross-node logs on one timeline | [DS4 §Coordination], [RFC5905] |
| ARP, IP addressing, routing | VIP on a dedicated NIC, gratuitous ARPs (T07), source policy routing | [CN6 §Network layer], [RFC5227] |
| TCP connections and timeouts | Probe semantics, OPC-UA session loss detection and reconnect | [CN6 §Transport layer] |
| Durable writes (fsync), file-system consistency | Append-only logs and journals on LVMS PVCs | [MOS5 §File systems] |
| OPC UA services, methods, subscriptions | PLC address space, `WriteSetpoint`, `Replicate`, `GetJournal`, 100 ms subscription | [OPCUA-P4], [ASYNCUA] |
| OPC UA redundancy and ServiceLevel | ServiceLevel 255/200/100/1, `RedundancySupport` Hot, `ServerUriArray`; client-side failover in T26 (HLD §4.8); see the conformance note below | [OPCUA-P4-6.6], [OPCUA-P4-SL] |
| Industrial automation layers | PLC (level 1–2), SCADA/MES client (level 2–3) | [ISA95], [IEC61131] |
| RTO / RPO | Metric definitions in the LLD, T18–T21 | [NIST-800-34] |
| Network redundancy without recovery time | `prp0` with a shadow VRRP instance; single- and double-LAN cuts (T27, HLD §4.9) | [IEC62439-3], [LINUX-HSR], [NM-HSR], [PRP-OCP] |

### Conformance note: OPC UA redundancy

The same PLC pods serve two kinds of client. [OPCUA-P4-6.6], [OPCUA-P4-SL]

- **VIP clients** get one endpoint and a hot standby with mirrored application state (process value, setpoint journal). This is **not** OPC UA *transparent* redundancy: sessions and subscriptions aren't mirrored, so clients reconnect and re-subscribe after a failover.
- **Direct clients** (T26, HLD §4.8) know both servers and fail over themselves: OPC UA *non-transparent* redundancy, "Hot" (a session and subscription on each server). The servers advertise `RedundancySupport = Hot` and list both ApplicationUris in `ServerUriArray`. `ServerUriArray` is added as a property of the standard `ServerRedundancy` object, whose type stays `ServerRedundancyType` rather than `NonTransparentRedundancyType`.
- **ServiceLevel** follows the Part 4 subranges: 255 Healthy (active), 200 Healthy (standby in islands mode, takes writes), 100 Degraded (standby in single-writer mode, writes refused), 1 NoData (catching up).
- **Not defined by the standard:** how the servers keep their data in step, and what happens when they can't talk. Accepting writes on both sides and merging afterwards (islands mode) is this application's choice.

## References

### Books (Tanenbaum)

- **[DS4]** M. van Steen, A. S. Tanenbaum. *Distributed Systems*, 4th edition, 2023. ISBN 978-90-815406-3-6 (print), 978-90-815406-4-3 (digital). Chapters cited by title: *Coordination* (clock synchronization, election algorithms), *Consistency and replication* (primary-based protocols, replica management), *Fault tolerance* (failure models, process resilience, recovery). A free personalized digital copy is available from the authors: https://www.distributed-systems.net/index.php/books/ds4/
- **[CN6]** A. S. Tanenbaum, N. Feamster, D. J. Wetherall. *Computer Networks*, 6th edition. Pearson, 2021. ISBN 978-0-13-676405-2. Cited: *The network layer* (IP, ARP, routing), *The transport layer* (TCP). https://www.pearson.com/en-us/subject-catalog/p/computer-networks/P200000003188/9780137523214
- **[MOS5]** A. S. Tanenbaum, H. Bos. *Modern Operating Systems*, 5th edition. Pearson, 2022. Cited: *File systems* (reliability, consistency, journaling).

### Standards and specifications

- **[OPCUA-P1]** OPC Foundation. *OPC 10000-1, OPC Unified Architecture Part 1: Overview and Concepts*. https://reference.opcfoundation.org/specs/OPC-10000-1
- **[OPCUA-P4]** OPC Foundation. *OPC 10000-4, Part 4: Services* (clauses cited from v1.04; the link opens the current release). https://reference.opcfoundation.org/specs/OPC-10000-4
- **[OPCUA-P4-6.6]** Part 4 §6.6 *Redundancy* and §6.6.2 *Server Redundancy* (transparent, non-transparent; Cold, Warm, Hot, HotAndMirrored). https://reference.opcfoundation.org/specs/OPC-10000-4/6.6.2
- **[OPCUA-P4-SL]** Part 4 §6.6.2.4.2 *ServiceLevel* (Table 105 in v1.04: Maintenance 0, NoData 1, Degraded 2–199, Healthy 200–255). https://reference.opcfoundation.org/specs/OPC-10000-4/6.6.2.4.2
- **[IEC62541]** IEC 62541 series, *OPC Unified Architecture* (the IEC publication of the OPC UA specifications).
- **[IEC61131]** IEC 61131-3, *Programmable controllers, Part 3: Programming languages*.
- **[ISA95]** ANSI/ISA-95 (IEC 62264), *Enterprise-Control System Integration*: the levels between field devices, control, SCADA/MES and enterprise systems.
- **[RFC3768]** R. Hinden (ed.). *Virtual Router Redundancy Protocol (VRRP)* (version 2), RFC 3768, 2004 (obsoleted by RFC 5798). https://www.rfc-editor.org/info/rfc3768
- **[RFC5798]** S. Nadas (ed.). *VRRP Version 3 for IPv4 and IPv6*, RFC 5798, 2010 (obsoleted by RFC 9568). https://www.rfc-editor.org/rfc/rfc5798.html
- **[RFC9568]** *VRRP Version 3 for IPv4 and IPv6*, RFC 9568, 2024 (current; renames Master to Active Router). https://datatracker.ietf.org/doc/rfc9568/
- **[RFC5227]** S. Cheshire. *IPv4 Address Conflict Detection*, RFC 5227, 2008 (ARP Probe and ARP Announcement). https://www.rfc-editor.org/info/rfc5227
- **[RFC5905]** D. Mills et al. *Network Time Protocol Version 4*, RFC 5905, 2010. https://www.rfc-editor.org/info/rfc5905
- **[IEC62439-3]** IEC 62439-3, *Industrial communication networks – High availability automation networks – Part 3: Parallel Redundancy Protocol (PRP) and High-availability Seamless Redundancy (HSR)*.
- **[NIST-800-34]** NIST SP 800-34 Rev. 1, *Contingency Planning Guide for Federal Information Systems*, 2010 (defines RTO and RPO). https://csrc.nist.gov/pubs/sp/800/34/r1/upd1/final

### Papers

- **[CAP]** S. Gilbert, N. Lynch. *Brewer's conjecture and the feasibility of consistent, available, partition-tolerant web services*. ACM SIGACT News 33(2), 2002.
- **[RAFT]** D. Ongaro, J. Ousterhout. *In Search of an Understandable Consensus Algorithm* (Raft; terms as epochs). USENIX ATC 2014. https://raft.github.io/
- **[VV]** D. S. Parker et al. *Detection of Mutual Inconsistency in Distributed Systems*. IEEE Transactions on Software Engineering SE-9(3), 1983 (version vectors).
- **[DYNAMO]** G. DeCandia et al. *Dynamo: Amazon's Highly Available Key-value Store*. SOSP 2007 (always-writable replicas, vector clocks, anti-entropy, reconciliation on read).
- **[CRDT]** M. Shapiro, N. Preguiça, C. Baquero, M. Zawirski. *Conflict-free Replicated Data Types*. SSS 2011, LNCS 6976 (G-counter, LWW register).

### Red Hat and project documentation

- **[KCS]** Red Hat. *How to achieve Redundancy and implement a 1+1 Keepalived Failover with MicroShift?* KCS 7127121. https://access.redhat.com/solutions/7127121
- **[RHDE]** Red Hat Device Edge / Red Hat build of MicroShift documentation. https://docs.redhat.com/en/documentation/red_hat_build_of_microshift/
- **[MS-GITOPS]** Red Hat build of MicroShift, *Running applications: GitOps* (microshift-gitops). https://docs.redhat.com/en/documentation/red_hat_build_of_microshift/latest/html/running_applications/
- **[VP-IE]** Red Hat Validated Patterns, *Industrial Edge*. https://validatedpatterns.io/patterns/industrial-edge/
- **[RHHI]** Red Hat Hardened Images catalog (pulled from `registry.access.redhat.com/hi/`). https://images.redhat.com/
- **[KEEPALIVED]** keepalived documentation. https://keepalived.readthedocs.io/
- **[ASYNCUA]** FreeOpcUa, *opcua-asyncio* (Python `asyncua`). https://github.com/FreeOpcUa/opcua-asyncio
- **[LINUX-HSR]** Linux kernel, `net/hsr` (HSR and PRP, `ip link add ... type hsr ... proto 1`). https://github.com/torvalds/linux/tree/master/net/hsr
- **[NM-HSR]** NetworkManager, `nm-settings-nmcli(5)`, *hsr setting* (`hsr.port1`, `hsr.port2`, `hsr.prp`; NetworkManager 1.46 and later). https://networkmanager.dev/docs/api/latest/nm-settings-nmcli.html
- **[PRP-OCP]** *prp-on-openshift*: PRP on Single Node OpenShift (side network passes with 0% loss across single-LAN cuts; `prp0` under `br-ex` blocked). https://github.com/arthur-r-oliveira/prp-on-openshift
- **[CGROUPV2]** Linux kernel documentation, *Control Group v2* (`cpu.stat`, `memory.current`, `memory.stat`, `io.stat`). https://docs.kernel.org/admin-guide/cgroup-v2.html
