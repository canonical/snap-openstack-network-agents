# SPDX-FileCopyrightText: 2025 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

import errno
import ipaddress
import logging
import re
import subprocess
import time

from pyroute2 import IPRoute
from pyroute2.netlink.exceptions import NetlinkError

from openstack_network_agents.core.bridge_datapath import (
    BridgeMapping,
    OVSCli,
    OVSCommandError,
    _normalize_ovs_vsctl_value,
    detect_current_mappings,
    resolve_bridge_mappings,
    resolve_ovs_changes,
    validate_uplink_ownership,
)
from openstack_network_agents.hooks.common import (
    IPVANYNETWORK_UNSET,
    LEGACY_EXTERNAL_BRIDGE,
)

logger = logging.getLogger(__name__)
MICROOVN_BGP_INTERCONNECT = "microovn-ic"


class BridgeRemapError(RuntimeError):
    """A provider configuration request would move an existing physnet."""


def _del_interface_from_bridge(
    ovs_cli: OVSCli, external_bridge: str, external_nic: str
) -> None:
    """Remove an interface from  a given bridge.

    :param bridge_name: Name of bridge.
    :param external_nic: Name of nic.
    """
    if external_nic in ovs_cli.list_bridge_interfaces(external_bridge):
        logger.warning(f"Removing interface {external_nic} from {external_bridge}")
        ovs_cli.del_port(external_bridge, external_nic)
    else:
        logger.warning(f"Interface {external_nic} not connected to {external_bridge}")


def _get_external_ports_on_bridge(ovs_cli: OVSCli, bridge: str) -> list:
    """Get microstack managed external port on bridge.

    :param ovs_cli: OVSCli instance.
    :param bridge: Name of bridge.
    """
    output = ovs_cli.find("Port", "external-ids:microstack-function=ext-port")
    name_idx = output["headings"].index("name")
    external_nics = [r[name_idx] for r in output["data"]]
    bridge_ifaces = ovs_cli.list_bridge_interfaces(bridge)
    return [i for i in bridge_ifaces if i in external_nics]


def _del_external_nics_from_bridge(ovs_cli: OVSCli, external_bridge: str) -> None:
    """Delete all microk8s managed external nics from bridge.

    :param bridge_name: Name of bridge.
    """
    for p in _get_external_ports_on_bridge(ovs_cli, external_bridge):
        _del_interface_from_bridge(ovs_cli, external_bridge, p)


def _is_managed_port(ovs_cli: OVSCli, port_name: str) -> bool:
    """Return whether a port is managed by openstack-network-agents.

    Only ports added by this snap carry the
    ``external_ids:microstack-function=ext-port`` marker. Interfaces attached
    to a bridge by an operator (for example via MAAS/netplan) do not carry the
    marker and must not be removed during reconciliation.

    :param ovs_cli: OVSCli instance.
    :param port_name: Name of the port to check.
    :return: True if the port is managed by this snap, False otherwise.
    """
    output = ovs_cli.find("Port", "external-ids:microstack-function=ext-port")
    name_idx = output["headings"].index("name")
    managed_ports = {r[name_idx] for r in output["data"]}
    return port_name in managed_ports


def _get_unmanaged_interfaces_on_bridge(ovs_cli: OVSCli, bridge: str) -> list[str]:
    """Return interfaces on a bridge that were not added by this snap.

    The internal bridge port (same name as the bridge) and any port carrying
    the ``microstack-function=ext-port`` marker are excluded. Anything left is
    considered operator-managed (for example attached via MAAS/netplan).

    :param ovs_cli: OVSCli instance.
    :param bridge: Name of bridge.
    :return: Sorted list of unmanaged interface names on the bridge.
    """
    interfaces = [
        iface for iface in ovs_cli.list_bridge_interfaces(bridge) if iface != bridge
    ]
    return sorted(iface for iface in interfaces if not _is_managed_port(ovs_cli, iface))


def _add_interface_to_bridge(
    ovs_cli: OVSCli, external_bridge: str, external_nic: str
) -> None:
    """Add an interface to a given bridge.

    :param bridge_name: Name of bridge.
    :param external_nic: Name of nic.
    """
    if external_nic in ovs_cli.list_bridge_interfaces(external_bridge):
        logger.warning(
            f"Interface {external_nic} already connected to {external_bridge}"
        )
    else:
        logger.warning(f"Adding interface {external_nic} to {external_bridge}")
        ovs_cli.add_port(
            external_bridge,
            external_nic,
            external_ids={"microstack-function": "ext-port"},
        )


