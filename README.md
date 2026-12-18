# OpenStack Network Agents

[![License: Apache 2.0](https://img.shields.io/badge/License-Apache%202.0-blue.svg)](LICENSE)

A [snap](https://snapcraft.io/) that packages the networking agents and
utilities needed to run OpenStack on hosts with Open vSwitch (OVS) and OVN.
It is designed to be co-located with [MicroOVN](https://github.com/canonical/microovn)
and is part of the [Sunbeam](https://canonical-openstack.readthedocs-hosted.com/en/) project.

## What it does

| Capability | Description |
|---|---|
| **Provider-bridge management** | Creates OVS bridges, attaches physical NICs, and configures OVN physnet mappings for external network connectivity. |
| **NIC discovery** | Identifies candidate uplink interfaces, filtering out virtual devices and bond members. |
| **CLI** | Provides `setup-bridge`, `show-bridge-setup`, and `list-nics` subcommands for manual inspection and one-shot configuration. |

## Prerequisites

* Ubuntu 24.04 (Noble) or later
* [MicroOVN](https://github.com/canonical/microovn) installed and the
  `ovn-chassis` content interface connected

## Install

```bash
sudo snap install openstack-network-agents
```

## Configuration

The snap is configured through `snap set` keys and is typically driven by a
Juju subordinate charm. All keys live under the `network.*` namespace:

| Key | Default | Description |
|---|---|---|
| `network.bridge-mapping` | *(unset)* | Space-separated bridge mappings, typically `bridge:physnet:interface`. |
| `network.enable-chassis-as-gw` | `true` | Register this chassis as an OVN gateway router. |
| `network.external-bridge-address` | `0.0.0.0/0` | Static CIDR to assign to the bridge in localnet (single-node) mode. |
| `network.bridge` | *(unset on new installs)* | *(Deprecated)* Single bridge name. Legacy NIC-only and address-only configuration still defaults to `br-ex`. |
| `network.physnet` | `physnet1` | *(Deprecated)* Single physnet name. Use `network.bridge-mapping` instead. |
| `network.interface` | *(unset)* | *(Deprecated)* Single NIC name. Use `network.bridge-mapping` instead. |
| `logging.debug` | `false` | Enable debug logging for hooks and CLI. |

Example:

```bash
sudo snap set openstack-network-agents \
  network.bridge-mapping="br-ex:physnet1:enp6s0"
```

Use `br-data:physnet1:bond1:existing` to require that the operator-owned
OVS bridge has `bond1` attached. Separate multiple expected uplinks with
commas. Use `br-data:physnet1::existing` to require only the bridge. The
bridge must already exist. The snap leaves its settings and ports in place
and does not delete an operator-owned bridge when its mapping is removed.
When MicroOVN moves a BGP provider physnet to `microovn-ic`, both the
configure hook and `setup-bridge` keep that live mapping and leave the
interconnect bridge and ports to MicroOVN. If the configured mapping points
to another bridge, the snap logs a warning and continues using `microovn-ic`
so reconciliation can finish after the handoff. If both mappings are still
present, the snap removes a superseded bridge only when it owns the bridge
and no ports remain. A bridge whose mapping was already removed by MicroOVN
stays in OVS. For an interconnect physnet, an existing chassis MAC entry
takes precedence. When the entry is missing, the snap generates one only
if the physnet is also listed in the snap's provider configuration.

### Removing a legacy provider bridge

Bridges created by older snap releases have no bridge ownership marker.
After an upgrade, removing their physnet mapping can leave the bridge and
any remaining ports in OVS. The snap preserves unmarked bridges because
operator-owned bridges also lack the marker.

If you have confirmed that a bridge was created by the older snap, check
that it is absent from the current mappings, that its remaining ports are
no longer needed, and that the host does not use the bridge for addresses
or routes. Then delete the bridge using the deployment's `ovs-vsctl`
against the same OVS database. For example, on a host using MicroOVN:

```bash
sudo microovn.ovs-vsctl get Open_vSwitch . external_ids:ovn-bridge-mappings
sudo microovn.ovs-vsctl list-ports br-old
# Run only after verifying that the bridge and its ports are unused.
sudo microovn.ovs-vsctl del-br br-old
```

## CLI usage

The snap ships the `openstack-network-agents` command with several subcommands.

### list-nics

List candidate uplink NICs (physical, bond, and VLAN interfaces that are not
already claimed):

```bash
openstack-network-agents list-nics              # JSON (default)
openstack-network-agents list-nics -f table      # human-readable table
```

### setup-bridge

Apply the current snap configuration to create/update OVS bridges and physnet
mappings:

```bash
openstack-network-agents setup-bridge
```

### show-bridge-setup

Display the current OVS bridge-to-physnet mappings detected on the host:

```bash
openstack-network-agents show-bridge-setup
```

### Moving a physnet to a different bridge

Check the effective OVS mapping with `openstack-network-agents
show-bridge-setup` before editing the snap settings. For snap-managed provider
mappings, if a physnet in a request is already mapped to a different bridge,
the snap keeps the entire live provider configuration. `setup-bridge` reports
the current and requested bridges and exits with an error. The configure hook
logs the refusal and continues so that stale settings do not block a refresh.

For a physnet mapped to `microovn-ic`, the MicroOVN handoff rule applies. The
snap warns about the conflicting mapping, keeps the live interconnect, and
reconciles the remaining settings. Move a MicroOVN-managed physnet through a
separate cutover coordinated with MicroOVN.

After a refusal for a snap-managed physnet, apply unrelated changes using
the current bridge and uplink configuration for that physnet. Schedule the
bridge move as a separate cutover with whoever manages the host networking
and OVS. Prepare the target bridge and uplinks, coordinate the datapath and
OVS mapping change, then apply the matching snap settings and verify the live
mapping and connectivity. Clearing all provider settings skips provider
reconciliation and leaves the live mapping in place.

## Development

### Requirements

* Python 3.12
* [uv](https://github.com/astral-sh/uv) (used for dependency management and
  lock file)
* [tox](https://tox.wiki/) (test runner)

### Getting started

```bash
# Clone the repository
git clone https://github.com/canonical/snap-openstack-network-agents.git
cd snap-openstack-network-agents

# Run the unit tests
tox -e unit

# Lint & format check
tox -e pep8

# Type checking
tox -e mypy

# Auto-format code
tox -e fmt
```

### Building the snap

```bash
snapcraft
```

### Project layout

```
openstack_network_agents/
├── cli/            # Click-based CLI commands
├── core/           # Business logic (bridge management, NIC discovery, OVS client)
└── hooks/          # Snap install & configure hooks
snap/
└── snapcraft.yaml  # Snap packaging definition
tests/
└── unit/           # Unit tests
```

## Contributing

Contributions are welcome! Please:

1. Fork the repository and create a feature branch.
2. Ensure `tox` passes (`unit`, `pep8`, `mypy`).
3. Open a pull request against `main`.

## License

This project is licensed under the [Apache License 2.0](LICENSE).
