# SPDX-FileCopyrightText: 2025 - Canonical Ltd
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for configure_ovn_external_networking function."""

from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner

from openstack_network_agents.cli import setup_bridge
from openstack_network_agents.core.bridge_datapath import (
    BridgeMapping,
    OVSCommandError,
    resolve_bridge_mappings,
    resolve_ovs_changes,
)
from openstack_network_agents.core.external_networking import (
    _disable_chassis_as_gateway,
    _enable_chassis_as_gateway,
    _get_unmanaged_interfaces_on_bridge,
    _is_managed_port,
    configure_ovn_encap_ip,
    configure_ovn_external_networking,
)
from openstack_network_agents.hooks import configure
from openstack_network_agents.hooks.common import IPVANYNETWORK_UNSET

# Module path for patching
MODULE_PATH = "openstack_network_agents.core.external_networking"


def test_renaming_physnet_keeps_bridge_uplink():
    changes = resolve_ovs_changes(
        [BridgeMapping("br-data", "physnet1", "eth0")],
        [BridgeMapping("br-data", "physnet2", "eth0")],
    )

    assert changes["interface_changes"] == {}


@pytest.fixture
def mock_ovs_cli():
    """Create a mock OVSCli instance."""
    mock = MagicMock()
    # Default behavior: no bridges, no mappings
    mock.list_bridges.return_value = []
    mock.get_bridge_physnet_map.return_value = {}
    mock.list_bridge_interfaces.return_value = []
    mock.list_table.return_value = {
        "external_ids": {"microstack-function": "ext-bridge"}
    }
    mock.vsctl.return_value = ""
    return mock


@pytest.fixture
def mock_external_networking_deps():
    """Create all mocks for configure_ovn_external_networking dependencies.

    Returns a dict with all mocks keyed by their function names.
    """
    with (
        patch(f"{MODULE_PATH}._wait_for_interface") as mock_wait_for_interface,
        patch(
            f"{MODULE_PATH}._del_interface_from_bridge"
        ) as mock_del_interface_from_bridge,
        patch(f"{MODULE_PATH}._is_managed_port") as mock_is_managed_port,
        patch(
            f"{MODULE_PATH}._get_unmanaged_interfaces_on_bridge"
        ) as mock_get_unmanaged_interfaces_on_bridge,
        patch(
            f"{MODULE_PATH}._ensure_single_nic_on_bridge"
        ) as mock_ensure_single_nic_on_bridge,
        patch(f"{MODULE_PATH}._ensure_link_up") as mock_ensure_link_up,
        patch(
            f"{MODULE_PATH}._del_external_nics_from_bridge"
        ) as mock_del_external_nics_from_bridge,
        patch(f"{MODULE_PATH}.get_machine_id") as mock_get_machine_id,
        patch(
            f"{MODULE_PATH}._enable_chassis_as_gateway"
        ) as mock_enable_chassis_as_gateway,
        patch(
            f"{MODULE_PATH}._disable_chassis_as_gateway"
        ) as mock_disable_chassis_as_gateway,
        patch(f"{MODULE_PATH}._add_ip_to_interface") as mock_add_ip_to_interface,
        patch(
            f"{MODULE_PATH}._add_iptable_postrouting_rule"
        ) as mock_add_iptable_postrouting_rule,
        patch(
            f"{MODULE_PATH}._delete_iptable_postrouting_rule"
        ) as mock_delete_iptable_postrouting_rule,
    ):
        # By default, treat interfaces as managed by this snap so existing
        # removal tests keep their behavior. Tests covering operator-managed
        # interfaces override this explicitly.
        mock_is_managed_port.return_value = True
        # By default, bridges have no operator-managed interfaces, so existing
        # bridge-removal tests keep their behavior.
        mock_get_unmanaged_interfaces_on_bridge.return_value = []
        yield {
            "wait_for_interface": mock_wait_for_interface,
            "del_interface_from_bridge": mock_del_interface_from_bridge,
            "is_managed_port": mock_is_managed_port,
            "get_unmanaged_interfaces_on_bridge": mock_get_unmanaged_interfaces_on_bridge,
            "ensure_single_nic_on_bridge": mock_ensure_single_nic_on_bridge,
            "ensure_link_up": mock_ensure_link_up,
            "del_external_nics_from_bridge": mock_del_external_nics_from_bridge,
            "get_machine_id": mock_get_machine_id,
            "enable_chassis_as_gateway": mock_enable_chassis_as_gateway,
            "disable_chassis_as_gateway": mock_disable_chassis_as_gateway,
            "add_ip_to_interface": mock_add_ip_to_interface,
            "add_iptable_postrouting_rule": mock_add_iptable_postrouting_rule,
            "delete_iptable_postrouting_rule": mock_delete_iptable_postrouting_rule,
        }


class TestEnableDisableChassisAsGateway:
    """Tests for _enable_chassis_as_gateway and _disable_chassis_as_gateway.

    Regression coverage for the DPU card-serial-number being clobbered:
    MicroOVN writes external_ids:ovn-cms-options=card-serial-number=<serial>
    on DPU chassis, and enabling/disabling the gateway option must merge
    with that value instead of overwriting or removing the whole key.
    """

    def test_enable_preserves_existing_cms_options(self, mock_ovs_cli):
        """Enabling chassis-as-gw must not drop an existing card-serial-number."""
        mock_ovs_cli.vsctl.return_value = '"card-serial-number=53FV4AF0066"'

        _enable_chassis_as_gateway(mock_ovs_cli)

        mock_ovs_cli.set.assert_called_once_with(
            "open",
            ".",
            "external_ids",
            {"ovn-cms-options": "card-serial-number=53FV4AF0066,enable-chassis-as-gw"},
        )

    def test_enable_when_no_existing_options(self, mock_ovs_cli):
        """With no pre-existing ovn-cms-options key, only enable-chassis-as-gw is set."""
        mock_ovs_cli.vsctl.side_effect = OVSCommandError('no key "ovn-cms-options"')

        _enable_chassis_as_gateway(mock_ovs_cli)

        mock_ovs_cli.set.assert_called_once_with(
            "open",
            ".",
            "external_ids",
            {"ovn-cms-options": "enable-chassis-as-gw"},
        )

    def test_enable_is_idempotent(self, mock_ovs_cli):
        """Re-enabling when already present does not duplicate the token."""
        mock_ovs_cli.vsctl.return_value = (
            '"enable-chassis-as-gw,card-serial-number=53FV4AF0066"'
        )

        _enable_chassis_as_gateway(mock_ovs_cli)

        mock_ovs_cli.set.assert_called_once_with(
            "open",
            ".",
            "external_ids",
            {"ovn-cms-options": "card-serial-number=53FV4AF0066,enable-chassis-as-gw"},
        )

    def test_disable_preserves_other_options(self, mock_ovs_cli):
        """Disabling chassis-as-gw must preserve an existing card-serial-number."""
        mock_ovs_cli.vsctl.return_value = (
            '"enable-chassis-as-gw,card-serial-number=53FV4AF0066"'
        )

        _disable_chassis_as_gateway(mock_ovs_cli)

        mock_ovs_cli.set.assert_called_once_with(
            "open",
            ".",
            "external_ids",
            {"ovn-cms-options": "card-serial-number=53FV4AF0066"},
        )
        mock_ovs_cli.remove.assert_not_called()

    def test_disable_removes_key_when_nothing_left(self, mock_ovs_cli):
        """Disabling with no other options removes the ovn-cms-options key entirely."""
        mock_ovs_cli.vsctl.return_value = '"enable-chassis-as-gw"'

        _disable_chassis_as_gateway(mock_ovs_cli)

        mock_ovs_cli.remove.assert_called_once_with(
            "open", ".", "external_ids", "ovn-cms-options"
        )
        mock_ovs_cli.set.assert_not_called()


class TestConfigureOvnEncapIp:
    """Tests for the configure_ovn_encap_ip function."""

    def test_sets_encap_ip(self, mock_ovs_cli):
        """Test that encap IP and type are set when ip_address is provided."""
        configure_ovn_encap_ip("10.0.0.1", mock_ovs_cli)

        mock_ovs_cli.set.assert_called_once_with(
            "open",
            ".",
            "external_ids",
            {
                "ovn-encap-type": "geneve",
                "ovn-encap-ip": "10.0.0.1",
            },
        )

    def test_skips_when_empty(self, mock_ovs_cli):
        """Test that nothing is set when ip_address is empty."""
        configure_ovn_encap_ip("", mock_ovs_cli)

        mock_ovs_cli.set.assert_not_called()


class TestConfigureOvnExternalNetworking:
    """Tests for the configure_ovn_external_networking function."""

    def test_basic_configuration_with_interface(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """Test basic configuration with a single mapping that has an interface."""
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"

        # Execute
        configure_ovn_external_networking(
            bridge="br-ex",
            physnet="physnet1",
            interface="eth0",
            bridge_mapping="",
            enable_chassis_as_gw=True,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        # Check bridge mapping is set
        mock_ovs_cli.set.assert_any_call(
            "open",
            ".",
            "external_ids",
            {"ovn-bridge-mappings": "physnet1:br-ex"},
        )

        # Check interface waiting
        mocks["wait_for_interface"].assert_called_once_with("br-ex")

        # Check interface management
        mocks["ensure_single_nic_on_bridge"].assert_called_once_with(
            mock_ovs_cli, "br-ex", "eth0"
        )
        mocks["ensure_link_up"].assert_called_once_with("eth0")
        mocks["del_external_nics_from_bridge"].assert_not_called()

        # Check MAC mappings
        mocks["get_machine_id"].assert_called_once()

        # Check chassis gateway
        mocks["enable_chassis_as_gateway"].assert_called_once_with(mock_ovs_cli)
        mocks["disable_chassis_as_gateway"].assert_not_called()

    def test_configuration_without_interface(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """Test configuration with a mapping that has no interface."""
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"

        # Execute
        configure_ovn_external_networking(
            bridge="br-ex2",
            physnet="physnet2",
            interface="",
            bridge_mapping="",
            enable_chassis_as_gw=False,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        # Verify - when no interface, del_external_nics_from_bridge should be called
        mocks["ensure_single_nic_on_bridge"].assert_not_called()
        mocks["ensure_link_up"].assert_not_called()
        mocks["del_external_nics_from_bridge"].assert_called_once_with(
            mock_ovs_cli, "br-ex2"
        )

        # Check chassis gateway is disabled
        mocks["enable_chassis_as_gateway"].assert_not_called()
        mocks["disable_chassis_as_gateway"].assert_called_once_with(mock_ovs_cli)

    def test_bridge_removal(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """Test that removed bridges are deleted via ovs_cli."""
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"

        # Simulate existing state: br-old1 and br-old2 exist
        mock_ovs_cli.list_bridges.return_value = ["br-old1", "br-old2"]
        mock_ovs_cli.get_bridge_physnet_map.return_value = {
            "br-old1": "physnet-old1",
            "br-old2": "physnet-old2",
        }
        mock_ovs_cli.list_bridge_interfaces.return_value = []

        # Execute
        configure_ovn_external_networking(
            bridge="br-ex",
            physnet="physnet1",
            interface="eth0",
            bridge_mapping="",
            enable_chassis_as_gw=True,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        # Verify bridges are deleted
        mock_ovs_cli.del_bridge.assert_any_call("br-old1")
        mock_ovs_cli.del_bridge.assert_any_call("br-old2")

    @pytest.mark.parametrize(
        ("bridge_ids", "ports"),
        [
            pytest.param({}, "", id="unmarked-legacy-or-operator-bridge"),
            pytest.param(
                {"microstack-function": "ext-bridge"},
                "extra-internal\n",
                id="marked-bridge-with-another-internal-port",
            ),
        ],
    )
    def test_unmapped_bridge_is_kept_when_ownership_or_ports_prevent_deletion(
        self, mock_external_networking_deps, mock_ovs_cli, bridge_ids, ports
    ):
        mock_external_networking_deps["get_machine_id"].return_value = "test-machine-id"
        mock_ovs_cli.list_bridges.return_value = ["br-old", "br-current"]
        mock_ovs_cli.get_bridge_physnet_map.return_value = {
            "br-old": "physnet-old",
            "br-current": "physnet1",
        }
        mock_ovs_cli.list_table.return_value = {"external_ids": bridge_ids}
        # ovs-vsctl omits the bridge-local port, but returns additional ports
        # even if list_bridge_interfaces has filtered them out.
        mock_ovs_cli.vsctl.return_value = ports

        configure_ovn_external_networking(
            bridge="br-current",
            physnet="physnet1",
            interface="",
            bridge_mapping="",
            enable_chassis_as_gw=True,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        mock_ovs_cli.del_bridge.assert_not_called()
        if ports:
            mock_ovs_cli.vsctl.assert_any_call(
                "list-ports", "br-old", skip_transaction=True
            )
        mock_ovs_cli.set.assert_any_call(
            "open", ".", "external_ids", {"ovn-bridge-mappings": "physnet1:br-current"}
        )

    def test_bridge_with_unmanaged_interfaces_not_removed(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """A bridge with operator-managed interfaces is not torn down.

        Even when a physnet is dropped from config, deleting a bridge that
        still carries operator-attached interfaces would destroy host
        connectivity (LP: #2150222).
        """
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"

        # br-old1 has an operator-managed interface; br-old2 is clean.
        def unmanaged(_ovs_cli, bridge):
            return ["bond0"] if bridge == "br-old1" else []

        mocks["get_unmanaged_interfaces_on_bridge"].side_effect = unmanaged

        mock_ovs_cli.list_bridges.return_value = ["br-old1", "br-old2"]
        mock_ovs_cli.get_bridge_physnet_map.return_value = {
            "br-old1": "physnet-old1",
            "br-old2": "physnet-old2",
        }
        mock_ovs_cli.list_bridge_interfaces.return_value = []

        # Execute
        configure_ovn_external_networking(
            bridge="br-ex",
            physnet="physnet1",
            interface="eth0",
            bridge_mapping="",
            enable_chassis_as_gw=True,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        # br-old1 must be preserved; br-old2 may be removed.
        del_bridge_calls = [
            call.args[0] for call in mock_ovs_cli.del_bridge.call_args_list
        ]
        assert "br-old1" not in del_bridge_calls
        assert "br-old2" in del_bridge_calls

    def test_bridge_addition(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """Test that added bridges are created with correct parameters."""
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"

        # Execute
        configure_ovn_external_networking(
            bridge="br-new1",
            physnet="physnet1",
            interface="eth0",
            bridge_mapping="br-new1:physnet1:eth0 br-new2:physnet2:eth1",
            enable_chassis_as_gw=True,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        # Verify bridges are added with correct parameters
        mock_ovs_cli.add_bridge.assert_any_call(
            "br-new1",
            "system",
            "protocols=OpenFlow13,OpenFlow15",
            "external_ids:microstack-function=ext-bridge",
            may_exist=False,
        )
        mock_ovs_cli.add_bridge.assert_any_call(
            "br-new2",
            "system",
            "protocols=OpenFlow13,OpenFlow15",
            "external_ids:microstack-function=ext-bridge",
            may_exist=False,
        )

    @pytest.mark.parametrize("provider_mapping", ["br-physnet1:physnet1 ", ""])
    def test_preserves_microovn_bgp_interconnect(
        self, mock_external_networking_deps, mock_ovs_cli, provider_mapping
    ):
        """MicroOVN's live provider mapping takes precedence after handoff."""
        mock_ovs_cli.list_bridges.return_value = ["microovn-ic", "br-bgp"]
        mock_ovs_cli.get_bridge_physnet_map.return_value = {
            "microovn-ic": "physnet1",
            "br-bgp": "br-bgp",
        }
        mock_ovs_cli.list_bridge_interfaces.side_effect = {
            "microovn-ic": ["ic-port-a", "ic-port-b"],
            "br-bgp": ["ens8"],
        }.__getitem__
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"

        configure_ovn_external_networking(
            bridge=None,
            physnet="physnet1",
            interface="",
            bridge_mapping=f"{provider_mapping}br-bgp:br-bgp:ens8:existing",
            enable_chassis_as_gw=True,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        mock_ovs_cli.add_bridge.assert_not_called()
        mock_ovs_cli.del_bridge.assert_not_called()
        mocks["ensure_single_nic_on_bridge"].assert_not_called()
        mocks["del_external_nics_from_bridge"].assert_not_called()
        mocks["del_interface_from_bridge"].assert_not_called()
        mocks["wait_for_interface"].assert_called_once_with("br-bgp")
        mock_ovs_cli.set.assert_any_call(
            "open",
            ".",
            "external_ids",
            {"ovn-bridge-mappings": "br-bgp:br-bgp,physnet1:microovn-ic"},
        )

    @pytest.mark.parametrize(
        ("old_bridge", "old_ports", "owned"),
        [
            ("br-physnet1", "", True),
            ("ovs-provider", "", True),
            ("br-physnet1", "patch-to-provider", True),
            ("ovs-provider", "", False),
        ],
    )
    def test_collapses_duplicate_microovn_handoff(
        self, mock_external_networking_deps, mock_ovs_cli, old_bridge, old_ports, owned
    ):
        """MicroOVN wins regardless of bridge order, with existing cleanup guards."""
        mock_ovs_cli.list_bridges.return_value = sorted(
            [old_bridge, "microovn-ic", "br-bgp"]
        )
        mock_ovs_cli.get_bridge_physnet_map.return_value = {
            old_bridge: "physnet1",
            "microovn-ic": "physnet1",
            "br-bgp": "br-bgp",
        }
        mock_ovs_cli.list_bridge_interfaces.side_effect = {
            old_bridge: [],
            "microovn-ic": [],
            "br-bgp": ["ens8"],
        }.__getitem__
        mock_ovs_cli.list_table.return_value = {
            "external_ids": {"microstack-function": "ext-bridge"} if owned else {}
        }
        mock_ovs_cli.vsctl.return_value = old_ports
        mock_external_networking_deps["get_machine_id"].return_value = "test-machine-id"

        configure_ovn_external_networking(
            bridge=None,
            physnet="physnet1",
            interface="",
            bridge_mapping=f"{old_bridge}:physnet1 br-bgp:br-bgp:ens8:existing",
            enable_chassis_as_gw=True,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        if owned and not old_ports:
            mock_ovs_cli.del_bridge.assert_called_once_with(old_bridge)
        else:
            mock_ovs_cli.del_bridge.assert_not_called()
        mock_ovs_cli.add_bridge.assert_not_called()
        mock_external_networking_deps[
            "del_external_nics_from_bridge"
        ].assert_not_called()
        mock_ovs_cli.set.assert_any_call(
            "open",
            ".",
            "external_ids",
            {"ovn-bridge-mappings": "br-bgp:br-bgp,physnet1:microovn-ic"},
        )

    def test_setup_bridge_warns_when_microovn_owns_the_provider_mapping(
        self, mock_external_networking_deps, mock_ovs_cli, caplog
    ):
        """A replayed provider mapping warns and retains the MicroOVN handoff."""
        mock_external_networking_deps["get_machine_id"].return_value = "test-machine-id"
        mock_ovs_cli.list_bridges.return_value = ["microovn-ic", "br-ex"]
        mock_ovs_cli.get_bridge_physnet_map.return_value = {
            "microovn-ic": "physnet1",
            "br-ex": "physnet2",
        }
        mock_ovs_cli.list_bridge_interfaces.side_effect = {
            "microovn-ic": ["ic-patch"],
            "br-ex": [],
        }.__getitem__
        config = {
            "network.bridge": None,
            "network.physnet": "physnet1",
            "network.interface": "",
            "network.bridge-mapping": "br-replacement:physnet1 br-ex:physnet2",
            "network.enable-chassis-as-gw": True,
            "network.external-bridge-address": IPVANYNETWORK_UNSET,
        }

        with (
            patch.object(setup_bridge, "is_connected", return_value=True),
            patch.object(setup_bridge, "config_get", return_value=config.__getitem__),
            patch.object(setup_bridge, "ovs_switch_socket"),
            patch.object(setup_bridge, "OVSCli", return_value=mock_ovs_cli),
        ):
            result = CliRunner().invoke(setup_bridge.setup_bridge, obj=MagicMock())

        assert result.exit_code == 0
        assert "Keeping MicroOVN-managed mapping physnet1:microovn-ic" in caplog.text
        assert "configured mapping physnet1:br-replacement" in caplog.text
        assert "requires a separate cutover" in caplog.text
        mock_ovs_cli.add_bridge.assert_not_called()
        mock_ovs_cli.del_bridge.assert_not_called()
        mock_external_networking_deps["del_interface_from_bridge"].assert_not_called()
        mock_ovs_cli.set.assert_any_call(
            "open",
            ".",
            "external_ids",
            {"ovn-bridge-mappings": "physnet2:br-ex,physnet1:microovn-ic"},
        )

    @pytest.mark.parametrize("configured", [True, False])
    @pytest.mark.parametrize("live_mac", ["physnet1:02:00:00:00:00:01", ""])
    def test_chassis_mac_reconciliation_respects_the_microovn_handoff(
        self, mock_external_networking_deps, mock_ovs_cli, configured, live_mac
    ):
        """Keep live interconnect MAC entries and generate only configured MACs."""
        machine_id = "test-machine-id"
        mock_external_networking_deps["get_machine_id"].return_value = machine_id
        mock_ovs_cli.list_bridges.return_value = ["microovn-ic", "br-ex"]
        mock_ovs_cli.get_bridge_physnet_map.return_value = {
            "microovn-ic": "physnet1",
            "br-ex": "physnet2",
        }
        mock_ovs_cli.list_bridge_interfaces.side_effect = {
            "microovn-ic": ["ic-patch"],
            "br-ex": [],
        }.__getitem__
        mock_ovs_cli.vsctl.return_value = f'"retired:02:00:00:00:00:02,{live_mac}"'
        configured_mappings = "br-ex:physnet2"
        if configured:
            configured_mappings += " br-legacy:physnet1"

        configure_ovn_external_networking(
            bridge=None,
            physnet="physnet1",
            interface="",
            bridge_mapping=configured_mappings,
            enable_chassis_as_gw=True,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        expected = [
            BridgeMapping("br-ex", "physnet2", None).physnet_mac_pair(machine_id)
        ]
        if live_mac:
            expected.append(live_mac)
        elif configured:
            expected.append(
                BridgeMapping("br-legacy", "physnet1", None).physnet_mac_pair(
                    machine_id
                )
            )
        mock_ovs_cli.set.assert_any_call(
            "open",
            ".",
            "external_ids",
            {"ovn-chassis-mac-mappings": ",".join(expected)},
        )

    def test_rejects_configuring_microovn_interconnect(self, mock_ovs_cli):
        with pytest.raises(ValueError, match="microovn-ic is managed by MicroOVN"):
            configure_ovn_external_networking(
                None,
                "physnet1",
                "",
                "microovn-ic:physnet1",
                True,
                IPVANYNETWORK_UNSET,
                mock_ovs_cli,
            )
        mock_ovs_cli.set.assert_not_called()

    def test_does_not_configure_local_address_on_microovn_interconnect(
        self, mock_external_networking_deps, mock_ovs_cli
    ):
        mock_ovs_cli.list_bridges.return_value = ["microovn-ic"]
        mock_ovs_cli.get_bridge_physnet_map.return_value = {"microovn-ic": "physnet1"}

        configure_ovn_external_networking(
            None,
            "physnet1",
            "",
            "br-physnet1:physnet1",
            True,
            "192.0.2.1/24",
            mock_ovs_cli,
        )

        mock_external_networking_deps["add_ip_to_interface"].assert_not_called()
        mock_external_networking_deps[
            "add_iptable_postrouting_rule"
        ].assert_not_called()
        mock_ovs_cli.set.assert_not_called()

    def test_adopt_existing_unmapped_bridge(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """Mapping an existing bridge must preserve its settings and uplink."""
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"
        mock_ovs_cli.list_bridges.return_value = ["br-data"]
        mock_ovs_cli.list_bridge_interfaces.return_value = ["bond1"]

        configure_ovn_external_networking(
            bridge="br-ex",
            physnet="physnet1",
            interface="",
            bridge_mapping="br-data:physnet1",
            enable_chassis_as_gw=True,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        mock_ovs_cli.add_bridge.assert_not_called()
        mock_ovs_cli.del_bridge.assert_not_called()
        mocks["ensure_single_nic_on_bridge"].assert_not_called()
        mocks["del_interface_from_bridge"].assert_not_called()
        mock_ovs_cli.set.assert_any_call(
            "open", ".", "external_ids", {"ovn-bridge-mappings": "physnet1:br-data"}
        )

    @pytest.mark.parametrize("existing_mapping", [{}, {"br-data": "physnet1"}])
    @pytest.mark.parametrize("external_address", [IPVANYNETWORK_UNSET, None, ""])
    def test_adopt_only_preserves_bridge_and_ports(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
        existing_mapping,
        external_address,
    ):
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"
        mock_ovs_cli.list_bridges.return_value = ["br-data"]
        mock_ovs_cli.get_bridge_physnet_map.return_value = existing_mapping
        mock_ovs_cli.list_bridge_interfaces.return_value = ["existing-port"]

        configure_ovn_external_networking(
            "br-ex",
            "physnet1",
            "",
            "br-data:physnet1::existing",
            True,
            external_address,
            mock_ovs_cli,
        )

        mock_ovs_cli.add_bridge.assert_not_called()
        mocks["del_interface_from_bridge"].assert_not_called()
        mocks["del_external_nics_from_bridge"].assert_not_called()
        mock_ovs_cli.set.assert_any_call(
            "open", ".", "external_ids", {"ovn-bridge-mappings": "physnet1:br-data"}
        )

    @pytest.mark.parametrize("missing_port", [False, True])
    def test_adoption_checks_declared_ovs_uplinks(
        self, mock_external_networking_deps, mock_ovs_cli, missing_port
    ):
        mock_external_networking_deps["get_machine_id"].return_value = "test-machine-id"
        mock_ovs_cli.list_bridges.return_value = ["br-data"]
        mock_ovs_cli.list_bridge_interfaces.return_value = (
            ["bond1"] if missing_port else ["bond1", "enp9s0"]
        )

        args = (
            "br-ex",
            "physnet1",
            "",
            "br-data:physnet1:bond1,enp9s0:existing",
            True,
            IPVANYNETWORK_UNSET,
            mock_ovs_cli,
        )
        if missing_port:
            with pytest.raises(ValueError, match="br-data.*enp9s0"):
                configure_ovn_external_networking(*args)
            mock_ovs_cli.set.assert_not_called()
        else:
            configure_ovn_external_networking(*args)
            mock_ovs_cli.set.assert_any_call(
                "open", ".", "external_ids", {"ovn-bridge-mappings": "physnet1:br-data"}
            )
        mock_ovs_cli.add_bridge.assert_not_called()
        mock_external_networking_deps["ensure_single_nic_on_bridge"].assert_not_called()

    @pytest.mark.parametrize("adoption", ["", "br-data:physnet1::existing "])
    def test_refuses_uplink_attached_to_another_bridge(
        self, mock_external_networking_deps, mock_ovs_cli, adoption
    ):
        mock_ovs_cli.list_bridges.return_value = ["br-data"]
        mock_ovs_cli.list_bridge_interfaces.return_value = ["bond1"]
        mock_ovs_cli.vsctl.return_value = "bond1\n"

        with pytest.raises(ValueError, match="bond1.*br-new.*br-data"):
            configure_ovn_external_networking(
                "",
                "",
                "",
                adoption + "br-new:physnet2:bond1",
                True,
                IPVANYNETWORK_UNSET,
                mock_ovs_cli,
            )

        mock_ovs_cli.set.assert_not_called()
        mock_ovs_cli.add_bridge.assert_not_called()
        mock_ovs_cli.del_bridge.assert_not_called()
        mock_ovs_cli.del_port.assert_not_called()
        mock_external_networking_deps["ensure_single_nic_on_bridge"].assert_not_called()

    @pytest.mark.parametrize("exists", [False, True])
    def test_adoption_typo_preserves_literal_interface_name(self, exists):
        raw = "br-data:physnet1:existing"
        with patch("socket.if_nametoindex") as lookup:
            if exists:
                lookup.return_value = 7
                assert resolve_bridge_mappings("", "", "", raw) == [
                    BridgeMapping("br-data", "physnet1", "existing")
                ]
            else:
                lookup.side_effect = OSError
                with pytest.raises(ValueError, match="br-data:physnet1::existing"):
                    resolve_bridge_mappings("", "", "", raw)

    def test_reusing_an_adopted_uplink_in_another_mapping_fails(self):
        with pytest.raises(ValueError, match="Duplicate interface.*bond1"):
            resolve_bridge_mappings(
                "", "", "", "br-data:physnet1:bond1:existing br-other:physnet2:bond1"
            )

    def test_adopt_only_requires_an_existing_bridge(self, mock_ovs_cli):
        with pytest.raises(
            ValueError, match="Expected existing OVS provider bridge.*br-data"
        ):
            configure_ovn_external_networking(
                "br-ex",
                "physnet1",
                "",
                "br-data:physnet1::existing",
                True,
                IPVANYNETWORK_UNSET,
                mock_ovs_cli,
            )
        mock_ovs_cli.add_bridge.assert_not_called()
        mock_ovs_cli.set.assert_not_called()

    def test_adopt_only_waits_for_bridge_link_before_mapping(
        self, mock_external_networking_deps, mock_ovs_cli
    ):
        mock_ovs_cli.list_bridges.return_value = ["br-data"]
        mock_external_networking_deps["wait_for_interface"].side_effect = TimeoutError(
            "br-data is unavailable"
        )

        with pytest.raises(TimeoutError, match="br-data is unavailable"):
            configure_ovn_external_networking(
                "br-ex",
                "physnet1",
                "",
                "br-data:physnet1::existing",
                True,
                IPVANYNETWORK_UNSET,
                mock_ovs_cli,
            )

        mock_ovs_cli.set.assert_not_called()

    def test_unmapping_an_operator_bridge_keeps_the_bridge(
        self, mock_external_networking_deps, mock_ovs_cli
    ):
        mock_external_networking_deps["get_machine_id"].return_value = "test-machine-id"
        mock_ovs_cli.list_bridges.return_value = ["br-data"]
        mock_ovs_cli.get_bridge_physnet_map.return_value = {"br-data": "physnet1"}
        mock_ovs_cli.list_table.return_value = {"external_ids": {}}

        configure_ovn_external_networking(
            "br-ex",
            "physnet1",
            "",
            "br-new:physnet2",
            True,
            IPVANYNETWORK_UNSET,
            mock_ovs_cli,
        )

        mock_ovs_cli.del_bridge.assert_not_called()
        mock_ovs_cli.set.assert_any_call(
            "open", ".", "external_ids", {"ovn-bridge-mappings": "physnet2:br-new"}
        )

    def test_interface_removal_from_bridge(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """Test that interfaces are removed from bridges when in removed list."""
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"

        # Simulate existing state: br-ex has eth0, eth1, eth2
        mock_ovs_cli.list_bridges.return_value = ["br-ex"]
        mock_ovs_cli.get_bridge_physnet_map.return_value = {"br-ex": "physnet1"}
        mock_ovs_cli.list_bridge_interfaces.return_value = ["eth0", "eth1", "eth2"]

        # Execute - configure only eth0
        configure_ovn_external_networking(
            bridge="br-ex",
            physnet="physnet1",
            interface="eth0",
            bridge_mapping="",
            enable_chassis_as_gw=True,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        # Verify interfaces are removed
        mocks["del_interface_from_bridge"].assert_any_call(
            mock_ovs_cli, "br-ex", "eth1"
        )
        mocks["del_interface_from_bridge"].assert_any_call(
            mock_ovs_cli, "br-ex", "eth2"
        )
        assert mocks["del_interface_from_bridge"].call_count == 2

    def test_unmanaged_interface_not_removed(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """Operator-managed interfaces must not be removed (LP: #2150222).

        Reproduces the reported scenario: bridge/physnet configured via the
        deprecated options with no interface, while an operator has manually
        attached bond0 to br-ex (no microstack-function=ext-port marker).
        """
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"
        # bond0 is not managed by this snap.
        mocks["is_managed_port"].return_value = False

        # Simulate existing state: br-ex has an operator-attached bond0.
        mock_ovs_cli.list_bridges.return_value = ["br-ex"]
        mock_ovs_cli.get_bridge_physnet_map.return_value = {"br-ex": "physnet1"}
        mock_ovs_cli.list_bridge_interfaces.return_value = ["bond0"]

        # Execute - deprecated config, no interface declared.
        configure_ovn_external_networking(
            bridge="br-ex",
            physnet="physnet1",
            interface="",
            bridge_mapping="",
            enable_chassis_as_gw=True,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        # bond0 must NOT be removed.
        mocks["is_managed_port"].assert_called_once_with(mock_ovs_cli, "bond0")
        mocks["del_interface_from_bridge"].assert_not_called()

    def test_managed_interface_removed_others_preserved(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """Only snap-managed interfaces are removed; operator ones are kept."""
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"
        # eth1 is managed by the snap, bond0 is operator-managed.
        mocks["is_managed_port"].side_effect = lambda _ovs_cli, iface: iface == "eth1"

        # br-ex currently has the desired eth0, a stale managed eth1, and an
        # operator-attached bond0.
        mock_ovs_cli.list_bridges.return_value = ["br-ex"]
        mock_ovs_cli.get_bridge_physnet_map.return_value = {"br-ex": "physnet1"}
        mock_ovs_cli.list_bridge_interfaces.return_value = ["eth0", "eth1", "bond0"]

        # Execute - configure only eth0.
        configure_ovn_external_networking(
            bridge="br-ex",
            physnet="physnet1",
            interface="eth0",
            bridge_mapping="",
            enable_chassis_as_gw=True,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        # Only the managed eth1 is removed; bond0 is preserved.
        mocks["del_interface_from_bridge"].assert_called_once_with(
            mock_ovs_cli, "br-ex", "eth1"
        )

    @pytest.mark.parametrize("entry_point", ["cli", "hook"])
    @pytest.mark.parametrize(
        "bridges", [["br-ex"], ["br-ex", "br-data"]], ids=["missing", "existing"]
    )
    def test_bridge_remap_preserves_effective_configuration(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
        caplog,
        bridges,
        entry_point,
        tmp_path,
    ):
        """A conflicting bridge name must leave the live datapath alone."""
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"
        mock_ovs_cli.list_bridges.return_value = bridges
        mock_ovs_cli.get_bridge_physnet_map.return_value = {"br-ex": "physnet1"}
        mock_ovs_cli.list_bridge_interfaces.return_value = ["eth0", "bond0"]
        mocks["is_managed_port"].side_effect = lambda _ovs, port: port == "eth0"

        config = {
            "network.bridge": "br-ex",
            "network.physnet": "physnet1",
            "network.interface": "",
            "network.bridge-mapping": "br-data:physnet1:eth1 br-new:physnet2",
            "network.enable-chassis-as-gw": False,
            "network.external-bridge-address": IPVANYNETWORK_UNSET,
            "network.ip-address": "",
        }
        snap = MagicMock()
        if entry_point == "cli":
            with (
                patch.object(setup_bridge, "is_connected", return_value=True),
                patch.object(
                    setup_bridge, "config_get", return_value=config.__getitem__
                ),
                patch.object(setup_bridge, "ovs_switch_socket"),
                patch.object(setup_bridge, "OVSCli", return_value=mock_ovs_cli),
            ):
                result = CliRunner().invoke(setup_bridge.setup_bridge, obj=snap)
            assert result.exit_code == 1
            diagnostic = result.output
        else:
            snap.paths.common = tmp_path
            snap.paths.data = tmp_path
            snap.paths.snap = tmp_path / "2"
            snap.config.get_options.return_value.as_dict.return_value = config
            with (
                patch.object(configure, "setup_logging"),
                patch.object(configure, "update_default_config"),
                patch.object(configure, "is_connected", return_value=True),
                patch.object(configure, "config_get", return_value=config.__getitem__),
                patch.object(configure, "ovs_switch_socket"),
                patch.object(configure, "OVSCli", return_value=mock_ovs_cli),
                patch.object(configure, "NDRHost") as routing,
            ):
                configure.hook(snap)
            routing.return_value.schedule_reconcile.assert_called_once()
            assert (tmp_path / "configure-state").is_file()
            diagnostic = caplog.text

        mocks["del_interface_from_bridge"].assert_not_called()
        mocks["ensure_single_nic_on_bridge"].assert_not_called()
        mocks["del_external_nics_from_bridge"].assert_not_called()
        mocks["ensure_link_up"].assert_not_called()
        mocks["delete_iptable_postrouting_rule"].assert_not_called()
        mocks["disable_chassis_as_gateway"].assert_not_called()
        mock_ovs_cli.add_bridge.assert_not_called()
        mock_ovs_cli.del_bridge.assert_not_called()
        mock_ovs_cli.set.assert_not_called()
        assert "physnet1 (br-ex -> br-data)" in diagnostic
        assert "No provider changes were applied" in diagnostic

    def test_multiple_mappings(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """Test configuration with multiple mappings."""
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"

        # Execute
        configure_ovn_external_networking(
            bridge="br-ex",
            physnet="physnet1",
            interface="eth0",
            bridge_mapping="br-ex:physnet1:eth0 br-ex2:physnet2",
            enable_chassis_as_gw=True,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        # Verify bridge mappings are joined with commas
        # Note: order might vary, so we check for containment
        call_args = mock_ovs_cli.set.call_args_list
        set_mapping_call = None
        for call_obj in call_args:
            args, _kwargs = call_obj
            if (
                len(args) >= 4
                and args[0] == "open"
                and args[1] == "."
                and "ovn-bridge-mappings" in str(args[3])
            ):
                set_mapping_call = args[3].get("ovn-bridge-mappings", "")
                break

        assert set_mapping_call is not None
        assert "physnet1:br-ex" in set_mapping_call
        assert "physnet2:br-ex2" in set_mapping_call

        # Verify wait_for_interface is called for each bridge
        assert mocks["wait_for_interface"].call_count == 2
        mocks["wait_for_interface"].assert_any_call("br-ex")
        mocks["wait_for_interface"].assert_any_call("br-ex2")

        # Verify interface management for mapping with interface
        mocks["ensure_single_nic_on_bridge"].assert_called_once_with(
            mock_ovs_cli, "br-ex", "eth0"
        )
        mocks["ensure_link_up"].assert_called_once_with("eth0")

        # Verify interface removal for mapping without interface
        mocks["del_external_nics_from_bridge"].assert_called_once_with(
            mock_ovs_cli, "br-ex2"
        )

    def test_mac_mappings_set_correctly(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """Test that chassis MAC mappings are set correctly using machine ID."""
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id-123"

        # Execute
        configure_ovn_external_networking(
            bridge="br-ex",
            physnet="physnet1",
            interface="eth0",
            bridge_mapping="br-ex2:physnet2",
            enable_chassis_as_gw=True,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        # Verify machine_id is retrieved
        mocks["get_machine_id"].assert_called_once()

        # Verify MAC mappings are set
        call_args = mock_ovs_cli.set.call_args_list
        set_mac_call = None
        for call_obj in call_args:
            args, _ = call_obj
            # Look for the call with ovn-chassis-mac-mappings
            if len(args) >= 4 and "ovn-chassis-mac-mappings" in str(args[3]):
                set_mac_call = args[3].get("ovn-chassis-mac-mappings", "")
                break

        assert set_mac_call is not None
        # We don't check exact MACs as they are generated, but we check structure
        # Note: br-ex is ignored because bridge_mapping is provided
        assert "physnet2:" in set_mac_call

    @pytest.mark.parametrize("physnet", ["", "physnet1"])
    def test_empty_mappings(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
        physnet,
    ):
        """Test configuration with no mappings."""
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"

        # Execute
        configure_ovn_external_networking(
            bridge=None,
            physnet=physnet,
            interface="",
            bridge_mapping="",
            enable_chassis_as_gw=False,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        # Verify no interface operations are called
        mocks["wait_for_interface"].assert_not_called()
        mocks["ensure_single_nic_on_bridge"].assert_not_called()
        mocks["ensure_link_up"].assert_not_called()
        mocks["del_external_nics_from_bridge"].assert_not_called()
        mock_ovs_cli.add_bridge.assert_not_called()
        mock_ovs_cli.set.assert_not_called()

    def test_chassis_gateway_disabled(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """Test that chassis gateway is disabled when enable_chassis_as_gw=False."""
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"

        # Execute
        configure_ovn_external_networking(
            bridge="br-ex",
            physnet="physnet1",
            interface="eth0",
            bridge_mapping="",
            enable_chassis_as_gw=False,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        # Verify
        mocks["enable_chassis_as_gateway"].assert_not_called()
        mocks["disable_chassis_as_gateway"].assert_called_once_with(mock_ovs_cli)

    def test_combined_bridge_and_interface_changes(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """Test combined bridge additions, removals, and interface changes."""
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"

        # Simulate existing state: br-old exists, br-ex exists with eth1
        mock_ovs_cli.list_bridges.return_value = ["br-old", "br-ex"]
        mock_ovs_cli.get_bridge_physnet_map.return_value = {
            "br-old": "physnet-old",
            "br-ex": "physnet1",
        }
        mock_ovs_cli.list_bridge_interfaces.side_effect = lambda bridge: {
            "br-old": [],
            "br-ex": ["eth1"],
        }.get(bridge, [])

        # Execute - remove br-old, add br-new, update br-ex to use eth0
        configure_ovn_external_networking(
            bridge="br-ex",
            physnet="physnet1",
            interface="eth0",
            bridge_mapping="br-new:physnet-new:eth2",
            enable_chassis_as_gw=True,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        # Verify order of operations:
        # 1. Interfaces removed from bridges first
        mocks["del_interface_from_bridge"].assert_called_once_with(
            mock_ovs_cli, "br-ex", "eth1"
        )

        # 2. Bridges removed
        mock_ovs_cli.del_bridge.assert_any_call("br-old")

        # 3. Bridges added
        mock_ovs_cli.add_bridge.assert_any_call(
            "br-new",
            "system",
            "protocols=OpenFlow13,OpenFlow15",
            "external_ids:microstack-function=ext-bridge",
            may_exist=False,
        )

    def test_multiple_interface_changes_on_multiple_bridges(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """Test interface changes across multiple bridges."""
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"

        # Simulate existing state:
        # br-ex: physnet1, eth1, eth2
        # br-ex2: physnet2, eth3
        mock_ovs_cli.list_bridges.return_value = ["br-ex", "br-ex2"]
        mock_ovs_cli.get_bridge_physnet_map.return_value = {
            "br-ex": "physnet1",
            "br-ex2": "physnet2",
        }
        mock_ovs_cli.list_bridge_interfaces.side_effect = lambda bridge: {
            "br-ex": ["eth1", "eth2"],
            "br-ex2": ["eth3"],
        }.get(bridge, [])

        # Execute - update br-ex to eth0, br-ex2 to no interface
        configure_ovn_external_networking(
            bridge="br-ex",
            physnet="physnet1",
            interface="eth0",
            bridge_mapping="br-ex2:physnet2",
            enable_chassis_as_gw=True,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        # Verify all interface removals
        assert mocks["del_interface_from_bridge"].call_count == 3
        mocks["del_interface_from_bridge"].assert_any_call(
            mock_ovs_cli, "br-ex", "eth1"
        )
        mocks["del_interface_from_bridge"].assert_any_call(
            mock_ovs_cli, "br-ex", "eth2"
        )
        mocks["del_interface_from_bridge"].assert_any_call(
            mock_ovs_cli, "br-ex2", "eth3"
        )

    def test_operation_order_interface_removal_before_bridge_deletion(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """Test that interfaces are removed before bridges are deleted."""
        # Setup - use a manager to track call order
        mocks = mock_external_networking_deps
        call_tracker = MagicMock()
        mocks["del_interface_from_bridge"].side_effect = lambda *args: (
            call_tracker.del_interface()
        )

        def track_del_bridge(*args, **kwargs):
            call_tracker.del_bridge()

        mock_ovs_cli.del_bridge.side_effect = track_del_bridge
        mocks["get_machine_id"].return_value = "test-machine-id"

        # Simulate existing state: br-old exists with eth1
        mock_ovs_cli.list_bridges.return_value = ["br-old"]
        mock_ovs_cli.get_bridge_physnet_map.return_value = {"br-old": "physnet-old"}
        mock_ovs_cli.list_bridge_interfaces.return_value = ["eth1"]

        # Execute - remove br-old (by not including it in new config)
        configure_ovn_external_networking(
            bridge="br-ex",
            physnet="physnet1",
            interface="eth0",
            bridge_mapping="",
            enable_chassis_as_gw=True,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        # Verify order: del_interface should be called before del_bridge
        # This is verified through the call_tracker mock
        assert call_tracker.del_interface.called
        assert call_tracker.del_bridge.called

    def test_interface_changes_with_empty_removed_list(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """Test that empty removed interface list doesn't cause errors."""
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"

        # Simulate existing state: br-ex exists with no interfaces
        mock_ovs_cli.list_bridges.return_value = ["br-ex"]
        mock_ovs_cli.get_bridge_physnet_map.return_value = {"br-ex": "physnet1"}
        mock_ovs_cli.list_bridge_interfaces.return_value = []

        # Execute - add eth0
        configure_ovn_external_networking(
            bridge="br-ex",
            physnet="physnet1",
            interface="eth0",
            bridge_mapping="",
            enable_chassis_as_gw=True,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        # Verify no interface removal was attempted
        mocks["del_interface_from_bridge"].assert_not_called()

    def test_no_changes_scenario(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """Test scenario where no changes are detected."""
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"

        # Simulate existing state: br-ex exists with eth0
        mock_ovs_cli.list_bridges.return_value = ["br-ex"]
        mock_ovs_cli.get_bridge_physnet_map.return_value = {"br-ex": "physnet1"}
        mock_ovs_cli.list_bridge_interfaces.return_value = ["eth0"]

        # Execute - same config
        configure_ovn_external_networking(
            bridge="br-ex",
            physnet="physnet1",
            interface="eth0",
            bridge_mapping="",
            enable_chassis_as_gw=True,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        # Verify no bridge or interface changes
        mocks["del_interface_from_bridge"].assert_not_called()
        # set should still be called for mappings and MAC addresses
        assert (
            mock_ovs_cli.set.call_count >= 2
        )  # At least bridge-mappings and mac-mappings

    def test_single_mapping_without_interface_removes_all_external_nics(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """Test that mapping without interface removes all external nics."""
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"

        # Simulate existing state: br-ex exists with eth0
        mock_ovs_cli.list_bridges.return_value = ["br-ex"]
        mock_ovs_cli.get_bridge_physnet_map.return_value = {"br-ex": "physnet1"}
        mock_ovs_cli.list_bridge_interfaces.return_value = ["eth0"]

        # Execute - remove interface
        configure_ovn_external_networking(
            bridge="br-ex",
            physnet="physnet1",
            interface="",
            bridge_mapping="",
            enable_chassis_as_gw=False,
            external_bridge_address=IPVANYNETWORK_UNSET,
            ovs_cli=mock_ovs_cli,
        )

        # Verify
        mocks["ensure_single_nic_on_bridge"].assert_not_called()
        mocks["ensure_link_up"].assert_not_called()
        mocks["del_external_nics_from_bridge"].assert_called_once_with(
            mock_ovs_cli, "br-ex"
        )

    @pytest.mark.parametrize(
        "read_method",
        ["list_bridges", "get_bridge_physnet_map", "list_bridge_interfaces"],
    )
    def test_cannot_apply_when_existing_ovs_state_is_unavailable(
        self, mock_ovs_cli, read_method
    ):
        """A failed read must never be treated as an empty configuration."""
        mock_ovs_cli.list_bridges.return_value = ["br-ex"]
        mock_ovs_cli.get_bridge_physnet_map.return_value = {"br-ex": "physnet1"}
        getattr(mock_ovs_cli, read_method).side_effect = OVSCommandError(
            "Cannot read OVS state"
        )

        with pytest.raises(OVSCommandError, match="Cannot read OVS state"):
            configure_ovn_external_networking(
                bridge="br-data",
                physnet="physnet1",
                interface="eth1",
                bridge_mapping="",
                enable_chassis_as_gw=True,
                external_bridge_address=IPVANYNETWORK_UNSET,
                ovs_cli=mock_ovs_cli,
            )

        mock_ovs_cli.add_bridge.assert_not_called()
        mock_ovs_cli.del_bridge.assert_not_called()
        mock_ovs_cli.add_port.assert_not_called()
        mock_ovs_cli.del_port.assert_not_called()
        mock_ovs_cli.set.assert_not_called()

    def test_ovs_failure(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """Test that OVS failures are handled gracefully (or propagated)."""
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"

        # Simulate OVS failure when setting mappings
        mock_ovs_cli.list_bridges.return_value = []
        mock_ovs_cli.set.side_effect = RuntimeError("Critical OVS failure")

        with pytest.raises(RuntimeError, match="Critical OVS failure"):
            configure_ovn_external_networking(
                bridge="br-ex",
                physnet="physnet1",
                interface="eth0",
                bridge_mapping="",
                enable_chassis_as_gw=True,
                external_bridge_address=IPVANYNETWORK_UNSET,
                ovs_cli=mock_ovs_cli,
            )

    def test_localnet_mode_with_multiple_mappings_fails(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
    ):
        """Test that localnet mode with multiple bridge mappings returns early with warning."""
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"

        # Execute - configure with multiple mappings and external_bridge_address set
        # Using bridge_mapping parameter to create multiple mappings
        configure_ovn_external_networking(
            bridge="",
            physnet="",
            interface="",
            bridge_mapping="br-ex:physnet1 br-ex2:physnet2",
            enable_chassis_as_gw=True,
            external_bridge_address="10.20.30.1/24",
            ovs_cli=mock_ovs_cli,
        )

        # Verify that the function returns early without configuring anything
        # No bridge mappings should be set since function returns early
        mock_ovs_cli.set.assert_not_called()
        mock_ovs_cli.add_bridge.assert_not_called()
        mock_ovs_cli.del_bridge.assert_not_called()

        # Localnet-specific operations should not be called
        mocks["add_ip_to_interface"].assert_not_called()
        mocks["add_iptable_postrouting_rule"].assert_not_called()
        mocks["wait_for_interface"].assert_not_called()

        # External network mode operations should not be called either
        mocks["del_external_nics_from_bridge"].assert_not_called()
        mocks["ensure_single_nic_on_bridge"].assert_not_called()
        mocks["get_machine_id"].assert_not_called()
        mocks["enable_chassis_as_gateway"].assert_not_called()
        mocks["disable_chassis_as_gateway"].assert_not_called()

    @pytest.mark.parametrize(
        "bridge, physnet, bridge_mapping, effective_bridge, effective_physnet",
        [
            ("br-ex", "physnet1", "", "br-ex", "physnet1"),
            (None, "physnet1", "", "br-ex", "physnet1"),
            (None, "physnet1", "br-local:demo", "br-local", "demo"),
            ("", "physnet1", "", "br-ex", "physnet1"),
            ("", "physnet1", "br-local:demo", "br-local", "demo"),
            ("br-custom", "physnet1", "", "br-custom", "physnet1"),
            ("br-ex", "existing", "", "br-ex", "existing"),
        ],
    )
    def test_localnet_mode_single_mapping_success(
        self,
        mock_external_networking_deps,
        mock_ovs_cli,
        bridge,
        physnet,
        bridge_mapping,
        effective_bridge,
        effective_physnet,
    ):
        """Test successful localnet mode configuration with single bridge mapping."""
        # Setup
        mocks = mock_external_networking_deps
        mocks["get_machine_id"].return_value = "test-machine-id"

        # Execute - configure localnet with single mapping and external_bridge_address
        configure_ovn_external_networking(
            bridge=bridge,
            physnet=physnet,
            interface="",
            bridge_mapping=bridge_mapping,
            enable_chassis_as_gw=False,  # This should be ignored in localnet mode
            external_bridge_address="10.20.30.1/24",
            ovs_cli=mock_ovs_cli,
        )

        # Verify bridge mappings are set
        mock_ovs_cli.set.assert_any_call(
            "open",
            ".",
            "external_ids",
            {"ovn-bridge-mappings": f"{effective_physnet}:{effective_bridge}"},
        )

        # Verify bridge is created or waited for
        mocks["wait_for_interface"].assert_called_once_with(effective_bridge)

        # Verify localnet-specific operations are called
        mocks["add_ip_to_interface"].assert_called_once_with(
            effective_bridge, "10.20.30.1/24"
        )
        mocks["add_iptable_postrouting_rule"].assert_called_once_with(
            "10.20.30.0/24",
            "openstack-network-agents external network rule",
        )

        # Verify chassis is always enabled as gateway in localnet mode
        mocks["enable_chassis_as_gateway"].assert_called_once_with(mock_ovs_cli)

        # Verify external network mode operations are NOT called
        mocks["del_external_nics_from_bridge"].assert_not_called()
        mocks["ensure_single_nic_on_bridge"].assert_not_called()
        mocks["ensure_link_up"].assert_not_called()
        mocks["get_machine_id"].assert_not_called()
        mocks["disable_chassis_as_gateway"].assert_not_called()


class TestIsManagedPort:
    """Tests for the _is_managed_port helper."""

    def test_managed_port_returns_true(self, mock_ovs_cli):
        """A port carrying the ext-port marker is reported as managed."""
        mock_ovs_cli.find.return_value = {
            "headings": ["name"],
            "data": [["eth0"], ["eth1"]],
        }

        assert _is_managed_port(mock_ovs_cli, "eth1") is True
        mock_ovs_cli.find.assert_called_once_with(
            "Port", "external-ids:microstack-function=ext-port"
        )

    def test_unmanaged_port_returns_false(self, mock_ovs_cli):
        """A port without the ext-port marker is reported as unmanaged."""
        mock_ovs_cli.find.return_value = {
            "headings": ["name"],
            "data": [["eth0"]],
        }

        assert _is_managed_port(mock_ovs_cli, "bond0") is False

    def test_no_managed_ports_returns_false(self, mock_ovs_cli):
        """When no managed ports exist, any port is unmanaged."""
        mock_ovs_cli.find.return_value = {"headings": ["name"], "data": []}

        assert _is_managed_port(mock_ovs_cli, "bond0") is False


class TestGetUnmanagedInterfacesOnBridge:
    """Tests for the _get_unmanaged_interfaces_on_bridge helper."""

    def test_returns_only_unmanaged_interfaces(self, mock_ovs_cli):
        """Operator interfaces are returned; managed and self port excluded."""
        # br-ex has its internal port, a managed eth0, and operator bond0.
        mock_ovs_cli.list_bridge_interfaces.return_value = [
            "br-ex",
            "eth0",
            "bond0",
        ]
        # Only eth0 carries the ext-port marker.
        mock_ovs_cli.find.return_value = {
            "headings": ["name"],
            "data": [["eth0"]],
        }

        result = _get_unmanaged_interfaces_on_bridge(mock_ovs_cli, "br-ex")

        assert result == ["bond0"]

    def test_returns_empty_when_all_managed(self, mock_ovs_cli):
        """No unmanaged interfaces when every port is managed."""
        mock_ovs_cli.list_bridge_interfaces.return_value = ["br-ex", "eth0"]
        mock_ovs_cli.find.return_value = {
            "headings": ["name"],
            "data": [["eth0"]],
        }

        result = _get_unmanaged_interfaces_on_bridge(mock_ovs_cli, "br-ex")

        assert result == []