def get_machine_id() -> str:
    """Retrieve the machine-id of the system.

    :return: the machine-id string
    :rtype: str
    """
    with open("/etc/machine-id", "r") as f:
        return f.read().strip()


def _wait_for_interface(interface: str) -> None:
    """Wait for the interface to be created.

    :param interface: Name of the interface.
    :type interface: str
    :return: None
    """
    logger.debug(f"Waiting for {interface} to be created")
    ipr = IPRoute()
    start = time.monotonic()
    while not ipr.link_lookup(ifname=interface):  # type: ignore[attr-defined]
        if time.monotonic() - start > 30:
            raise TimeoutError(f"Timed out waiting for {interface} to be created")
        logger.debug(f"{interface} not found, waiting...")
        time.sleep(1)


def _ensure_single_nic_on_bridge(
    ovs_cli: OVSCli, external_bridge: str, external_nic: str
) -> None:
    """Ensure nic is attached to bridge and no other microk8s managed nics.

    :param bridge_name: Name of bridge.
    :param external_nic: Name of nic.
    """
    external_ports = _get_external_ports_on_bridge(ovs_cli, external_bridge)
    if external_nic in external_ports:
        logger.debug(f"{external_nic} already attached to {external_bridge}")
    else:
        _add_interface_to_bridge(ovs_cli, external_bridge, external_nic)
    for p in external_ports:
        if p != external_nic:
            logger.debug(
                f"Removing additional external port {p} from {external_bridge}"
            )
            _del_interface_from_bridge(ovs_cli, external_bridge, p)


def _ensure_link_up(interface: str):
    """Ensure link status is up for an interface.

    :param: interface: network interface to set link up
    :type interface: str
    """
    ipr = IPRoute()
    links = ipr.link_lookup(ifname=interface)  # type: ignore[attr-defined]
    if not links:
        logger.warning(f"Interface {interface} not found when ensuring link up")
        return
    dev = links[0]
    ipr.link("set", index=dev, state="up")  # type: ignore[attr-defined]


def _add_ip_to_interface(interface: str, cidr: str) -> None:
    """Add IP to interface and set link to up.

    Deletes any existing IPs on the interface and set IP
    of the interface to cidr.

    :param interface: interface name
    :type interface: str
    :param cidr: network address
    :type cidr: str
    :return: None
    """
    logger.debug(f"Adding  ip {cidr} to {interface}")
    ipr = IPRoute()
    dev = ipr.link_lookup(ifname=interface)[0]  # type: ignore[attr-defined]
    ip_mask = cidr.split("/")
    try:
        ipr.addr("add", index=dev, address=ip_mask[0], mask=int(ip_mask[1]))  # type: ignore[attr-defined]
    except NetlinkError as e:
        if e.code != errno.EEXIST:
            raise

    ipr.link("set", index=dev, state="up")  # type: ignore[attr-defined]


def _add_iptable_postrouting_rule(cidr: str, comment: str) -> None:
    """Add postrouting iptable rule.

    Add new postiprouting iptable rule, if it does not exist, to allow traffic
    for cidr network.
    """
    executable = "iptables-legacy"
    rule_def = [
        "POSTROUTING",
        "-w",
        "-t",
        "nat",
        "-s",
        cidr,
        "-j",
        "MASQUERADE",
        "-m",
        "comment",
        "--comment",
        comment,
    ]
    found = False
    try:
        cmd = [executable, "--check"]
        cmd.extend(rule_def)
        logger.debug(cmd)
        subprocess.run(cmd, capture_output=True, check=True)
    except subprocess.CalledProcessError as e:
        # --check has an RC of 1 if the rule does not exist
        if e.returncode == 1 and re.search(
            r"No.*match by that name", e.stderr.decode()
        ):
            logger.debug(f"Postrouting iptable rule for {cidr} missing")
            found = False
        else:
            logger.warning(f"Failed to lookup postrouting iptable rule for {cidr}")
    else:
        # If not exception was raised then the rule exists.
        logger.debug(f"Found existing postrouting rule for {cidr}")
        found = True
    if not found:
        logger.debug(f"Adding postrouting iptable rule for {cidr}")
        cmd = [executable, "--append"]
        cmd.extend(rule_def)
        logger.debug(cmd)
        subprocess.check_call(cmd)


def _delete_iptable_postrouting_rule(comment: str) -> None:
    """Delete postrouting iptable rules based on comment."""
    logger.debug("Resetting iptable rules added by openstack-hypervisor")
    if not comment:
        return

    try:
        cmd = [
            "iptables-legacy",
            "-t",
            "nat",
            "-n",
            "-v",
            "-L",
            "POSTROUTING",
            "--line-numbers",
        ]
        process = subprocess.run(cmd, capture_output=True, text=True, check=True)
        iptable_rules = process.stdout.strip()

        line_numbers = [
            line.split(" ")[0] for line in iptable_rules.split("\n") if comment in line
        ]

        # Delete line numbers in descending order
        # If a lower numbered line number is deleted, iptables
        # changes lines numbers of high numbered rules.
        line_numbers.sort(reverse=True)
        for number in line_numbers:
            delete_rule_cmd = [
                "iptables-legacy",
                "-t",
                "nat",
                "-D",
                "POSTROUTING",
                number,
            ]
            logger.debug(f"Deleting iptable rule: {delete_rule_cmd}")
            subprocess.check_call(delete_rule_cmd)
    except subprocess.CalledProcessError as e:
        logger.info(f"Error in deletion of IPtable rule: {e.stderr}")


def _get_cms_options(ovs_cli: OVSCli) -> set[str]:
    """Read the current external_ids:ovn-cms-options tokens from OVSDB.

    ovn-cms-options is a comma-separated string (e.g. set by MicroOVN to
    ``card-serial-number=...`` on DPU chassis) and must be read and merged
    rather than blindly overwritten, or other options are silently dropped.
    """
    try:
        raw_value = ovs_cli.vsctl(
            "get",
            "open",
            ".",
            "external_ids:ovn-cms-options",
            skip_transaction=True,
        )
    except OVSCommandError:
        logger.debug("No existing ovn-cms-options set; starting from empty set.")
        return set()

    normalized = _normalize_ovs_vsctl_value(raw_value)
    if not normalized:
        return set()
    return {option.strip() for option in normalized.split(",") if option.strip()}


def _enable_chassis_as_gateway(ovs_cli: OVSCli):
    """Enable OVS as an external chassis gateway."""
    logger.info("Enabling OVS as external gateway")
    options = _get_cms_options(ovs_cli)
    options.add("enable-chassis-as-gw")
    ovs_cli.set(
        "open",
        ".",
        "external_ids",
        {"ovn-cms-options": ",".join(sorted(options))},
    )


def _disable_chassis_as_gateway(ovs_cli: OVSCli):
    """Disable OVS as an external chassis gateway."""
    logger.info("Disabling OVS as external gateway")
    options = _get_cms_options(ovs_cli)
    options.discard("enable-chassis-as-gw")
    if options:
        ovs_cli.set(
            "open",
            ".",
            "external_ids",
            {"ovn-cms-options": ",".join(sorted(options))},
        )
    else:
        ovs_cli.remove("open", ".", "external_ids", "ovn-cms-options")


def configure_ovn_encap_ip(
    ip_address: str,
    ovs_cli: OVSCli,
) -> None:
    """Configure OVN encapsulation IP.

    :param ip_address: IP address to use for OVN encapsulation.
    :param ovs_cli: OVS CLI interface.
    :return: None
    """
    if not ip_address:
        logger.info("OVN encap IP not configured, skipping.")
        return
    logger.info("Configuring OVN encap IP: %s", ip_address)
    ovs_cli.set(
        "open",
        ".",
        "external_ids",
        {
            "ovn-encap-type": "geneve",
            "ovn-encap-ip": ip_address,
        },
    )


def _interconnect_mac_mappings(ovs_cli: OVSCli, physnets: set[str]) -> dict[str, str]:
    """Read live chassis MAC entries for MicroOVN-managed physnets."""
    raw_value = ovs_cli.vsctl(
        "--if-exists",
        "get",
        "open",
        ".",
        "external_ids:ovn-chassis-mac-mappings",
        skip_transaction=True,
    )
    mappings = {}
    for entry in (_normalize_ovs_vsctl_value(raw_value) or "").split(","):
        physnet, _, mac = entry.partition(":")
        physnet = physnet.strip()
        if physnet in physnets and mac.strip():
            mappings[physnet] = entry.strip()
    return mappings


def configure_ovn_external_networking(
    bridge: str | None,
    physnet: str,
    interface: str,
    bridge_mapping: str,
    enable_chassis_as_gw: bool,
    external_bridge_address: str | None,
    ovs_cli: OVSCli,
) -> None:
    """Configure OVN external networking.

    :param bridge: network.bridge configuration
    :param physnet: network.physnet configuration
    :param interface: network.interface configuration
    :param bridge_mapping: network.bridge-mapping configuration
    :param enable_chassis_as_gw: network.enable-chassis-as-gw configuration (boolean)
    :param external_bridge_address: network.external-bridge-address configuration
    :param ovs_cli: OVS CLI interface
    :return: None
    """
    logger.info("Configuring OVN external networking.")

    local_access = bool(
        external_bridge_address and external_bridge_address != IPVANYNETWORK_UNSET
    )
    if not bridge and (interface or local_access):
        # Older callers may configure only the external address or NIC.
        bridge = LEGACY_EXTERNAL_BRIDGE

    mappings = resolve_bridge_mappings(
        bridge or "",
        physnet,
        interface,
        bridge_mapping,
    )
    if not mappings:
        logger.info(
            "No valid bridge mappings found; skipping external network configuration."
        )
        return
    if any(mapping.bridge == MICROOVN_BGP_INTERCONNECT for mapping in mappings):
        raise ValueError(f"{MICROOVN_BGP_INTERCONNECT} is managed by MicroOVN")
    existing_bridges = ovs_cli.list_bridges()
    current_mappings = detect_current_mappings(
        ovs_cli, bridges=existing_bridges, fail_on_error=True
    )
    interconnect = {
        mapping.physnet: mapping
        for mapping in current_mappings
        if mapping.bridge == MICROOVN_BGP_INTERCONNECT
    }
    # Publish MicroOVN's mapping after handoff and leave its ports untouched.
    configured_mappings = mappings
    for mapping in configured_mappings:
        if live := interconnect.get(mapping.physnet):
            logger.warning(
                "Keeping MicroOVN-managed mapping %s in place of configured mapping %s. "
                "Moving this provider network requires a separate cutover.",
                live.physnet_bridge_pair(),
                mapping.physnet_bridge_pair(),
            )
    mappings = [
        mapping
        for mapping in configured_mappings
        if mapping.physnet not in interconnect
    ]
    mappings.extend(
        BridgeMapping(mapping.bridge, mapping.physnet, None)
        for mapping in interconnect.values()
    )
    adopted_bridges = {
        mapping.bridge for mapping in mappings if mapping.require_existing_bridge
    }
    if missing := adopted_bridges - set(existing_bridges):
        raise ValueError(
            f"Expected existing OVS provider bridge(s): {', '.join(sorted(missing))}"
        )
    external_bridge_address = external_bridge_address or IPVANYNETWORK_UNSET
    if adopted_bridges and external_bridge_address != IPVANYNETWORK_UNSET:
        raise ValueError(
            "An adopted provider bridge cannot be used for local networking."
        )

    changes = resolve_ovs_changes(
        current_mappings,
        mappings,
        authoritative_bridges={
            physnet: mapping.bridge for physnet, mapping in interconnect.items()
        },
    )
    logger.debug("OVS external networking changes: %s", changes)

    if remaps := changes["bridge_remaps"]:
        details = ", ".join(
            f"{physnet} ({current} -> {requested})"
            for physnet, (current, requested) in remaps.items()
        )
        raise BridgeRemapError(
            f"Bridge remaps require a separate cutover: {details}. "
            "No provider changes were applied."
        )

    if local_access and (len(mappings) > 1 or interconnect):
        logger.warning(
            "External bridge address configuration requires a single localnet "
            "mapping without a MicroOVN interconnect."
        )
        return

    for mapping in mappings:
        if not mapping.require_existing_bridge:
            continue
        _wait_for_interface(mapping.bridge)
        if mapping.expected_uplinks:
            attached = ovs_cli.list_bridge_interfaces(mapping.bridge)
            if missing_uplinks := set(mapping.expected_uplinks).difference(attached):
                raise ValueError(
                    f"OVS bridge {mapping.bridge} is missing expected uplink(s): "
                    f"{', '.join(sorted(missing_uplinks))}"
                )

    interconnect_macs = (
        _interconnect_mac_mappings(ovs_cli, set(interconnect)) if interconnect else {}
    )
    removals = []
    for bridge_name, change in changes["interface_changes"].items():
        if bridge_name in adopted_bridges or bridge_name == MICROOVN_BGP_INTERCONNECT:
            continue
        for iface in change["removed"]:
            # Only remove interfaces that this snap added. Interfaces attached
            # by an operator (e.g. via MAAS/netplan) are not managed by us and
            # must be left untouched (LP: #2150222).
            if not _is_managed_port(ovs_cli, iface):
                logger.info(
                    f"Skipping removal of unmanaged interface {iface} from "
                    f"bridge {bridge_name}"
                )
                continue
            removals.append((bridge_name, iface))

    if not local_access:
        validate_uplink_ownership(ovs_cli, existing_bridges, mappings, set(removals))
    for bridge, iface in removals:
        logger.info(f"Removing interface {iface} from bridge {bridge}")
        _del_interface_from_bridge(ovs_cli, bridge, iface)

    for bridge_name in changes["removed_bridges"]:
        bridge_ids = ovs_cli.list_table("Bridge", bridge_name, ["external_ids"]).get(
            "external_ids", {}
        )
        if bridge_ids.get("microstack-function") != "ext-bridge":
            logger.info(
                "Keeping OVS bridge %s without a snap ownership marker", bridge_name
            )
            continue
        # Do not tear down a bridge that still carries operator-managed
        # interfaces (e.g. uplinks/VLANs attached via MAAS/netplan). Deleting
        # the bridge would also destroy those, breaking host connectivity
        # (LP: #2150222).
        unmanaged = _get_unmanaged_interfaces_on_bridge(ovs_cli, bridge_name)
        if unmanaged:
            logger.warning(
                f"Skipping removal of ovs bridge {bridge_name}; it still has "
                f"operator-managed interfaces: {', '.join(unmanaged)}"
            )
            continue
        # list-ports omits the bridge-local port but includes other internal
        # ports and patch ports, which list_bridge_interfaces filters out.
        if ovs_cli.vsctl("list-ports", bridge_name, skip_transaction=True).strip():
            logger.warning(
                "Keeping OVS bridge %s because it still has ports", bridge_name
            )
            continue
        logger.info(f"Removing ovs bridge {bridge_name}")
        ovs_cli.del_bridge(bridge_name)

    for bridge_name in changes["added_bridges"]:
        if bridge_name in existing_bridges:
            logger.info("Using existing OVS bridge %s", bridge_name)
            continue
        logger.info(f"Adding ovs bridge {bridge_name}")
        ovs_cli.add_bridge(
            bridge_name,
            "system",
            "protocols=OpenFlow13,OpenFlow15",
            "external_ids:microstack-function=ext-bridge",
            may_exist=False,
        )
    ovs_cli.set(
        "open",
        ".",
        "external_ids",
        {
            "ovn-bridge-mappings": ",".join(
                mapping.physnet_bridge_pair() for mapping in mappings
            )
        },
    )

    for mapping in mappings:
        if (
            not mapping.require_existing_bridge
            and mapping.bridge != MICROOVN_BGP_INTERCONNECT
        ):
            _wait_for_interface(mapping.bridge)

    comment = "openstack-network-agents external network rule"
    if len(mappings) == 1 and local_access:
        # We only support localnet mode for a single virtual physnet
        mapping = mappings[0]
        logger.info(f"configuring external bridge {mapping.bridge}")
        _add_ip_to_interface(mapping.bridge, external_bridge_address)
        external_network = ipaddress.ip_interface(external_bridge_address).network
        _add_iptable_postrouting_rule(str(external_network), comment)
        # This is always gateway as single node only with localnet
        _enable_chassis_as_gateway(ovs_cli)
        return

    # We're in external net mode
    _delete_iptable_postrouting_rule(comment)

    for mapping in mappings:
        if (
            mapping.require_existing_bridge
            or mapping.bridge == MICROOVN_BGP_INTERCONNECT
        ):
            continue
        logger.info(f"Resetting external bridge {mapping.bridge} configuration")
        if mapping.interface:
            logger.info(f"Adding {mapping.interface} to {mapping.bridge}")
            _ensure_single_nic_on_bridge(ovs_cli, mapping.bridge, mapping.interface)
            _ensure_link_up(mapping.interface)
        else:
            logger.info(f"Removing nics from {mapping.bridge}")
            _del_external_nics_from_bridge(ovs_cli, mapping.bridge)
    machine_id = get_machine_id()
    chassis_macs = {
        mapping.physnet: mapping.physnet_mac_pair(machine_id)
        for mapping in configured_mappings
    }
    chassis_macs.update(interconnect_macs)
    ovs_cli.set(
        "open",
        ".",
        "external_ids",
        {"ovn-chassis-mac-mappings": ",".join(chassis_macs.values())},
    )

    if enable_chassis_as_gw:
        _enable_chassis_as_gateway(ovs_cli)
    else:
        _disable_chassis_as_gateway(ovs_cli)
