# coding: utf-8
# Copyright 2013 OpenStack Foundation
# All Rights Reserved.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

"""
/hosts endpoint for Daisy v1 API
"""
import ast
from collections import defaultdict
import fcntl
import json
import netaddr
import netifaces
import os
import re
import six
import socket
import struct
import subprocess
import time
import shutil

try:
    import ConfigParser
except ImportError:
    import configparser as ConfigParser
from oslo_log import log as logging
from oslo_utils import encodeutils
from oslo_utils import importutils
from oslo_config import cfg
from webob.exc import HTTPBadRequest
from webob.exc import HTTPConflict
from webob.exc import HTTPForbidden
from webob.exc import HTTPNotFound
from webob.exc import HTTPInternalServerError
from webob import Response

from daisy.api import policy
import daisy.api.v1
from daisy.api.v1 import controller
from daisy.api.v1 import filters
from daisy.common import exception
from daisy.common import utils
from daisy.common import wsgi
from daisy import i18n
import daisy.registry.client.v1.api as registry
import daisy.api.backends.common as daisy_cmn
from daisy.api import common as api_cmn
from daisy.api.backends import driver
from daisy.api.backends.osinstall import osdriver
from daisy.db.sqlalchemy import api as db_api
from daisy.api.v2 import target_factory
import daisy.api.backends.tecs.common as tecs_cmn
from daisy.api.backends.plugins import common as plug_cmn
from daisy.neutron import neutron_check
from daisy.api.configset import clush
from daisy.api.v2 import discovery_hardware
from daisy.api.silence_install import threadpool
import daisy.api.ha_common as ha_cmn
from daisy.api.backends.tecs.tecsclient import IronicClient
from daisy.domain.model.host import host_networks
from daisy.domain.action.host.discover import HostDiscoverService
from daisy.domain.model.network import network as model_network
from paas_lcm.api.v2.hosts import Controller as HostController

LOG = logging.getLogger(__name__)
_ = i18n._
_LE = i18n._LE
_LI = i18n._LI
_LW = i18n._LW
SUPPORTED_PARAMS = daisy.api.v1.SUPPORTED_PARAMS
SUPPORTED_FILTERS = daisy.api.v1.SUPPORTED_FILTERS
ACTIVE_IMMUTABLE = daisy.api.v1.ACTIVE_IMMUTABLE

DISCOVER_DEFAULTS = {
    'listen_port': '5050',
    'ironic_url': 'http://127.0.0.1:6385/v1',
}

ML2_TYPE = [
    'ovs',
    'dvs',
    'ovs,sriov(macvtap)',
    'ovs,sriov(direct)',
    'sriov(macvtap)',
    'sriov(direct)',
    'dvs,sriov(direct)']
NEED_VF_TYPE = ['dvs,sriov']
SUPPORT_HOST_PAGE_SIZE = ['2M', '1G']
config = ConfigParser.ConfigParser()
config.read(daisy_cmn.daisy_conf_file)
try:
    OS_INSTALL_TYPE = config.get("OS", "os_install_type")
except (ConfigParser.NoSectionError, ConfigParser.NoOptionError):
    OS_INSTALL_TYPE = 'pxe'

CONF = cfg.CONF

_OS_HANDLE = None

SERVICE_DISK_ROLE_PARAM = ['controller_glance', 'mongodb']
DB_SHARE_DISK_PARAM = ['db']

# ccb require: EC614008568429
RESERVED_MEM_G = 20


def get_os_handle():
    global _OS_HANDLE
    if _OS_HANDLE is not None:
        return _OS_HANDLE

    _OS_HANDLE = osdriver.load_install_os_driver(OS_INSTALL_TYPE)
    return _OS_HANDLE


def get_backend():
    config = ConfigParser.ConfigParser()
    config.read(daisy_cmn.daisy_conf_file)
    backend = config.get("BACKEND", "default_backend_types")
    backend = backend.split(",")
    return backend


class Controller(controller.BaseController, HostController):
    """
    WSGI controller for hosts resource in Daisy v1 API

    The hosts resource API is a RESTful web service for host data. The API
    is as follows::

        GET  /nodes -- Returns a set of brief metadata about hosts
        GET  /nodes -- Returns a set of detailed metadata about
                              hosts
        HEAD /nodes/<ID> -- Return metadata about an host with id <ID>
        GET  /nodes/<ID> -- Return host data for host with id <ID>
        POST /nodes -- Store host data and return metadata about the
                        newly-stored host
        PUT  /nodes/<ID> -- Update host metadata and/or upload host
                            data for a previously-reserved host
        DELETE /nodes/<ID> -- Delete the host with id <ID>
    """
    support_resource_type = ['baremetal', 'server', 'docker']
    support_discover_mode = ['PXE', 'SSH']

    def __init__(self):
        registry.configure_registry_client()
        self.policy = policy.Enforcer()

    def _enforce(self, req, action, target=None):
        """Authorize an action against our policies"""
        if target is None:
            target = {}
        try:
            self.policy.enforce(req.context, action, target)
        except exception.Forbidden:
            raise HTTPForbidden()

    def _raise_404_if_network_deleted(self, req, network_id):
        network = self.get_network_meta_or_404(req, network_id)
        if network is None or network['deleted']:
            msg = _("Network with identifier %s has been deleted.") % \
                network_id
            LOG.error(msg)
            raise HTTPNotFound(msg)

    def _raise_404_if_cluster_deleted(self, req, cluster_id):
        cluster = self.get_cluster_meta_or_404(req, cluster_id)
        if cluster is None or cluster['deleted']:
            msg = _("Cluster with identifier %s has been deleted.") % \
                cluster_id
            LOG.error(msg)
            raise HTTPNotFound(msg)

    def _raise_404_if_role_deleted(self, req, role_id):
        role = self.get_role_meta_or_404(req, role_id)
        if role is None or role['deleted']:
            msg = _("Cluster with identifier %s has been deleted.") % role_id
            LOG.error(msg)
            raise HTTPNotFound(msg)

    def _get_filters(self, req):
        """
        Return a dictionary of query param filters from the request

        :param req: the Request object coming from the wsgi layer
        :retval a dict of key/value filters
        """
        query_filters = {}
        for param in req.params:
            if param in SUPPORTED_FILTERS:
                query_filters[param] = req.params.get(param)
                if not filters.validate(param, query_filters[param]):
                    raise HTTPBadRequest(_('Bad value passed to filter '
                                           '%(filter)s got %(val)s')
                                         % {'filter': param,
                                            'val': query_filters[param]})
        return query_filters

    def _get_query_params(self, req):
        """
        Extracts necessary query params from request.

        :param req: the WSGI/Webob Request object
        :retval dict of parameters that can be used by registry client
        """
        params = {'filters': self._get_filters(req)}

        for PARAM in SUPPORTED_PARAMS:
            if PARAM in req.params:
                params[PARAM] = req.params.get(PARAM)
        return params

    def validate_ip_format(self, ip_str):
        '''
        netaddr.IPAddress('192.168.1.201') will check ip format
        and raise error for invalid ip format.
        '''
        try:
            return utils.validate_ip_format(ip_str)
        except Exception as e:
            msg = (_("%s invalid ip format! %s") % (ip_str, e))
            LOG.error(msg)
            raise HTTPForbidden(explanation=msg)

    # TODO: 该部分被多个其他服务引用，代码与discover中重复，后期需要优化修改。
    def get_cluster_networks_info(self, req,
                                  cluster_id=None, type=None):
        '''
        get_cluster_networks_info by cluster id
        '''
        params = {}
        if type and cluster_id:
            params['filters'] = {'type': type, 'cluster_id': cluster_id}
        elif type:
            params['filters'] = {'type': type}
        elif cluster_id:
            params['filters'] = {'cluster_id': cluster_id}

        all_networks = db_api.network_get_all(req.context, **params)

        return all_networks

    def _valid_used_networks(self, req, cluster_id, apply_target):
        provider_networks = apply_target.get_used_networks(req, cluster_id)
        tecs_networks = tecs_cmn.get_used_networks(req, cluster_id)
        networks_list = provider_networks + tecs_networks
        networks = []
        for network in networks_list:
            if network not in networks:
                networks.append(network)
        if networks:
            api_cmn.valid_cluster_networks(networks)

    def _is_specified_netplane_in_use(self, context, network_id):
        try:
            assigned_network = \
                registry.get_assigned_networks_data_by_network_id(
                    context, network_id)
        except exception.NotFound as e:
            msg = (_("Failed to find assigned network, %s") %
                   utils.exception_to_str(e))
            LOG.error(msg)
            raise HTTPNotFound(explanation=msg)
        if assigned_network:
            return True
        return False

    def _check_network_in_paas_cluster(self, req, interface_cluster_ids):
        for cluster_id in interface_cluster_ids:
            cluster_info = db_api.cluster_get(req.context, cluster_id)
            if cluster_info.get('type', '') == 'OpenPalette':
                return True
        return False

    def _check_assign_manage_dataplane_network(
            self, assigned_networks, networks_id_detail_dict,
            networks_name_detail_dict):
        dataplane_networks = \
            [assigned_network for assigned_network in assigned_networks if
             assigned_network['network_type'] == 'DATAPLANE']
        if not dataplane_networks:
            msg = 'MANAGE_DATAPLANE network can not be assigned for ' \
                  'interface without DATAPLANE network'
            LOG.error(msg)
            raise HTTPBadRequest(msg)
        dataplane_network = dataplane_networks[0]
        if dataplane_network.get('network_id'):
            network_info = networks_id_detail_dict[dataplane_network[
                'network_id']]
        else:
            network_info = networks_name_detail_dict[dataplane_network[
                'name']]
        if network_info.get('segmentation_type') == 'vxlan':
            msg = 'There is no need for MANAGE_DATAPLNE network when ' \
                  'interfce assigned with DATAPLANE network with ' \
                  'VXLAN segmentation type'
            LOG.error(msg)
            raise HTTPBadRequest(msg)
        manage_dataplane_networks = \
            [assigned_network for assigned_network in
             assigned_networks if assigned_network['network_type'] ==
             'MANAGE_DATAPLANE']
        if len(manage_dataplane_networks) > 1:
            msg = 'There can only be one MANAGE_DATAPLANE network ' \
                  'assigned for one interface'
            LOG.error(msg)
            raise HTTPBadRequest(msg)

    def _check_asged_net(self, req, assigned_networks,
                         bond_type=None, networks=None, interface_name=None):
        LOG.info("assigned_networks %s " % assigned_networks)
        cluster_networks = self.get_cluster_networks_info(req)
        # 需要全集群的平面
        networks_id_detail_dict = {}
        networks_name_detail_dict = {}
        for network in cluster_networks:
            networks_id_detail_dict[network['id']] = network
            networks_name_detail_dict[network['name']] = network
        list_of_assigned_networks = []
        interface_associated_network_ids = [i.get('network_id') for i in
                                            assigned_networks if
                                            i.get('network_id') is not None]
        interface_associated_with_cluster_ids = set(
            [networks_id_detail_dict[i].get('cluster_id') for i in
             interface_associated_network_ids if
             i in networks_id_detail_dict.keys()])
        for assigned_network in assigned_networks:
            LOG.info("assigned_network %s " % assigned_network)
            if 'name' not in assigned_network or not assigned_network['name']:
                msg = "assigned networks '%s' are invalid" % (
                    assigned_networks)
                LOG.error(msg)
                raise HTTPBadRequest(explanation=msg,
                                     request=req,
                                     content_type="text/plain")
            if (assigned_network['network_type'] ==
                    api_cmn.MANAGE_DATAPLANE_NETWORK_TYPE):
                self._check_assign_manage_dataplane_network(
                    assigned_networks, networks_id_detail_dict,
                    networks_name_detail_dict)
            # current, when network has been auto adapt to assign_networks
            # table, network_id is in assigned_network, others no network_id
            # dataplane netplane can't get network_id from horizon
            # other netplanes can get network_id from horizon
            if assigned_network.get('network_id'):
                network_info = networks_id_detail_dict[
                    assigned_network['network_id']]
            else:
                network_info = networks_name_detail_dict[
                    assigned_network['name']]
            if network_info:
                LOG.info("network_info %s " % network_info)
                # ECNO.614009289530: Non-DATAPLANE planes must be allocated to
                # linux bond or bridges starting with br-DY.
                if (network_info['network_type'] not in
                        ['DATAPLANE', api_cmn.MANAGE_DATAPLANE_NETWORK_TYPE]):
                    network_in_paas_cluster = \
                        self._check_network_in_paas_cluster(
                            req, interface_associated_with_cluster_ids)
                    if (bond_type and bond_type != 'linux' and interface_name
                        and not interface_name.startswith("br-DY")
                            and not network_in_paas_cluster):
                        msg = (_("Bond type must be linux for network "
                                 "%s" % assigned_network['name']))
                        LOG.error(msg)
                        raise HTTPBadRequest(explanation=msg)
                cidr_list = []
                for range in network_info.get('ip_ranges', []):
                    if range.get('cidr', ''):
                        cidr_list.append(range['cidr'])
                cidr_list = list(set(cidr_list))
                if cidr_list:
                    flag = False
                    if 'ip' in assigned_network and assigned_network['ip']:
                        assigned_network['ip'] = \
                            self.validate_ip_format(assigned_network['ip'])
                        for subnet_cidr in cidr_list:
                            ip_in_cidr = utils.is_ip_in_cidr(
                                assigned_network['ip'], subnet_cidr)
                            if ip_in_cidr:
                                flag = True
                                break
                        if not flag:
                            msg = (_("The ip '%s' for network '%s'"
                                     " is not in cidr range." %
                                     (assigned_network['ip'],
                                      assigned_network['name'])))
                            LOG.error(msg)
                            raise HTTPBadRequest(explanation=msg)
                else:
                    if network_info['network_type'] != 'DATAPLANE':
                        msg = "error, cidr of network '%s' is empty" % (
                            assigned_network['name'])
                        LOG.error(msg)
                        raise HTTPBadRequest(explanation=msg,
                                             request=req,
                                             content_type="text/plain")
            else:
                msg = "can't find network named '%s' in daisy db" % (
                    assigned_network['name'])
                LOG.error(msg)
                raise HTTPBadRequest(explanation=msg,
                                     request=req,
                                     content_type="text/plain")
            list_of_assigned_networks.append(network_info)
        # ECNO.614009289530: The network port only assigned DATAPLANE plane
        # must be ovs bond.
        assigned_network_type_list = [network['network_type'] for network
                                      in list_of_assigned_networks]
        if len(set(assigned_network_type_list)) == 1 and \
                assigned_network_type_list[0] == 'DATAPLANE':
            tecs_cmn.check_dataplane_bond_type(req, bond_type)
        return list_of_assigned_networks

    def _compare_assigned_networks_of_interface(self, interface1, interface2):
        try:
            for network in interface1:
                if network.get('segmentation_type') in ['vlan']:
                    continue
                for network_compare in interface2:
                    if network_compare.get('segmentation_type') in ['vlan']:
                        continue
                    network_cidr = \
                        utils.which_cidr_used(network['ip_ranges'],
                                              network['ip'])
                    network_compare_cidr = \
                        utils.which_cidr_used(network_compare['ip_ranges'],
                                              network_compare['ip'])
                    if network_cidr and network_compare_cidr \
                            and network_cidr == network_compare_cidr:
                        return network['name'], network_compare['name']
        except Exception as e:
            msg = (_LW("_compare_assigned_networks_of_interface: %s") %
                   utils.exception_to_str(e))
            LOG.error(msg)
            raise HTTPBadRequest(explanation=msg)
        return False, False

    def _compare_assigned_networks_between_interfaces(
            self, interface_num, assigned_networks_of_interfaces):
        for interface_id in range(interface_num):
            for interface_id_compare in range(interface_id + 1, interface_num):
                network1_name, network2_name = self. \
                    _compare_assigned_networks_of_interface(
                        assigned_networks_of_interfaces[interface_id],
                        assigned_networks_of_interfaces[interface_id_compare])
                if network1_name and network2_name:
                    msg = (_('Network %s and network %s with same '
                             'cidr can not be assigned to different '
                             'interfaces.')) % (network1_name, network2_name)
                    LOG.error(msg)
                    raise HTTPBadRequest(explanation=msg)

    def _get_pci_by_script(self, req, host_id):
        dic_pci = {}
        try:
            hardware_info = \
                discovery_hardware.get_hardware_info_for_host(
                    req, host_id, ['rpci'])
            if hardware_info:
                origin_pci = hardware_info.get("rpci", {}).get("pci_info")
                if origin_pci:
                    list_pci = origin_pci.split("\n")
                    for pci in list_pci:
                        if pci:
                            tmp = pci.split()
                            dic_pci[tmp[0]] = pci
        except Exception as e:
            LOG.error("Query host %s pci info failed,detail: %s." %
                      (host_id, utils.exception_to_str(e)))
            raise
        return dic_pci

    def update_max_vf(self, meta_data):
        req, host_meta, result = meta_data
        LOG.info("Begin update PCI and max vf for host %s"
                 % host_meta.get('name'))
        try:
            all_pci = self._update_host_pci(req, host_meta)
            self._update_host_interface_support_max_vf(
                host_meta, all_pci)
        except Exception as e:
            msg = ("%s update max vf failed,detail: %s." %
                   (host_meta.get("name"), utils.exception_to_str(e)))
            LOG.error(msg)
            result.append(msg)

    def _update_host_pci(self, req, host_meta):
        host_id = host_meta.get("id")
        LOG.info("Begin to get PCI driver information for host %s..."
                 % host_meta.get('name'))
        tmp_pci = self._get_pci_by_script(req, host_id)
        values = {}
        all_pci = {}
        if tmp_pci:
            values["pci"] = tmp_pci
            LOG.info("Update PCI driver information for host %s: %s."
                     % (host_meta.get('name'), tmp_pci))
            db_api.host_item_update(req.context, values, host_id)
            all_pci = tmp_pci
        else:
            LOG.info("No pci got for host %s" % host_meta.get('name'))
        return all_pci

    def _update_host_interface_support_max_vf(self, host_meta, all_pci):
        if not all_pci:
            LOG.info("Can't get max vf because of no PCI info for host %s"
                     % host_meta.get('name'))
            return
        host_interfaces = host_meta.get("interfaces", [])
        for interface in host_interfaces:
            if interface.get("type") == "ether":
                pci = interface.get("pci")
                driver, port_num = self._get_driver_by_pci(pci, all_pci)
                interface["support_max_vf"] = 0
                if driver:
                    max_vf = neutron_check.get_nic_vf_max_num(driver, port_num)
                    interface["support_max_vf"] = max_vf
                    interface_id = interface.get("id")
                    if max_vf:
                        values = {"support_max_vf": max_vf}
                        LOG.info(
                            "Update max vf to %s for interface %s of host %s"
                            % (max_vf, interface.get('name'),
                               host_meta.get('name')))
                        db_api.host_interface_item_update(interface_id, values)
                    else:
                        values = {"support_max_vf": -1}  # not support
                        interface["support_max_vf"] = -1
                        LOG.info(
                            "Update max vf to -1 for interface %s of host %s"
                            % (interface.get('name'), host_meta.get('name')))
                        db_api.host_interface_item_update(interface_id, values)
        for interface in host_interfaces:
            if interface.get("type") == "bond":
                slaves = interface.get("slaves")
                slave_support_max_vf = []
                for slave_name in slaves:
                    interface_slave = \
                        host_networks.get_interface_by_name(
                            slave_name, host_interfaces)
                    slave_support_max_vf.append(
                        interface_slave.get("support_max_vf", -1))
                if slave_support_max_vf:
                    support_max_vf = min(slave_support_max_vf)
                    interface["support_max_vf"] = support_max_vf
                    if support_max_vf:
                        interface_id = interface.get("id")
                        values = {"support_max_vf": support_max_vf}
                        LOG.info(
                            "Update max vf to %s for interface %s of host %s"
                            % (support_max_vf, interface.get('name'),
                               host_meta.get('name')))
                        db_api.host_interface_item_update(interface_id, values)

    def _append_host_interface_support_max_vf(self, host_meta):
        if not host_meta.get('interfaces'):
            return
        if not host_meta.get("pci"):
            return
        host_interfaces = list(eval(host_meta['interfaces']))
        host_all_pci = eval(host_meta['pci'])
        for interface in host_interfaces:
            interface["support_max_vf"] = 0
            if interface.get("type") == "ether":
                pci = interface.get("pci")
                driver, port_num = self._get_driver_by_pci(pci, host_all_pci)
                if driver:
                    max_vf = neutron_check.get_nic_vf_max_num(driver, port_num)
                    interface["support_max_vf"] = max_vf
        host_meta["interfaces"] = str(host_interfaces)

    def _check_add_host_interfaces(self, req, host_meta):
        if host_meta.get('interfaces') and eval(host_meta['interfaces']):
            host_meta_interfaces = list(eval(host_meta['interfaces']))
        else:
            msg = "No Interface in host, host_meta is: %s" % host_meta
            self._add_err_2_discover_host(req, host_meta, msg)
            LOG.error(msg)
            raise HTTPBadRequest(msg)

        exist_id, os_status = self._verify_exist_host(req, host_meta)
        if exist_id:
            if os_status != "init":
                msg = 'The host %s os_status is %s, forbidden discover host.' \
                    % (exist_id, os_status)
                LOG.error(msg)
                raise HTTPBadRequest(explanation=msg)
            elif host_meta.get('discover_mode') == 'SSH':
                msg = 'Forbidden modify discover_mode from PXE to SSH in ' \
                      'host %s.' % exist_id
                LOG.error(msg)
                self._add_err_2_discover_host(req, host_meta, msg)
                raise HTTPBadRequest(explanation=msg)
            host_meta['id'] = exist_id
            self.update_host(req, exist_id, host_meta)
            LOG.info("FUN:verify_interface, host:%s is already update." %
                     exist_id)
            return {'host_meta': host_meta}
        if host_meta.get("discover_mode") == "PXE":
            return
        ether_nic_names_list = list()
        bond_nic_names_list = list()
        bond_slaves_lists = list()
        for interface in host_meta_interfaces:
            if "gmac" in interface.get('name', ''):
                continue
            if (interface.get('type', None) != 'bond' and
                    not interface.get('mac', None)):
                msg = _('The ether interface need a non-null mac ')
                self._add_err_2_discover_host(req, host_meta, msg)
                LOG.error(msg)
                raise HTTPBadRequest(explanation=msg,
                                     request=req,
                                     content_type="text/plain")

            if interface.get('name', None):
                if 'type' in interface and interface['type'] == 'bond':
                    bond_nic_names_list.append(interface['name'])
                    if interface.get('slaves', None):
                        if interface.get("bond_type", None) == "linux":
                            bond_slaves_lists.append(interface['slaves'])
                    else:
                        msg = (_("Slaves parameter can not be None "
                                 "when nic type was bond."))
                        self._add_err_2_discover_host(req, host_meta, msg)
                        LOG.error(msg)
                        raise HTTPForbidden(msg)
                else:  # type == ether or interface without type field
                    ether_nic_names_list.append(interface['name'])
            else:
                msg = (_("Nic name can not be None."))
                self._add_err_2_discover_host(req, host_meta, msg)
                LOG.error(msg)
                raise HTTPForbidden(msg)

        # check bond slaves validity
        host_networks_entity = host_networks.HostNetworksEntity(req.context)
        host_networks_entity.check_bond_slaves_validity(
            bond_slaves_lists, ether_nic_names_list, host_meta.get('name'))
        nic_name_list = ether_nic_names_list + bond_nic_names_list
        if len(set(nic_name_list)) != len(nic_name_list):
            msg = (_("Nic name must be unique."))
            self._add_err_2_discover_host(req, host_meta, msg)
            LOG.error(msg)
            raise HTTPForbidden(msg)

    def _check_dvs_huge(self, host_meta, orig_host_meta={}):
        host_interfaces = (host_meta.get('interfaces') or
                           orig_host_meta.get('interfaces'))
        host_name = orig_host_meta.get('name')
        if host_interfaces:
            if not isinstance(host_interfaces, list):
                host_interfaces = eval(host_interfaces)

            has_dvs = utils.get_dvs_interfaces(host_interfaces)
            numa_num = 0
            if orig_host_meta.get('cpu'):
                numa_num = len([c for c in
                                orig_host_meta['cpu'].keys()
                                if "numa_node" in c])
            # dvs/ovs/sri-ov all need check hugepages.
            if host_meta.get('hugepages') or host_meta.get("hugepagesz_2M"):
                total_hugepages = (int(host_meta.get('hugepages', 0)) * 1024
                                   + int(host_meta.get('hugepagesz_2M', 0))
                                   * 2)
                if total_hugepages < 10 * 1024 and has_dvs:
                    msg = _("hugepages should be larger than 10G "
                            " when dvs installed on host %s") % host_name
                    LOG.error(msg)
                    raise HTTPForbidden(explanation=msg)
                if host_meta.get('hugepages', 0) < 4 * numa_num and has_dvs:
                    msg = "1G hugepages should be larger than 4G per numa."
                    LOG.error(msg)
                    raise HTTPForbidden(explanation=msg)
                try:
                    total_mem_kb_str = (orig_host_meta.get("memory", {})
                                        .get("total", "").replace("kB", "")
                                        .strip())
                    total_mem_kb = int(total_mem_kb_str)
                    ctrl_vm_memory_g = int(orig_host_meta.get("memory", {}).
                                           get("ctrl_vm_memory_g", 0))
                except Exception as e:
                    msg = "check available memory failed, skip it:%s" % e
                    LOG.error(msg)
                    return
                if (total_hugepages * 1024 + (
                    RESERVED_MEM_G + ctrl_vm_memory_g) *
                        1024 * 1024) > total_mem_kb:
                    msg = ("hugepage and controllervm memory "
                           "out of total momery!")
                    LOG.error(msg)
                    raise HTTPForbidden(explanation=msg)

    def _add_err_2_discover_host(self, req, host_meta, err_msg):
        discover = self._get_discover_host_by_mac_and_ipmi_addr(
            req, host_meta)
        if discover and discover['status'] != "DISCOVERY_SUCCESSFUL":
            update_info = {'status': 'DISCOVERY_FAILED', 'message': err_msg}
            self.update_progress_to_db(req, update_info, discover)

    def _whether_pc_install_host(self, host_mac):
        if not os.path.exists('/home/os_install/init.json'):
            return False, []
        with open("/home/os_install/init.json", 'r') as load_f:
            pc_install_host = json.load(load_f)
        pc_install_host_bak = pc_install_host
        for host in pc_install_host['host_node']:
            for interface in host['interfaces']:
                if set(interface['mac'].split(',')) & set(host_mac):
                    flag = True
                    pc_install_host_bak['host_node'].remove(host)
                    with open('/home/os_install/init.json',
                              'w') as json_file:
                        json_file.write(json.dumps(pc_install_host_bak))
                    return flag, host['role'].split(',')
        return False, []

    def _update_role_info(self, host_role_list, host_meta, req):
        cluster_id = api_cmn.get_cluster_id(req.context)
        if cluster_id:

            role_list_params = {'limit': '20',
                                'filters': {'cluster_id': cluster_id}}
            role_list = registry.get_roles_detail(
                req.context,
                **role_list_params)
            name_id_map = {}
            for role in role_list:
                name_id_map.update({role['name']: role['id']})
            host_role_id_list = [name_id_map[host_role_name] for
                                 host_role_name in host_role_list]
            host_role_info = {
                'cluster': cluster_id, 'role': host_role_id_list}
            registry.update_host_metadata(req.context,
                                          host_meta['id'],
                                          host_role_info)
        else:
            msg = 'No cluster in daisy! can not update role'
            LOG.warn(msg)

    def _update_os_version(self, req, host_meta):
        """
        if installed by pc nly one os version
        """
        host_id = host_meta['id']
        params = {'filters': {"type": "CGSL"}}
        os_version_list = registry.list_version_metadata(req.context,
                                                         **params)
        if os_version_list:
            os_version_id = os_version_list[0]['id']
            meta = {'host_id': host_id, 'version_id': os_version_id}
            db_api.set_host_version(req.context, **meta)

    def _update_tecs_version(self, req, host_meta):
        """
        if installed by pc only one tecs version
        """
        host_id = host_meta['id']
        params = {'filters': {"type": "tecs"}}
        tecs_version_list = registry.list_version_metadata(req.context,
                                                           **params)
        if tecs_version_list:
            tecs_version_id = tecs_version_list[0]['id']
            meta = {'host_id': host_id, 'version_id': tecs_version_id}
            db_api.set_host_version(req.context, **meta)

    def _init_host_interface_ip_list(self, host_meta):
        interfaces = eval(host_meta.get('interfaces', '[]'))
        for interface in interfaces:
            ip_list = []
            if 'gateway' in interface:
                gateway = interface.pop('gateway') or ''
            else:
                gateway = ''
            for cidr in interface.get('cidr_list', []):
                netmask = daisy_cmn.cidr_to_netmask(cidr)
                ip = utils.get_format_ip(cidr.split("/")[0])
                if gateway and gateway in netaddr.IPNetwork(cidr):
                    ip_list.append({'ip': ip, 'netmask': netmask,
                                    'gateway': gateway})
                else:
                    ip_list.append({'ip': ip, 'netmask': netmask,
                                    'gateway': ''})
            if ip_list:
                interface.pop('cidr_list')
                interface['ip_list'] = ip_list
            # maybe compatible with older versions without cidr_list(maybe pxe
            # and tempest)
            else:
                if interface.get('ip') and interface.get('netmask'):
                    ip_list.append({
                        'ip': interface.pop('ip'),
                        'netmask': interface.pop('netmask'),
                        'gateway': gateway})
                    interface['ip_list'] = ip_list
        if interfaces:
            host_meta['interfaces'] = json.dumps(interfaces)

    def convert_bond_mode(self, host_interfaces):
        linux_bond_mode = daisy_cmn.LINUX_BOND_MODE
        invert_bond_mode = dict((v, k) for k, v in linux_bond_mode.items())
        if not isinstance(host_interfaces, list):
            host_interfaces = eval(host_interfaces)
        for interface in host_interfaces:
            if (interface.get('type') == 'bond' and
                    interface.get('mode') and
                    interface.get('bond_type') == 'linux'):
                if str(interface['mode']) in invert_bond_mode.keys():
                    interface['mode'] = invert_bond_mode[interface['mode']]
        return json.dumps(host_interfaces)

    @utils.mutating
    def add_host(self, req, host_meta):
        """
        Adds a new host to Daisy、only PXE

        :param req: The WSGI/Webob Request object
        :param host_meta: Mapping of metadata about host

        :raises HTTPBadRequest if x-host-name is missing
        """
        # TODO: 需要优化调用方式
        self._enforce(req, 'add_host')
        # if host is update in '_verify_interface_among_hosts', no need add
        # host continue.
        LOG.info("begin to add host,ipmi addr:%s" % host_meta.get('ipmi_addr'))
        discover_host = None
        if host_meta.get('ipmi_addr'):
            discover_host = self.get_discover_host_by_ipmi_addr(
                req, host_meta.get('ipmi_addr'))

        # init host interface ip list
        self._init_host_interface_ip_list(host_meta)
        # if host is found from ssh, don't set pxe interface
        self._set_pxe_interface_for_host(req, host_meta)
        LOG.info(
            "begin _check_add_host_interfaces:%s" % host_meta.get('ipmi_addr'))
        result = self._check_add_host_interfaces(req, host_meta)
        LOG.info(
            "end _check_add_host_interfaces:%s" % host_meta.get('ipmi_addr'))
        if result:
            LOG.info("host already exist, id %s" % result["host_meta"]["id"])
            return result

        if 'resource_type' in host_meta:
            if host_meta['resource_type'] not in self.support_resource_type:
                msg = "resource type is not supported, please use it in %s" % \
                      self.support_resource_type
                self._add_err_2_discover_host(req, host_meta, msg)
                LOG.error(msg)
                raise HTTPBadRequest(explanation=msg,
                                     request=req,
                                     content_type="text/plain")
        else:
            host_meta['resource_type'] = 'baremetal'

        if 'os_status' in host_meta:
            if host_meta['os_status'] not in ['init', 'installing',
                                              'active', 'failed', 'none']:
                msg = "os_status is not valid."
                LOG.error(msg)
                self._add_err_2_discover_host(req, host_meta, msg)
                raise HTTPBadRequest(explanation=msg,
                                     request=req,
                                     content_type="text/plain")

        if host_meta.get("discover_mode") and \
                (host_meta["discover_mode"] not in self.support_discover_mode):
            msg = "discover mode is not supported, please use it in %s" % \
                  self.support_discover_mode
            LOG.error(msg)
            self._add_err_2_discover_host(req, host_meta, msg)
            raise HTTPBadRequest(explanation=msg,
                                 request=req,
                                 content_type="text/plain")

        for ironic_keyword in ['cpu', 'system', 'memory',
                               'pci', 'disks', 'devices', 'fc_port']:
            if host_meta.get(ironic_keyword):
                host_meta[ironic_keyword] = eval(host_meta[ironic_keyword])\
                    if isinstance(host_meta[ironic_keyword], six.string_types)\
                    else host_meta.get(ironic_keyword)
        if not host_meta.get('disks', None):
            msg = "there is no disks in host."
            LOG.error(msg)
            self._add_err_2_discover_host(req, host_meta, msg)
            raise HTTPNotFound(msg)

        if host_meta.get('name') and host_meta['name'].isdigit():
            msg = "The host name specified in total digit."
            self._add_err_2_discover_host(req, host_meta, msg)
            LOG.error(msg)
            raise HTTPBadRequest(msg)
        if discover_host:
            host_meta.update({'ipmi_user': discover_host.get('user'),
                              'ipmi_addr': discover_host.get('ipmi_addr'),
                              'ipmi_passwd': discover_host.get('passwd')})
            if discover_host.get('hostname'):
                host_meta.update({'name': discover_host.get('hostname')})
        return self.update_host_meta_data_to_db(req, host_meta, discover_host)

    def update_host_meta_data_to_db(self, req, host_meta, discover_host):
        try:
            host_id = discover_host.get('host_id', '')
            target_status = {'host': host_id, 'target': 'os',
                             'status': 'init', 'type': 'life_cycle', 'progress': '0'}
            if host_id:
                host_meta = db_api.host_update(req.context, host_id, host_meta)
            else:
                host_meta = db_api.host_add(req.context, host_meta)
                discover_host['host_id'] = host_meta['id']
                target_status['host'] = host_meta['id']
            api_cmn.set_host_target_status([target_status], req.context)
            discover_host['status'] = 'DISCOVERY_SUCCESSFUL'
            db_api.discover_host_update(req.context, discover_host['id'],
                                        discover_host)
            return {'host_meta': host_meta}
        except Exception as e:
            msg = "update host meta to db error."
            self._add_err_2_discover_host(req, host_meta, msg)
            LOG.exception("%s: %s" % (msg, e))
            raise HTTPInternalServerError(msg)

    def get_discover_host_by_ipmi_addr(self, req, ipmi_addr):
        # when add pxe host, host must in DISCOVERING to avoid auto discover
        discover_hosts = db_api.discover_host_get_all(req.context)
        ipmi_addr_list = ipmi_addr.split(',')
        for host in discover_hosts:
            if host.get("status") == "DISCOVERING" and \
                    host.get("discover_mode") in ["PXE", "HWM"] and \
                    host.get("ipmi_addr") in ipmi_addr_list:
                return host
        msg = "host not in discover host list or not PXE DISCOVERING status," \
            " ipmi addr %s" % ipmi_addr
        LOG.warn(msg)
        raise HTTPBadRequest(explanation=msg,
                             request=req,
                             content_type="text/plain")

    def get_ha_vip(self, req, cluster, controller_ha_hosts_detail):
        ha_vip = ''
        if len(controller_ha_hosts_detail) >= 1:
            ha_role = ha_cmn.get_ha_role(req.context, cluster['id'])
            ha_vip = ha_role['vip']
        # if ha_vip:
        #    net = netaddr.IPNetwork(ha_vip)
        #    version = int(net.version)
        #    if version == 6:
        #        ha_vip = '[%s]' % ha_vip
        return ha_vip

    def get_control_ip(self, req):
        all_controller_ips = []
        column = 'id,name,status_list, interfaces, groups_name'
        filters = {'node_type': 'controller_node'}
        ctl_hosts = db_api.column_hosts_get(req.context, column,
                                            filters=filters)
        contrl_node_ip = ""
        for ctl_host in ctl_hosts:
            tecs_status = (ctl_host.get('status_list', {})
                           .get('tecs_config', {}).get('status', ''))
            if tecs_status == 'complete':
                node_ip = daisy_cmn.get_management_ip(ctl_host)
                all_controller_ips.append(node_ip)
                if "default_controller" in ctl_host.get("groups_name", ""):
                    contrl_node_ip = node_ip
        all_controller_ips = ','.join(all_controller_ips)
        return contrl_node_ip, all_controller_ips

    def check_scale_id_for_ctrl_host_deleted(self, req, cluster_name):
        filters = {'name': cluster_name}
        cluster_detail = api_cmn.get_default_cluster_detail(req,
                                                            filters=filters)
        if not cluster_detail:
            msg = "Can't find cluster %s in daisy db." % cluster_name
            LOG.error(msg)
            raise HTTPBadRequest(explanation=msg, request=req)
        cluster_id = cluster_detail['id']
        scale_id = cluster_detail['scale_id']
        if scale_id:
            daisy_cmn.check_scale_id(req, cluster_id, scale_id,
                                     ctrl_host_action='delete')

    def delete_nova_server(self, req, orig_host_meta):
        try:
            nova_client = daisy_cmn.get_nova_client(req)
            client_obj = nova_client['client']
            token_id = nova_client["token_id"]
            endpoint = nova_client["nova_url"]
            msg = "start to delete VM %s" % orig_host_meta["name"]
            LOG.info(msg)
            nova_instance_id = orig_host_meta["nova_instance_id"]
            instance_info = client_obj.get_server(
                token_id, endpoint, nova_instance_id)
            if not instance_info:
                LOG.info('%s not find in nova' % orig_host_meta["name"])
                return
            if instance_info.get('server', {}).get('metadata', {}).get(
                    'forbid_delete', ''):
                LOG.info("remove vm %s metadata forbid_delete"
                         " before delete" % nova_instance_id)
                client_obj.set_server_forbid_delete(
                    token_id, endpoint, nova_instance_id)
            client_obj.delete_server(
                token_id, endpoint, nova_instance_id)
        except Exception as e:
            msg = "%s" % e
            LOG.error(msg)
            raise HTTPBadRequest(explanation=msg)

    def shrink_cluster_info_of_host(
            self, req, host_id, cluster_info):
        try:
            columns = "id,name,cluster,node_type"
            host_target_status = api_cmn.get_host_tecs_config_status(
                req, host_id)
            host_info = db_api.column_hosts_get(
                req.context, columns, [host_id])
            node_types = host_info[0].get('node_type', [])
            host_name = host_info[0].get('name', [])
            if ('controller_node' in node_types and
                    host_target_status == 'complete'):
                self.check_scale_id_for_ctrl_host_deleted(
                    req, cluster_info.get('name'))
            if ('compute_node' in node_types and
                    host_target_status == 'complete'):
                self.run_tecs_scripts_of_compute_node(req, host_id)
                if cluster_info.get('network_scenarios') in ['ovn', 'tep']:
                    cluster_id = cluster_info.get('id')
                    self.delete_tecs_compute_node_ovn(
                        req, host_id, host_name, cluster_id)

            daisy_cmn.delete_target_of_appoint_cluster(
                req, host_id, cluster_info.get('type'))
        except Exception as e:
            msg = "%s" % utils.exception_to_str(e)
            LOG.error(msg)
            raise Exception(msg)

    def shrink_host(self, req, shrink_clusters, orig_host_meta):
        try:
            host_id = orig_host_meta.get('id')
            for shrink_cluster in shrink_clusters:
                LOG.info("shrink cluster %s" % shrink_cluster)
                cluster_info_list = db_api.cluster_get_all(
                    req.context, filters={'name': shrink_cluster})
                if not cluster_info_list:
                    LOG.info(
                        "not find cluster %s in db, continue" % shrink_cluster)
                    continue
                cluster_type = cluster_info_list[0].get('type')
                cluster_id = cluster_info_list[0].get('id')

                cluster_target_map = {
                    'CloveStorage': 'clove',
                    'vSAN': 'vSAN',
                    'swift': 'swift',
                    'backup': 'backup'
                }
                factory = target_factory.TargetFactory()
                obj_target = factory.getTarget(
                    cluster_target_map.get(cluster_type))
                if obj_target:
                    obj_target.shrink_cluster(req, orig_host_meta,
                                              cluster_info_list[0])
                elif cluster_type == 'TECS':
                    self.shrink_cluster_info_of_host(
                        req, host_id, cluster_info_list[0])
                else:
                    msg = 'shrink cluster %s type is %s, no need to clean' \
                          ' cluster info' % (shrink_cluster, cluster_type)
                    LOG.info(msg)

                daisy_cmn.delete_appoint_type_version_of_host(
                    req, host_id, cluster_type)
                daisy_cmn.delete_group_of_appoint_cluster(
                    req, cluster_id, host_id)
                daisy_cmn.delete_node_type_and_remove_from_cluster(
                    req, host_id, cluster_id, cluster_type)
                api_cmn.remove_host_from_taskhosts(req.context,
                                                   cluster_id, host_id)
                api_cmn.sync_specified_host_to_calla(
                    **{"hosts_id": [host_id], "sync_type": "update"})

        except Exception as e:
            msg = "%s" % utils.exception_to_str(e)
            LOG.error(msg)
            raise Exception(msg)

    def analyze_delete_param(self, req, host_id, host_meta, orig_host_meta):
        """
        :return: shrink_clusters, can_delete
        """
        shrink_clusters = []
        can_delete = False

        try:
            os_status = orig_host_meta.get('status_list', {}).\
                get('os', {}).get('status', '')
            if os_status == "installing":
                msg = "host %s is installing os, can not be deleted" \
                      % orig_host_meta.get('name')
                LOG.error(msg)
                raise HTTPBadRequest(explanation=msg)

            is_force_delete = host_meta.get('is_force_delete', 'no')
            host_clusters = [cluster.get('name') for cluster in
                             orig_host_meta.get('cluster', [])]
            shrink_services = list(filter(
                None, host_meta.get('shrink_services', '').split(',')))
            host_can_shrink_clusters = \
                list(set(shrink_services).intersection(set(host_clusters)))
            LOG.info("host_can_shrink_clusters = %s"
                     % host_can_shrink_clusters)

            if is_force_delete == "yes":
                LOG.info('force delete host')
                shrink_clusters = []
                can_delete = True
            elif 'shrink_services' not in host_meta:
                LOG.info('no shrink_services key,'
                         'so shrink all clusters and delete host')
                shrink_clusters = host_clusters
                can_delete = True
            elif not shrink_services and len(host_clusters) == 0:
                LOG.info('Host not in cluster and '
                         'shrink cluster is null,so delete host')
                shrink_clusters = []
                can_delete = True
            elif not shrink_services and len(host_clusters) != 0:
                msg = 'Host is in cluster, Need given shrink servers'
                LOG.info(msg)
                raise Exception(explanation=msg)
            elif len(host_can_shrink_clusters) != len(shrink_services):
                msg = "shrink clusters: %s is invalid, can not be deleted" \
                      % shrink_services
                LOG.error(msg)
                raise Exception(explanation=msg)
            elif len(host_clusters) == len(host_can_shrink_clusters):
                # for host with vm exist on it
                # host can not delete, it will be judged below
                LOG.info('all cluster of host has given, delete host')
                # if os status init , delete it direct
                shrink_clusters = [] \
                    if os_status == 'init' else host_clusters
                can_delete = True
            elif host_can_shrink_clusters:
                LOG.info("not all clusters of host given, shrink host")
                shrink_clusters = host_can_shrink_clusters
                can_delete = False
            else:
                LOG.info("enter else branch, just delete host")
                shrink_clusters = []
                can_delete = True

            if can_delete and is_force_delete != 'yes' and \
                    orig_host_meta.get('tecs_daisy_host') == 1:
                if self.check_vm_on_host(req, host_id):
                    if host_clusters and len(host_clusters) != \
                            len(host_can_shrink_clusters):
                        # shrink all clusters on vm host,
                        # but vm exist on it, so can not delete vm host
                        can_delete = False

                    else:
                        # for host not with any clusters
                        # if mv exist, can not delete from web
                        msg = 'controller vm on host %s, cannot delete' \
                              % orig_host_meta.get('name', '')
                        LOG.info(msg)
                        raise HTTPBadRequest(explanation=msg)
                else:
                    LOG.info('no vm on tecs daisy host, delete it')

        except Exception as e:
            msg = "%s" % utils.exception_to_str(e)
            LOG.error(msg)
            raise Exception(msg)

        return shrink_clusters, can_delete

    def check_vm_on_host(self, req, id):
        """
        :param req:
        :param id: for vm host, before delete should judge controller vm on it
        :return:
        """
        LOG.info('befor delete vm host, judge controller vm or'
                 ' clove manager vm on it ')
        controlerer_vm_ids = daisy_cmn.get_all_controller_vm_host_ids(req)
        if id in controlerer_vm_ids:
            return True
        else:
            return False

    def run_tecs_scripts_of_compute_node(
            self, req, host_id, is_force_delete=''):
        if is_force_delete == "yes":
            delete_type = "replace"
        else:
            delete_type = "shrinkage"
        columns = "id,name,interfaces,root_pwd,root_user"
        host_info = db_api.column_host_get(req.context, host_id, columns)
        mgnt_ip = daisy_cmn.get_management_ip(host_info, False)
        control_ip, all_contrller_ips = self.get_control_ip(req)
        password = utils.aes_decrypt(host_info.get('root_pwd'))
        host_exec_info = {'ip': mgnt_ip,
                          'user': host_info['root_user'],
                          'password': password}
        daisy_cmn.trust_me([host_exec_info])
        cmd = "bash /usr/share/shrinkage-script/setup.sh  %s %s %s %s " \
              "%s %s" % (host_info['name'], mgnt_ip,
                         host_info['root_user'], password,
                         delete_type, all_contrller_ips)
        clush_cmd = "clush -S -N -o -q -t 60 -u 300 -w %s '%s'" % \
                    (control_ip, cmd)
        rc, output = utils.subprocess_stdoutput(clush_cmd)
        if rc != 0:
            LOG.error("%s" % output)
            msg = 'call openstack shrinkage-script failed'
            raise HTTPForbidden(msg)

    # execute on default group controller vms
    def delete_tecs_compute_node_ovn(self, req,
                                     host_id, host_name,
                                     cluster_id=None):

        LOG.info("Begin to delete ovn information about host %s"
                 % host_name)
        reverse_proxy_hosts_id = \
            daisy_cmn.get_hosts_id_by_role(req.context, cluster_id,
                                           role_name='reverse_proxy',
                                           node_type='controller_node')
        trusted_hosts = plug_cmn.get_trusted_ctrl_vms(
            cluster_id, req, reverse_proxy_hosts_id)
        master_ctrl_vm = plug_cmn.get_master_ctrl_vm(
            trusted_hosts, host_id, host_name, 'Delete')
        if not master_ctrl_vm:
            msg = ("Execute on %s,"
                   " Delete ovn information failed about compute host %s" %
                   (trusted_hosts, host_name))
            LOG.error(msg)
            raise HTTPBadRequest(msg)
        else:
            LOG.info("Execute on %s,"
                     " Delete ovn information successfully"
                     " about compute host %s" %
                     (trusted_hosts, host_name))

    @utils.mutating
    def delete_host(self, req, id, host_meta):
        """
        Deletes a host from Daisy.
        :param id:  delete host id
        :param host_meta: {"shrink_servives': 'TECS,CloveStorage,vSAN'}
        """
        try:
            LOG.info(
                'delete_host, host_id = %s host_meta = %s' % (id, host_meta))
            columns = 'status_list,cluster,tecs_daisy_host,node_type,' \
                      'interfaces,root_user,root_pwd,nova_instance_id'
            host_list = db_api.column_hosts_get(req.context, columns,
                                                hosts_id=[id])
            if not host_list:
                msg = 'can not find origin host meta: %s' % id
                LOG.info(msg)
                raise Exception(msg)
            orig_host_meta = host_list[0]
            print_orig_host_meta = {
                'id': orig_host_meta.get('id'),
                'name': orig_host_meta.get('name'),
                'cluster': orig_host_meta.get('cluster'),
                'tecs_daisy_host': orig_host_meta.get('tecs_daisy_host'),
                'node_type': orig_host_meta.get('node_type'),
                'nova_instance_id': orig_host_meta.get('orig_host_meta')
            }
            LOG.info('delete_host, orig_host_meta = %s' % print_orig_host_meta)

            shrink_clusters, can_delete = \
                self.analyze_delete_param(req, id, host_meta, orig_host_meta)

            if shrink_clusters:
                self.shrink_host(req, shrink_clusters, orig_host_meta)
            self._clean_used_ips_for_host(
                req.context, orig_host_meta.get('id'))

            if can_delete:
                self.clean_host_meta(orig_host_meta, req)
        except Exception as e:
            msg = "delete host failed:%s" % utils.exception_to_str(e)
            LOG.error(msg)
            raise HTTPBadRequest(explanation="delete host failed")

        return Response(body='', status=200)

    def _clean_used_ips_for_host(self, context, host_id):
        network_entity = model_network.NetworkEntity(context)
        columns = ['ip_ranges']
        networks = network_entity.get_filtered_networks_info(columns=columns)
        for network in networks:
            if not network['ip_ranges']:
                continue
            used_ips = network['ip_ranges'][0]['used_ips']
            for ip_info in used_ips[:]:
                for ip in ip_info:
                    if ip_info[ip] == host_id:
                        used_ips.remove(ip_info)
            db_api.update_used_ips_to_ip_ranges(
                context, str(used_ips), network['id'])

    def clean_host_meta(self, orig_host_meta, req):
        try:
            host_id = orig_host_meta.get('id')
            local_json_path = os.path.join(
                '/home/tmp/daisy/hosts_network_conf', host_id)
            if os.path.exists(local_json_path):
                shutil.rmtree(local_json_path)
            mgnt_ip = daisy_cmn.get_management_ip(orig_host_meta, False)
            LOG.info(f'clean host {host_id} management ip {mgnt_ip}')
            if orig_host_meta.get('interfaces', None):
                macs = [interface['mac'] for interface
                        in orig_host_meta['interfaces'] if interface['mac']
                        and interface.get('is_deployment')]
                if macs:
                    delete_host_discovery_info = \
                        'sudo pxe_os_install_clean ' + macs[0]
                    LOG.info("excute %s" % delete_host_discovery_info)
                    utils.subprocess_stdoutput(delete_host_discovery_info)

            registry.delete_host_metadata(req.context, host_id)
            LOG.info("Begin to sync host to calla.")
            api_cmn.sync_specified_host_to_calla(**{"hosts_id": [host_id],
                                                    "sync_type": "delete"})
        except exception.NotFound as e:
            msg = ("Failed to find host to delete: %s" %
                   utils.exception_to_str(e))
            LOG.error(msg)
            raise HTTPNotFound(explanation="Failed to find host to delete",
                               request=req,
                               content_type="text/plain")
        except exception.Forbidden as e:
            msg = ("Forbidden to delete host: %s" %
                   utils.exception_to_str(e))
            LOG.error(msg)
            raise HTTPForbidden(explanation="Forbidden to delete host",
                                request=req,
                                content_type="text/plain")
        except Exception as e:
            msg = "delete host failed:%s" % utils.exception_to_str(e)
            LOG.error(msg)
            raise HTTPBadRequest(explanation="delete host failed")

        if orig_host_meta.get('nova_instance_id'):
            try:
                LOG.info('delete vm on %s' % orig_host_meta['name'])
                self.delete_nova_server(req, orig_host_meta)
            except Exception as e:
                msg = "Failed to delete vm %s : %s" \
                      "You can delete it manually. Before deleting,." \
                      "if the vm in the active state has metadata" \
                      " forbid_delete. Please use the command line" \
                      " remove metadata attribute:" \
                      " nova meta %s set forbid_delete=true" \
                      % (orig_host_meta['name'], e,
                         orig_host_meta['nova_instance_id'])
                LOG.error(msg)
                vm_info = {"msg": msg}
                return {"host_meta": vm_info}

    def _host_additional_info(self, req, host_meta):
        host_meta['discover_state'] = host_meta['discover_mode'] + \
            ':DISCOVERY_SUCCESSFUL' if host_meta['discover_mode'] else ''
        if host_meta.get('interfaces'):
            self.__update_iqn(host_meta)
        self.__update_host_status(req, host_meta)
        self.__update_version_list(req, host_meta)
        if host_meta.get('cpu', {}).get('ctrl_vm_cpus'):
            host_meta['ctrl_vm_cpus'] = host_meta['cpu'].get('ctrl_vm_cpus')
            host_meta['ctrl_vm_memory_g'] = host_meta['memory'].get(
                'ctrl_vm_memory_g')
        return {'host_meta': host_meta}

    def __update_iqn(self, host_meta):
        if host_meta.get('node_type') and 'controller_node' in host_meta['node_type']:
            host_ip = daisy_cmn.get_available_ip(host_meta, False)
            unreached_ip = utils.fping_and_get_unreachable_ips([host_ip])
            if unreached_ip:
                LOG.error("Ping hosts %s failed, and can't get host iqn", unreached_ip)
                host_iqn = ''
            else:
                host_iqn = utils.get_controller_host_iqn(host_meta, host_ip)
        else:
            host_min_mac = utils.get_host_min_mac(host_meta['interfaces'])
            host_iqn = daisy_cmn.calc_host_iqn(host_min_mac)
        host_meta['iqn'] = host_iqn

    def __update_host_status(self, req, host_meta):
        host_meta["status_list"] = {}
        target_status_list = api_cmn.get_host_target_status(
            req.context, host_id=host_meta["id"])
        for target_status in target_status_list:
            status = target_status['status'] if target_status.get("status") else ""
            progress = target_status['progress'] if target_status.get("progress") \
                else "0"
            messages = target_status['messages'] if target_status.get("messages") \
                else ""
            host_meta["status_list"].update({
                target_status.get("target"): {
                    "status": status,
                    "progress": progress,
                    "messages": messages,
                    "created_at": target_status.get("created_at", "")
                }
            })

    def __update_version_list(self, req, host_meta):
        host_meta["version_list"] = {}
        target_list = api_cmn.get_targets(req.context)
        for target in target_list:
            target_name = target["name"]
            if target_name in api_cmn.MutilFiletypes:
                cur_vers = api_cmn.get_file_type_cur_version(
                    req.context, host_meta["id"], target_name)
            else:
                cur_ver = api_cmn.get_host_cur_version(
                    req.context, host_meta["id"], target_name)
                cur_vers = {target_name: cur_ver}
            for ver_target, cur_ver in cur_vers.items():
                if not cur_ver.get("version_id"):
                    continue
                host_meta["version_list"].update({
                    ver_target: {
                        "version_id": cur_ver.get("version_id", ""),
                        "version_name": cur_ver.get("version_name", ""),
                        "type": cur_ver.get("type", "")
                    }
                })

    @utils.mutating
    def get_host(self, req, id):
        """
        Returns metadata about an host in the HTTP headers of the
        response object

        :param req: The WSGI/Webob Request object
        :param id: The opaque host identifier

        :raises HTTPNotFound if host metadata is not available to user
        """
        self._enforce(req, 'get_host')
        host_meta = self.get_host_meta_or_404(req, id)
        self._host_additional_info(req, host_meta)
        if host_meta.get('tecs_daisy_host', 0) and not host_meta.get(
                'ctrl_vm_cpus'):
            daisy_cmn.get_nest_ctrl_vm_config(req, host_meta)
        return {'host_meta': host_meta}

    @utils.mutating
    def get_host_column(self, req, id):
        """
        Returns metadata about an host in the HTTP headers of the
        response object

        :param req: The WSGI/Webob Request object
        :param id: The opaque host identifier

        :raises HTTPNotFound if host metadata is not available to user
        """
        self._enforce(req, 'get_host_column')
        column = 'name, node_type, interfaces'
        host_meta = db_api.column_host_get(req.context, id, column)

        return {'host_meta': host_meta}

    def _host_list_additional_info(self, req, host_list):
        for host_meta in host_list:
            host_meta['discover_state'] = host_meta['discover_mode'] + \
                ':DISCOVERY_SUCCESSFUL' if host_meta['discover_mode'] else ''
            if host_meta.get('cpu', {}).get('ctrl_vm_cpus'):
                host_meta['ctrl_vm_cpus'] = host_meta['cpu'].get(
                    'ctrl_vm_cpus')
                host_meta['ctrl_vm_memory_g'] = host_meta['memory'].get(
                    'ctrl_vm_memory_g')
            if host_meta.get('tecs_daisy_host', 0) and not host_meta.get(
                    'ctrl_vm_cpus'):
                daisy_cmn.get_nest_ctrl_vm_config(req, host_meta)
        return host_list

    def update_support_vf(self, req, host_meta):
        self._enforce(req, 'update_support_vf')
        hosts_meta_list = registry.get_hosts_detail(req.context, **host_meta)
        LOG.info("Update port info in task %s" % host_meta.get('task_id'))
        return self.update_interface_driver_and_vf(req, hosts_meta_list)

    def update_interface_driver_and_vf(self, req, hosts_meta_list):
        start_time = time.time()
        hosts_name = [host.get('name') for host in hosts_meta_list]
        LOG.info("Performance Log, update port hardware info for hosts %s,"
                 " start time:%s." % (hosts_name, start_time))
        result = True
        msg = []
        message = ''
        try:
            update_vf_thread_pool = threadpool.DaisyThreadPool(10)
            for host_meta in hosts_meta_list:
                update_vf_thread_pool.add_task(self.update_max_vf,
                                               (req, host_meta, msg))
            update_vf_thread_pool.join_all()
            if msg:
                result = False
                message = ''.join(msg)
            end_time = time.time()
            used_time = end_time - start_time
            LOG.info("Performance Log, update port hardware info, return, "
                     "end time:%s, used time: %s" % (end_time, used_time))
            return {"result": {"status": result, "message": message}}
        except Exception as e:
            msg = "Update port hardware info failed for host %s, " \
                  "failed message: %s" % (
                      hosts_meta_list, utils.exception_to_str(e))
            LOG.error(msg)
            end_time = time.time()
            used_time = end_time - start_time
            LOG.info("Performance Log, update port hardware info, failed, "
                     "end time:%s, used time: %s" % (end_time, used_time))
            raise HTTPBadRequest(explanation=msg, request=req)

    def detail(self, req):
        """
        Returns detailed information for all available nodes

        :param req: The WSGI/Webob Request object
        :retval The response body is a mapping of the following form::

            {'nodes': [
                {'id': <ID>,
                 'name': <NAME>,
                 'description': <DESCRIPTION>,
                 'created_at': <TIMESTAMP>,
                 'updated_at': <TIMESTAMP>,
                 'deleted_at': <TIMESTAMP>|<NONE>,}, ...
            ]}
        """
        self._enforce(req, 'get_hosts')
        params = self._get_query_params(req)
        os_handle = get_os_handle()
        LOG.info(os_handle)
        try:
            nodes = registry.get_hosts_detail(req.context, **params)
            nodes = self._host_list_additional_info(req, nodes)
        except exception.Invalid as e:
            raise HTTPBadRequest(explanation=e.msg, request=req)
        return dict(nodes=nodes)

    def _compute_hugepage_memory(self, hugepages, memory, hugepagesize='1G'):
        hugepage_memory = 0
        if hugepagesize == '2M':
            hugepage_memory = 2 * 1024 * int(hugepages)
        if hugepagesize == '1G':
            hugepage_memory = 1 * 1024 * 1024 * int(hugepages)
        if hugepage_memory > memory:
            msg = "The memory hugepages used is bigger " \
                  "than total memory."
            LOG.error(msg)
            raise HTTPBadRequest(explanation=msg)

    def _update_networks_phyname(self, req, interface, cluster_id):
        phyname_networks = {}
        cluster_networks = registry.get_networks_detail(req)
        # 需要全集群的平面
        for assigned_network in list(interface['assigned_networks']):
            network_info_list = [network for network in cluster_networks
                                 if assigned_network['name'] ==
                                 network['name']]
            if network_info_list and network_info_list[0]:
                network_info = network_info_list[0]
                phyname_networks[network_info['id']] = \
                    [network_info['name'], interface['name']]
            else:
                msg = "can't find network named '%s' in cluster '%s'" % (
                    assigned_network['name'], cluster_id)
                LOG.error(msg)
                raise HTTPBadRequest(explanation=msg,
                                     request=req,
                                     content_type="text/plain")

        # by cluster id and network_name search interface table
        registry.update_phyname_of_network(req.context, phyname_networks)

    def _verify_interface_in_same_host(self, interfaces, id=None):
        """
        Verify interface in the input host.
        :param interface: host interface info
        :return:
        """
        # verify interface among the input host
        interfaces = eval(interfaces)
        same_mac_list = [interface1['name']
                         for interface1 in interfaces for interface2 in
                         interfaces
                         if interface1.get('name', None) and
                         interface1.get('mac', None) and
                         interface2.get('name', None) and
                         interface2.get('mac', None) and
                         interface1.get('type', None) and
                         interface2.get('type', None) and
                         interface1['name'] != interface2['name'] and
                         interface1['mac'] == interface2['mac'] and
                         interface1['type'] != "bond" and
                         interface2['type'] != "bond"]
        # Notice:If interface with same 'mac' is illegal,
        # we need delete code #1,and raise exception in 'if' block.
        # This code block is just verify for early warning.
        if same_mac_list:
            msg = "%s%s" % ("" if not id else "Host id:%s." % id,
                            "The nic name of interface [%s] with same mac,"
                            "please check!" %
                            ",".join(same_mac_list))
            LOG.warn(msg)

    def _verify_exist_host(self, req, host_meta):
        column = "id,name,mark_replace,os_status,status_list"
        filters = {"dmi_uuid": host_meta.get("dmi_uuid")}
        hosts = db_api.column_hosts_get(
            req.context, column, filters=filters)
        LOG.info("got hosts %s with dmi_uuid %s" %
                 ([h["id"] for h in hosts], host_meta.get("dmi_uuid")))
        for host in hosts:
            if host.get("mark_replace") == 1:
                LOG.info("skip host %s mark replace 1" % host["id"])
                continue
            os_status = host.get('status_list', {}). \
                get('os', {}).get('status', '')
            if not os_status:
                os_status = host.get('os_status')
            return host["id"], os_status
        return None, None

    def _get_swap_lv_size_m(self, memory_size_m):
        if memory_size_m <= 4096:
            swap_lv_size_m = 4096
        elif memory_size_m <= 16384:
            swap_lv_size_m = 8192
        elif memory_size_m <= 65536:
            swap_lv_size_m = 32768
        else:
            swap_lv_size_m = 65536
        return swap_lv_size_m

    def _ready_to_discover_host(self, req, host_meta, orig_host_meta):
        if orig_host_meta.get('interfaces', None):
            macs = [interface['mac'] for interface
                    in orig_host_meta['interfaces'] if interface['mac']]
            for mac in macs:
                delete_host_discovery_info = 'sudo pxe_os_install_clean ' + mac
                kwargs = {
                    'shell': True,
                    'stdout': subprocess.DEVNULL,
                    'stderr': subprocess.STDOUT
                }
                subprocess.call(delete_host_discovery_info, **kwargs)
        if 'messages' not in host_meta:
            host_meta['messages'] = ''

    def _set_pxe_interface_for_host(self, req, host_meta):
        all_networks = self.get_cluster_networks_info(req, type='system')
        template_deploy_network = [network for network in all_networks
                                   if network['type'] == 'system' and
                                   network['name'] == 'DEPLOYMENT']
        if not template_deploy_network:
            msg = "error, can't find deployment network of system"
            self._add_err_2_discover_host(req, host_meta, msg)
            LOG.error(msg)
            raise HTTPNotFound(msg)

        dhcp_cidr = [ip_range.get('cidr', None) for ip_range in
                     template_deploy_network[0]['ip_ranges']]
        dhcp_ip_ranges = template_deploy_network[0]['ip_ranges']

        deployment_interface_count = 0
        host_meta['interfaces'] = eval(host_meta['interfaces'])
        for interface in host_meta['interfaces']:
            for ip_item in interface.get('ip_list', []):
                ip_in_cidr = utils.is_ip_in_cidr_list(ip_item['ip'],
                                                      dhcp_cidr)
                if dhcp_ip_ranges:
                    ip_in_ranges = utils.is_ip_in_ranges(ip_item['ip'],
                                                         dhcp_ip_ranges)
                else:
                    ip_in_ranges = True
                if ip_in_cidr and ip_in_ranges:
                    interface['is_deployment'] = 1
                    deployment_interface_count += 1

        if deployment_interface_count != 1:
            if deployment_interface_count == 0:
                msg = "error, can't find dhcp ip"
            if deployment_interface_count > 1:
                msg = "error, find more than one dhcp ip"
            self._add_err_2_discover_host(req, host_meta, msg)
            LOG.error(msg)
            raise HTTPBadRequest(explanation=msg)
        host_meta['interfaces'] = six.text_type(host_meta['interfaces'])

    def _check_host_name(self, req, host_id, host_meta):
        _name_regex = '^[a-zA-Z][a-zA-Z0-9-]{3,62}$'
        if not re.match(_name_regex, host_meta["name"]):
            msg = _(
                "Forbidden to update name of %s "
                "Name must begin with letters,and consist of numbers,"
                "letters or strikethrough. "
                "The length of name is 4 to 63.") % host_meta['name']
            LOG.error(msg)
            raise HTTPForbidden(explanation=msg)
        # host name is already existed?
        hosts = registry.get_hosts_detail(req.context)
        for host in hosts:
            if (host.get("name", "") == host_meta["name"] and host.get(
                    'mark_replace') != 1 and host.get("id", "") != host_id):
                msg = _("host name %s already exists.") % host_meta["name"]
                LOG.error(msg)
                raise HTTPForbidden(explanation=msg)

    def _verify_task_status(self, req, host_id, target_name):
        target = None
        target = db_api.target_get(req.context, name=target_name)
        if target:
            target_id = target[0]['id']
            task_status = \
                api_cmn.get_host_target_status(req.context,
                                               host_id=host_id,
                                               target_id=target_id)
            status = task_status[0].get('status',
                                        '') if task_status else 'init'
            if status != 'init':
                msg = "host name can only be changed before %s." % target_name
                LOG.error(msg)
                raise HTTPForbidden(explanation=msg)

    def _verify_host_name(self, req, host_id, orig_host_meta, host_meta):
        if not host_meta.get("name", None) or \
                (host_meta.get("name", None) == orig_host_meta.get("name",
                                                                   None)):
            return

        if orig_host_meta.get('os_status', "") == 'active':
            self._verify_task_status(req, host_id, 'tecs_config')
            self._verify_task_status(req, host_id, 'ConfigCloveStorageServer')
            self._verify_task_status(req, host_id, 'ConfigCloveStorageManager')

            self._check_host_name(req, host_id, host_meta)

            try:
                # mgnt_ip = daisy_cmn.get_management_ip(orig_host_meta)
                host_ip = daisy_cmn.get_available_ip(orig_host_meta)
            except Exception:
                LOG.error('Get Management IP error for host %s'
                          % orig_host_meta['name'])
                return
            host_info = {'ip': host_ip,
                         'user': orig_host_meta.get('root_user', 'tecs'),
                         'password': api_cmn.get_host_password(orig_host_meta)
                         }
            daisy_cmn.trust_me([host_info])

            try:
                hostname_cmd = \
                    ("clush -S -w %s sudo hostnamectl --static "
                     "set-hostname %s" % (host_ip, host_meta["name"]))
                utils.subprocess_check_output(hostname_cmd)
            except subprocess.CalledProcessError:
                msg = "modify host name of %s failed." % host_ip
                LOG.error(msg)
                raise HTTPBadRequest(explanation=msg, request=req)
            else:
                self._update_host_name_dns(req, host_id, host_meta["name"])
        else:
            self._check_host_name(req, host_id, host_meta)

    def _update_host_name_dns(self, req, host_id, host_name):
        try:
            # make sure dns at this host has already been activated.
            dns_status = api_cmn.get_host_target_status(req.context,
                                                        host_id=host_id,
                                                        target='dns_server')
            if dns_status and dns_status[0].get('status', '') == 'complete':
                config_meta = {'hosts_id': [host_id], 'host_name': host_name}
                driver_obj = driver.load_deployment_driver('tecs')
                driver_obj.update_dns_host_name(req, config_meta)
        except Exception as e:
            msg = "Update new host name to dns failed: %s. " \
                  "Please update manually" % utils.exception_to_str(e)
            LOG.error(msg)

    def _interface_has_vf(self, interface):
        if interface and isinstance(interface, dict):
            if interface.get('is_support_vf'):
                return True
        return False

    def _check_vswitch_type(self, req, interface, interfaces):
        vswitch_type = interface.get('vswitch_type')
        if vswitch_type:
            if vswitch_type not in ML2_TYPE:
                msg = "vswitch_type (%s) is not supported" \
                      % vswitch_type
                LOG.error(msg)
                raise HTTPBadRequest(explanation=msg, request=req,
                                     content_type="text/plain")

            if vswitch_type in NEED_VF_TYPE:
                if "bond" == interface.get('type'):
                    slave_names = interface.get('slaves')
                    if slave_names:
                        for slave_name in slave_names:
                            interface_slave = \
                                host_networks.get_interface_by_name(
                                    slave_name, interfaces)
                            if not self._interface_has_vf(interface_slave):
                                msg = "vswitch_type (%s) is " \
                                      "not supported because slave %s" \
                                      " of %s does not support VF" % \
                                      (vswitch_type,
                                       slave_name,
                                       interface['name'])
                                LOG.error(msg)
                                raise HTTPBadRequest(
                                    explanation=msg,
                                    request=req,
                                    content_type="text/plain")
                else:
                    if not self._interface_has_vf(interface):
                        msg = "vswitch_type (%s) is not supported " \
                              "because interface %s does not support VF" % \
                              (vswitch_type, interface['name'])
                        LOG.error(msg)
                        raise HTTPBadRequest(explanation=msg, request=req,
                                             content_type="text/plain")

    # get tecs cluster id
    def _get_cluster_id(self, req, host_meta):
        cluster_id = host_meta.get('cluster')
        if not cluster_id:
            clusters = registry.get_clusters_detail(req.context)
            orig_cluster_id = None
            for cluster in clusters:
                if cluster['type'] == 'TECS' or not cluster['type']:
                    orig_cluster_id = cluster['id']
                    break
            cluster_id = orig_cluster_id
        return cluster_id

    def _check_sbfd_server_configuretion_from_calla(self, host_id):
        try:
            request_params = {
                'config_items': 'SBFD configure', 'target_id': host_id}
            url = "/v1/configs/get_configs_without_target"
            configurations = api_cmn.do_calla_post_request(request_params, url)
            LOG.info(
                'SBFD server Configuration Info: %s' % configurations)
            sbfd_server_configs = configurations.get('config', [])
            if not sbfd_server_configs:
                return False
            if sbfd_server_configs[0].get('params', {}).get('enable'):
                return True
            else:
                return False
        except Exception as e:
            msg = 'Get modified configuration info failed: %s' % \
                  utils.exception_to_str(e)
            LOG.error(msg)
            raise HTTPForbidden(msg)

    def _check_delete_manage_dataplane_network(
            self, req, host_id, host_meta_interfaces, orig_host_interfaces):
        apply_network_host_status = api_cmn.get_host_target_status(
            req.context, host_id=host_id, target="config_apply_network")
        if (apply_network_host_status and
                apply_network_host_status[0]['status'] != 'complete'):
            return
        delete_manage_dataplane_flag = False
        for host_interface in host_meta_interfaces:
            deleted_networks = []
            assigned_networks_dict = {
                assigned_network['name']: assigned_network for
                assigned_network in host_interface.get(
                    'assigned_networks', [])}
            for orig_host_interface in orig_host_interfaces:
                if orig_host_interface['name'] != host_interface['name']:
                    continue
                orig_assigned_networks = orig_host_interface.get(
                    'assigned_networks', [])
                for orig_assigned_network in orig_assigned_networks:
                    if orig_assigned_network['name'] not \
                            in assigned_networks_dict:
                        deleted_networks.append(orig_assigned_network)
            delete_manage_dataplane_networks = \
                [network for network in deleted_networks if
                 network['network_type'] == 'MANAGE_DATAPLANE']
            if delete_manage_dataplane_networks:
                delete_manage_dataplane_flag = True
                break
        if (delete_manage_dataplane_flag and
                self._check_sbfd_server_configuretion_from_calla(host_id)):
            msg = 'SBFD server is enabled, can not delete ' \
                  'MANAGE_DATAPLANE network for host. ' \
                  'Please stop SBFD server first.'
            LOG.error(msg)
            raise HTTPBadRequest(msg)

    def _check_interface_on_update_host(self, req, host_meta, orig_host_meta):
        # ECNO.614008543248, change reason: the host_meta may not have
        # id, so we should get its name or id or empty string for messages.
        host_identify = host_meta.get('name') or host_meta.get('id') or ''
        interfaces_db = orig_host_meta.get('interfaces', None) or []
        orig_interfaces_name = [interface['name'] for interface
                                in interfaces_db]
        orig_mac_list = []
        LOG.info("Check interface for host %s" % orig_host_meta.get('name'))
        if not isinstance(host_meta['interfaces'], list):
            host_meta_interfaces = ast.literal_eval(host_meta['interfaces'])
        else:
            host_meta_interfaces = host_meta['interfaces']
        self._check_delete_manage_dataplane_network(
            req, orig_host_meta['id'], host_meta_interfaces, interfaces_db)
        host_networks_entity = host_networks.HostNetworksEntity(req.context)
        if host_networks_entity._update_host_bond_interface_support_max_vf(
                host_meta_interfaces):
            host_meta['interfaces'] = host_meta_interfaces
        ether_nic_names_list = list()
        bond_nic_names_list = list()
        bond_slaves_lists = list()
        interface_num = 0
        assigned_networks_of_interfaces = []

        for interface_param in host_meta_interfaces:
            if orig_host_meta.get('discover_mode', None) != 'SSH' and \
                    not interface_param.get('pci', None) and \
                    interface_param.get('type', None) == 'ether':
                msg = "The Interface need a non-null pci"
                LOG.error(msg)
                raise HTTPBadRequest(explanation=msg,
                                     request=req,
                                     content_type="text/plain")
            # check bond in pairs
            if interface_param.get('name', None):
                if 'type' in interface_param and \
                        interface_param['type'] == 'bond':
                    if interface_param['name'] not in orig_interfaces_name:
                        utils.bond_name_check(
                            host_identify,
                            interface_param["name"],
                            interface_param.get("bond_type"))
                    bond_nic_names_list.append(interface_param['name'])
                    if interface_param.get('slaves', None):
                        if interface_param.get("bond_type", None) == "linux":
                            bond_slaves_lists.append(interface_param['slaves'])
                    else:
                        msg = (
                            _("Slaves parameter can not be "
                              "None when nic type was bond for host %s."
                              % host_identify))
                        LOG.error(msg)
                        raise HTTPForbidden(msg)
                else:  # type == ether or interface without type field
                    ether_nic_names_list.append(interface_param['name'])
            else:
                msg = (
                    _("Nic name can not be None for host %s" % host_identify))
                LOG.error(msg)
                raise HTTPForbidden(msg)

            # set is_deployment status
            if 'is_deployment' in interface_param:
                if interface_param['is_deployment'] == "True" or \
                        interface_param[
                            'is_deployment']:
                    interface_param['is_deployment'] = 1
                else:
                    interface_param['is_deployment'] = 0

            # check assigned networks
            if (interface_param.get('assigned_networks') and
                    interface_param['assigned_networks'] != ['']):
                LOG.info("host_id:%s" % host_meta.get('id'))
                self.is_net_on_ptp_bridge(
                    req, orig_host_meta['id'], interface_param['name'])
                if interface_param.get('type', None) == "bond":
                    bond_type = interface_param.get("bond_type", None)
                    if host_meta.get('networks', None):
                        networks = host_meta.get('networks')
                        assigned_networks_of_interface = \
                            self._check_asged_net(
                                req, interface_param['assigned_networks'],
                                bond_type, networks=networks,
                                interface_name=interface_param.get('name', ''))
                    else:
                        assigned_networks_of_interface = \
                            self._check_asged_net(
                                req,
                                interface_param['assigned_networks'],
                                bond_type,
                                interface_name=interface_param.get('name', ''))
                elif host_meta.get('networks', None):
                    networks = host_meta.get('networks')
                    assigned_networks_of_interface = \
                        self._check_asged_net(
                            req,
                            interface_param['assigned_networks'],
                            networks=networks)
                    for assigned_network in assigned_networks_of_interface:
                        for network in interface_param['assigned_networks']:
                            if assigned_network['name'] == network['name']:
                                assigned_network['ip'] = network.get('ip')
                else:
                    assigned_networks_of_interface = \
                        self._check_asged_net(
                            req,
                            interface_param['assigned_networks'])
                assigned_networks_of_interfaces. \
                    append(assigned_networks_of_interface)
            else:
                assigned_networks_of_interfaces.append([])
            interface_num += 1
        orig_mac_list = [interface_db['mac'] for interface_db in
                         interfaces_db if interface_db['mac']]

        self._compare_assigned_networks_between_interfaces(
            interface_num, assigned_networks_of_interfaces)

        # check bond slaves validity
        host_networks_entity = host_networks.HostNetworksEntity(req.context)
        host_networks_entity.check_bond_slaves_validity(
            bond_slaves_lists, ether_nic_names_list, host_meta.get('name'))
        nic_name_list = ether_nic_names_list + bond_nic_names_list
        if len(set(nic_name_list)) != len(nic_name_list):
            msg = (_("Nic name must be unique for host %s. " %
                     host_identify))
            LOG.error(msg)
            raise HTTPForbidden(msg)

        return orig_mac_list

    def is_net_on_ptp_bridge(self, req, host_id, br_name):
        if 'br-' not in br_name:
            return
        # 这个is_vf是指把vf也加进列表，而不是只过滤出vf口
        filters = {'host_id': host_id, 'is_vf': True}
        host_nics = db_api.host_interfaces_get_all(
            req.context, filters=filters)
        nic_name_dict = {nic['name']: nic for nic in host_nics}
        br_info = nic_name_dict[br_name]
        for slave in br_info['slaves']:
            slave_info = nic_name_dict[slave]
            if slave_info['is_vf']:
                msg = 'Can not mapping network on bridge %s,' \
                      ' when PTP is enabled' % br_name
                LOG.error(msg)
                raise HTTPForbidden(msg)

    def check_input_hugepage_isolcpus(
            self, req, id, host_meta, orig_host_meta):
        '''
        hugepages/hugepagesize/isolcpus in host_meta
        such as host_meta['isolcpus']
        return host_meta include right value of hugepages/hugepagesize/isolcpus
        '''
        if host_meta.get('isolcpus', None) or host_meta.get(
                'hugepages', None) or host_meta.get('hugepagesize', None):
            # Only TECS installed successfully, can update follow items
            if host_meta.get('isolcpus', None):
                isolcpus = host_meta['isolcpus']
            elif orig_host_meta.get('isolcpus', None):
                isolcpus = orig_host_meta['isolcpus']
            else:
                host_meta['isolcpus'] = None
                isolcpus = host_meta['isolcpus']
            if not orig_host_meta.get('cpu', None):
                msg = "there is no cpu in %s" % orig_host_meta['id']
                LOG.error(msg)
                raise HTTPNotFound(msg)
            cpu_num = orig_host_meta['cpu']['total']
            if isolcpus:
                isolcpus_lists = [value.split('-')
                                  for value in isolcpus.split(',')]
                isolcpus_list = []
                for value in isolcpus_lists:
                    isolcpus_list = isolcpus_list + value
                for value in isolcpus_list:
                    if int(value) < 0 or int(value) > cpu_num - 1:
                        msg = "isolcpus number must be lager than 0 and " \
                              "less than %d" % (
                                  cpu_num - 1)
                        LOG.error(msg)
                        raise HTTPForbidden(explanation=msg,
                                            request=req,
                                            content_type="text/plain")

            if 'hugepages' in host_meta:
                if not orig_host_meta.get('memory', {}).get('total', None):
                    msg = "The host %s has no memory" % id
                    LOG.error(msg)
                    raise HTTPNotFound(explanation=msg)
                memory = orig_host_meta.get('memory', {}).get('total', None)
                if host_meta['hugepages'] is None:
                    host_meta['hugepages'] = 0
                if int(host_meta['hugepages']) < 0:
                    msg = "The parameter hugepages must be zero or " \
                          "positive integer."
                    LOG.error(msg)
                    raise HTTPBadRequest(explanation=msg)

                hugepagesize = host_meta.get('hugepagesize',
                                             orig_host_meta.get('hugepagesize',
                                                                '1G'))
                host_memory = int(memory.strip().split(' ')[0])
                self._compute_hugepage_memory(host_meta['hugepages'],
                                              host_memory,
                                              hugepagesize)

            if 'hugepagesize' in host_meta:
                if not orig_host_meta.get('memory', {}).get('total', None):
                    msg = "The host %s has no memory" % id
                    LOG.error(msg)
                    raise HTTPNotFound(explanation=msg)
                memory = orig_host_meta.get('memory', {}).get('total', None)
                if host_meta['hugepagesize'] is None:
                    host_meta['hugepagesize'] = '1G'
                else:
                    host_meta['hugepagesize'].upper()
                    if host_meta['hugepagesize'] not in SUPPORT_HOST_PAGE_SIZE:
                        msg = "The value of parameter hugepagesize " \
                              "is not supported."
                        LOG.error(msg)
                        raise HTTPBadRequest(explanation=msg)
                if host_meta['hugepagesize'] == '2M' and \
                        int(host_meta['hugepagesize'][
                            0]) * 1024 > \
                        int(memory.strip().split(' ')[0]):
                    msg = "The host %s forbid to use hugepage because it's " \
                          "memory is too small" % id
                    LOG.error(msg)
                    raise HTTPForbidden(explanation=msg)
                if host_meta['hugepagesize'] == '1G' and \
                    int(host_meta['hugepagesize'][
                        0]) * 1024 * 1024 > \
                        int(memory.strip().split(' ')[0]):
                    msg = "The hugepagesize is too big, you can choose 2M " \
                          "for a try."
                    LOG.error(msg)
                    raise HTTPBadRequest(explanation=msg)
                hugepages = host_meta.get('hugepages',
                                          orig_host_meta.get('hugepages', 0))
                host_memory = int(memory.strip().split(' ')[0])
                self._compute_hugepage_memory(hugepages,
                                              host_memory,
                                              host_meta['hugepagesize'])
        else:
            # TECS satate was not active, can not update follow items
            if 'isolcpus' in host_meta:
                host_meta['isolcpus'] = orig_host_meta.get('isolcpus', None)
            if 'hugepages' in host_meta:
                host_meta['hugepages'] = orig_host_meta.get('hugepages', None)
            if 'hugepagesize' in host_meta:
                host_meta['hugepagesize'] = \
                    orig_host_meta.get('hugepagesize', None)
        return host_meta

    def _get_driver_by_pci(self, pci, all_pci):
        """
        pci: u'0000:03:10.0'
        all_pci : {u'0000:03:10.0': u'0000:03:10.0 Ethernetcontroller:
                   IntelCorporation82599VirtualFunction(rev01)',
                   u'0000:03:14.0': u'0000:03:14.0 Ethernetcontroller:
                   IntelCorporation82599VirtualFunction(rev01)'}
        """
        key_pci = pci.strip()
        driver = all_pci.get(key_pci)
        if not driver:
            return None, None
        port_pci_tmp = key_pci.split('.')[0]
        port_pci = port_pci_tmp.split(':', 1)[1]
        port_num = len([d for d in all_pci.values() if port_pci in d])
        return driver, port_num

    def _check_vf_num_range(self, req, check_json):
        result = neutron_check.vf_num_check(check_json)
        if not result.get("status"):
            msg = result.get("message")
            LOG.error(msg)
            raise HTTPBadRequest(explanation=msg, request=req)

    def copy_script_to_host(self, req, ip, user, pwd, json_file):
        ssh_info = {"ip": ip, "user": user, "root_pwd": pwd}
        script_py = "/var/lib/daisy/tecs/neutron/agent/vf_num.py"
        remote_dir = "/home/daisy/"
        files = [{'file': script_py, 'remote_dir': remote_dir},
                 {'file': json_file, 'remote_dir': remote_dir}]
        commands = ["sudo chmod +x /home/daisy/vf_num.py"]
        try:
            # trust me will be done in copy function
            clush.copy_file_and_run_cmd(ssh_info, files, commands)
        except Exception:
            msg = "Copy '%s' to host %s failed." % (script_py, ssh_info['ip'])
            LOG.error(msg)
            raise HTTPBadRequest(explanation=msg, request=req)

    def _apply_vf_num(self, req, mngt_ip, user, pwd, json_file, host_name):
        self.copy_script_to_host(req, mngt_ip, user, pwd, json_file)
        execute_script = "clush -S -u 180 -t 60 -w %s python /home/daisy/" \
                         "vf_num.py " \
                         "/home/daisy/%s.json" % (mngt_ip, host_name)
        kwargs = {
            'shell': True,
            'stdout': subprocess.PIPE,
            'stderr': subprocess.PIPE,
            'universal_newlines': True
        }
        process = subprocess.Popen(execute_script, **kwargs)
        (stdoutput, erroutput) = process.communicate()
        ret = process.returncode
        if ret:
            LOG.error(erroutput)
            if ret == 255:
                ip_version = utils.get_ip_version(mngt_ip)
                if ip_version == "IPv4":
                    check_ping = "fping %s" % mngt_ip
                elif ip_version == "IPv6":
                    check_ping = "fping6 %s" % mngt_ip
                    if six.PY3:
                        check_ping = "fping -6 %s" % mngt_ip
                times = 0
                while True:
                    kwargs = {
                        'shell': True,
                        'stdout': subprocess.PIPE,
                        'stderr': subprocess.PIPE,
                        'universal_newlines': True
                    }
                    obj = subprocess.Popen(check_ping, **kwargs)
                    (stdoutput, erroutput) = obj.communicate()
                    ret = obj.returncode
                    times += 1
                    if ret:
                        # set 5 min to check ping
                        if times > 45:
                            msg = "Validate vf number ping %s failed " \
                                  "max times:%d." % (mngt_ip, times)
                            LOG.error(erroutput)
                            LOG.error(msg)
                            raise HTTPBadRequest(explanation=msg, request=req)
                        LOG.info("Validate vf number ping check "
                                 "times %d failed:%s" % (times, stdoutput))
                        time.sleep(2)
                        continue
                    break
                # if need check result ?
                return
            msg = "Validate vf number failed on %s." % host_name
            LOG.error(msg)
            raise HTTPBadRequest(explanation=msg, request=req)

    def _write_json(self, cluster_id, host_name, conf_json):
        conf_path = "/var/lib/daisy/tecs/%s/sriov/" % cluster_id
        if not os.path.exists(conf_path):
            os.makedirs(conf_path)
        conf_json_file = conf_path + "%s.json" % host_name
        with open(conf_json_file, "w+") as fp:
            json.dump(conf_json, fp)
        return conf_json_file

    def _check_vswitch_interface_is_change(self, new_inter_faces,
                                           old_interfaces):
        for new_interface in new_inter_faces:
            vswitch = new_interface.get("vswitch_type")
            vf_num = new_interface.get("vf_num")
            if vswitch and "sriov" in vswitch:
                name = new_interface.get("name")
                old_interface = host_networks.get_interface_by_name(
                    name, old_interfaces)
                if not old_interface:
                    return True
                old_vswitch = old_interface.get("vswitch_type")
                if vswitch != old_vswitch:
                    return True
                old_vf_num = old_interface.get("vf_num")
                vf_num = int(vf_num) if vf_num else 0
                if vf_num == 0:
                    return True
                if vf_num != old_vf_num:
                    return True
        return False

    def _validate_interface_vf_num(self, req, host_meta, orig_host_meta,
                                   host_os_status):
        if "interfaces" in host_meta:
            cluster_id = host_meta.get('cluster')
            mngt_ip = ""
            config_vf_num_interface_with_bond = []
            if not isinstance(host_meta['interfaces'], list):
                update_interfaces = ast.literal_eval(
                    host_meta['interfaces']) or []
            else:
                update_interfaces = host_meta['interfaces'] or []
            orig_interfaces = orig_host_meta.get("interfaces")
            if not self._check_vswitch_interface_is_change(
                    update_interfaces, orig_interfaces):
                return
            for update_interface in update_interfaces:
                vswitch = update_interface.get("vswitch_type")
                if vswitch and "sriov" in vswitch:
                    config_vf_num_interface_with_bond.append(update_interface)

            config_vf_num_interface = []
            for temp_interface in config_vf_num_interface_with_bond:
                if not temp_interface.get("vf_num"):
                    continue
                if temp_interface.get("type") == "bond":
                    slaves = temp_interface.get("slaves")
                    vf_num = temp_interface.get("vf_num")
                    if slaves:
                        for slave_name in slaves:
                            interface_slave = \
                                host_networks.get_interface_by_name(
                                    slave_name, update_interfaces)
                            interface_slave["vf_num"] = vf_num
                            config_vf_num_interface.append(interface_slave)
                else:
                    config_vf_num_interface.append(temp_interface)

            if config_vf_num_interface:
                # get management ip
                for temp_inter in orig_interfaces:
                    assigned_nets = temp_inter.get("assigned_networks")
                    for net in assigned_nets:
                        if net.get("name") == "MANAGEMENT":
                            mngt_ip = net.get("ip")
                            break
                    if mngt_ip:
                        break
                # update bond mode slave interface vf num
                host_meta["interfaces"] = update_interfaces
                vf_num_change_interfaces = {}
                for temp_interface in config_vf_num_interface:
                    vf_num = temp_interface.get("vf_num", 0)
                    interface_name = temp_interface.get("name")
                    pci = temp_interface.get("pci")
                    all_pci = orig_host_meta.get("pci")
                    driver_info, port_num = \
                        self._get_driver_by_pci(pci, all_pci)
                    vf_num_change_interfaces[interface_name] = \
                        {"driver_info": driver_info,
                         "pci": pci.replace(" ", ""),
                         "vf_num": str(vf_num) if vf_num else "0"}
                if vf_num_change_interfaces:
                    host_name = orig_host_meta.get("name")
                    passwd = orig_host_meta.get("root_pwd")
                    user = orig_host_meta.get("root_user", "tecs")
                    if host_os_status == 'active':
                        check_json = {host_name: vf_num_change_interfaces}
                        self._check_vf_num_range(req, check_json)
                        json_file = \
                            self._write_json(cluster_id, host_name,
                                             vf_num_change_interfaces)
                        self._apply_vf_num(
                            req, mngt_ip, user, passwd, json_file, host_name)

    def _check_supported_resource_type(self, host_meta):
        if ('resource_type' in host_meta and
            host_meta[
                'resource_type'] not in self.support_resource_type):
            msg = "resource type is not supported, please use it in %s" % \
                  self.support_resource_type
            LOG.error(msg)
            raise HTTPNotFound(msg)

    def _get_orig_host_meta(self, req, id):
        orig_host_meta = self.get_host_meta_or_404(req, id)
        # Do not allow any updates on a deleted host.
        if orig_host_meta['deleted']:
            msg = _("Forbidden to update deleted host.")
            LOG.error(msg)
            raise HTTPForbidden(explanation=msg,
                                request=req,
                                content_type="text/plain")
        return orig_host_meta

    def _get_host_os_status(self, req, id):
        os_target_status = api_cmn.get_host_target_status(req.context,
                                                          host_id=id,
                                                          target='os')
        if os_target_status:
            host_os_status = os_target_status[0]['status']
        else:
            host_os_status = 'init'
        return host_os_status

    def _check_and_update_disk(self, req, id, host_meta, orig_host_meta,
                               host_os_status, tcf_scenario_info=None):
        root_disk = self._check_root_disk(req, host_meta, host_os_status, id,
                                          orig_host_meta)

        root_lv_size = self._check_root_lv_size(req, host_meta, host_os_status,
                                                orig_host_meta, root_disk,
                                                tcf_scenario_info)

        self._check_swap_lv_size(
            req, host_meta, host_os_status, orig_host_meta, root_lv_size)

    def _check_swap_lv_size(self, req, host_meta, host_os_status,
                            orig_host_meta, root_lv_size):
        if host_os_status == 'active':
            if host_meta.get(
                    'swap_lv_size', None) and int(
                host_meta['swap_lv_size']) != \
                    orig_host_meta['swap_lv_size']:
                msg = _("failed to update host metadata: "
                        "current swap_lv_size %s not equal "
                        "to swap_lv_size %s of %s") % (
                          host_meta['swap_lv_size'],
                          orig_host_meta['swap_lv_size'],
                          orig_host_meta.get('name'))
                LOG.error(msg)
                raise HTTPForbidden(explanation=msg)
            else:
                host_meta['swap_lv_size'] = str(orig_host_meta['swap_lv_size'])
        elif orig_host_meta.get('discover_mode'):
            host_meta['swap_lv_size'] = swap_lv_size = '0'
            if swap_lv_size.isdigit():
                swap_lv_size = int(swap_lv_size)
                disk_storage_size_b = 0
                for key in orig_host_meta['disks']:
                    if orig_host_meta['disks'][key]['disk'].find("-fc-") != \
                            -1 or \
                            orig_host_meta['disks'][key]['disk'].find(
                                "-iscsi-") != -1 or \
                            orig_host_meta['disks'][key]['name'].find(
                                "mpath") != -1 or \
                            orig_host_meta['disks'][key]['name'].find(
                                "spath") != -1 or \
                            orig_host_meta['disks'][key]['removable'] == \
                            'removable':
                        continue
                    stroage_size = orig_host_meta['disks'][key]['size']
                    if isinstance(stroage_size, int):
                        stroage_size_b_int = stroage_size
                    else:
                        stroage_size_b_int = int(
                            stroage_size.strip().split()[0])
                    disk_storage_size_b = \
                        disk_storage_size_b + stroage_size_b_int
                disk_storage_size_m = disk_storage_size_b / (1024 * 1024)
                boot_partition_m = 400
                redundant_partiton_m = 600
                if host_meta.get('role', None):
                    host_role_names = eval(host_meta['role'])
                elif orig_host_meta.get('role', None):
                    host_role_names = orig_host_meta['role']
                else:
                    host_role_names = None
                if host_role_names:
                    free_disk_storage_size_m = \
                        self.count_free_disk_size_with_role(
                            req,
                            boot_partition_m, disk_storage_size_m,
                            host_role_names, redundant_partiton_m,
                            root_lv_size)
                else:
                    free_disk_storage_size_m = \
                        disk_storage_size_m - boot_partition_m - \
                        redundant_partiton_m - (root_lv_size / 4) * 4
                if (swap_lv_size / 4) * 4 > free_disk_storage_size_m:
                    msg = "the sum of swap_lv_size and " \
                          "glance_lv_size and nova_lv_size and " \
                          "db_lv_size of %s is larger " \
                          "than the free_disk_storage_size." % \
                          orig_host_meta['id']
                    LOG.error(msg)
                    raise HTTPForbidden(explanation=msg,
                                        request=req,
                                        content_type="text/plain")
            else:
                msg = (
                    _("swap_lv_size of %s is wrong,"
                      "please input a number and it must be positive number") %
                    orig_host_meta['id'])
                LOG.error(msg)
                raise HTTPForbidden(explanation=msg,
                                    request=req,
                                    content_type="text/plain")

    def count_free_disk_size_with_role(self, req, boot_partition_m,
                                       disk_storage_size_m, host_role_names,
                                       redundant_partiton_m, root_lv_size):
        roles_of_host = []
        params = self._get_query_params(req)
        role_lists = registry.get_roles_detail(
            req.context, **params)
        for host_role_name in host_role_names:
            for role in role_lists:
                if host_role_name == role['name'] and \
                        role['type'] == 'default':
                    roles_of_host.append(role)

        db_lv_size = 0
        nova_lv_size = 0
        glance_lv_size = 0
        docker_vg_size = 0
        for role_of_host in roles_of_host:
            if role_of_host['name'] in SERVICE_DISK_ROLE_PARAM:
                if role_of_host.get('glance_lv_size', None):
                    glance_lv_size = role_of_host['glance_lv_size']
                if role_of_host.get('db_lv_size', None):
                    db_lv_size = role_of_host['db_lv_size']
                if role_of_host.get('docker_vg_size', None):
                    docker_vg_size = role_of_host['docker_vg_size']
            if role_of_host['name'] in DB_SHARE_DISK_PARAM:
                nova_lv_size = role_of_host['nova_lv_size']

        free_disk_storage_size_m = \
            disk_storage_size_m - boot_partition_m - redundant_partiton_m - \
            (root_lv_size // 4) * 4 - (glance_lv_size // 4) * 4 - \
            (nova_lv_size // 4) * 4 - \
            (db_lv_size // 4) * 4 - (docker_vg_size // 4) * 4
        return free_disk_storage_size_m

    def _check_root_lv_size(self, req, host_meta, host_os_status,
                            orig_host_meta, root_disk,
                            tcf_scenario_info=None):
        root_lv_size = ''
        if host_os_status == 'active':
            if host_meta.get('root_lv_size', None) and \
                    int(host_meta['root_lv_size']) != \
                    orig_host_meta['root_lv_size']:
                msg = \
                    _("failed to update host metadata: "
                      "current root_lv_size %s not equal to root_lv_size"
                      " %s of %s") % (host_meta['root_lv_size'],
                                      orig_host_meta['root_lv_size'],
                                      orig_host_meta.get('name'))
                self._add_err_2_discover_host(req, host_meta, msg)
                LOG.error(msg)
                raise HTTPForbidden(explanation=msg)
            else:
                host_meta['root_lv_size'] = str(orig_host_meta['root_lv_size'])
        elif orig_host_meta.get('discover_mode'):
            is_neo = orig_host_meta.get("system", {}).get("neo_slot_id")
            if is_neo:
                default_root_size = '22528'
                default_nova_size = 0
            else:
                default_root_size = '102400'
                default_nova_size = 102400
            if host_meta.get('root_lv_size', None):
                root_lv_size = str(host_meta['root_lv_size'])
            elif orig_host_meta.get('root_lv_size', None):
                root_lv_size = str(orig_host_meta['root_lv_size'])
            else:
                host_meta['root_lv_size'] = default_root_size
                root_lv_size = host_meta['root_lv_size']
            if root_lv_size.isdigit():
                root_lv_size = int(root_lv_size)
                root_disk_storage_size_b_str = str(
                    orig_host_meta['disks'][
                        '%s' %
                        root_disk]['size'])
                root_disk_storage_size_b_int = int(
                    root_disk_storage_size_b_str.strip().split()[0])
                root_disk_storage_size_m = root_disk_storage_size_b_int // (
                    1024 * 1024)
                boot_partition_m = 400
                redundant_partiton_m = 600
                if host_meta.get('role', None):
                    host_role_names = eval(host_meta['role'])
                elif orig_host_meta.get('role', None):
                    host_role_names = orig_host_meta['role']
                else:
                    host_role_names = []
                if 'reverse_proxy' in host_role_names:
                    params = self._get_query_params(req)

                    role_list = registry.get_roles_detail(
                        req.context, **params)
                    ctrle_ha_role_info = [role for role in role_list if
                                          role['name'] == 'reverse_proxy' and
                                          role['type'] == 'default']
                    docker_vg_size_m = ctrle_ha_role_info[0].get(
                        ctrle_ha_role_info[0]['docker_vg_size'], 104448)
                    free_root_disk_storage_size_m = \
                        root_disk_storage_size_m - \
                        boot_partition_m - redundant_partiton_m - \
                        docker_vg_size_m
                else:
                    free_root_disk_storage_size_m = \
                        root_disk_storage_size_m - boot_partition_m - \
                        redundant_partiton_m - default_nova_size
                    # computer 100G placements
                if (root_lv_size / 4) * 4 > free_root_disk_storage_size_m:
                    msg = (_("root_lv_size of %s is %s, larger than the  free "
                             "root disk storage_size.the free"
                             " stroage is %s M " %
                             (orig_host_meta['id'], root_lv_size,
                              free_root_disk_storage_size_m)))
                    self._add_err_2_discover_host(req, host_meta, msg)
                    LOG.error(msg)
                    raise HTTPForbidden(explanation=msg,
                                        request=req,
                                        content_type="text/plain")

                if not self._is_bm(tcf_scenario_info) and \
                        (root_lv_size / 4) * 4 < int(default_root_size):
                    msg = "root_lv_size of %s is too small, " \
                          "it must be larger than %sM." % (orig_host_meta[
                              'id'], default_root_size)
                    self._add_err_2_discover_host(req, host_meta, msg)
                    LOG.error(msg)
                    raise HTTPForbidden(explanation=msg,
                                        request=req,
                                        content_type="text/plain")
            else:
                msg = (
                    _("root_lv_size of %s is wrong,"
                      "please input a number and it must be positive number") %
                    orig_host_meta['id'])
                self._add_err_2_discover_host(req, host_meta, msg)
                LOG.error(msg)
                raise HTTPForbidden(explanation=msg,
                                    request=req,
                                    content_type="text/plain")
        return root_lv_size

    def _is_bm(self, tcf_scenario_info):
        return tcf_scenario_info and tcf_scenario_info.get("is_bm")

    def _check_root_disk(self, req, host_meta, host_os_status, id,
                         orig_host_meta):
        root_disk = ''
        if host_os_status == 'active':
            if host_meta.get('root_disk', None) and host_meta['root_disk'] != \
                    orig_host_meta['root_disk']:
                msg = \
                    _("Current root_disk %s not equal to root_disk %s "
                      "of %s") % (host_meta['root_disk'],
                                  orig_host_meta['root_disk'],
                                  orig_host_meta.get('name'))
                LOG.error(msg)
                raise HTTPForbidden(explanation=msg)
            else:
                host_meta['root_disk'] = orig_host_meta['root_disk']
        elif orig_host_meta.get('discover_mode'):
            if not orig_host_meta.get('disks', None):
                msg = "there is no disks in %s" % orig_host_meta['id']
                self._add_err_2_discover_host(req, host_meta, msg)
                LOG.error(msg)
                raise HTTPNotFound(msg)
            if host_meta.get('root_disk', None):
                root_disk = host_meta['root_disk']
            elif orig_host_meta.get('root_disk', None):
                root_disk = str(orig_host_meta['root_disk'])
            else:
                host_disks = list(orig_host_meta['disks'].keys())
                if host_disks:
                    host_disks.sort()
                    if 'sda' in host_disks:
                        host_meta['root_disk'] = 'sda'
                    else:
                        host_meta['root_disk'] = host_disks[0]
                else:
                    host_meta['root_disk'] = ''
                root_disk = host_meta['root_disk']
            if root_disk not in orig_host_meta['disks'].keys():
                msg = "There is no disk named %s" % root_disk
                self._add_err_2_discover_host(req, host_meta, msg)
                LOG.error(msg)
                raise HTTPBadRequest(explanation=msg,
                                     request=req,
                                     content_type="text/plain")
        return root_disk

    def _check_and_update_root_pwd(self, host_meta, orig_host_meta,
                                   host_os_status):
        if host_os_status == 'active':
            if host_meta.get('root_pwd', None) and host_meta[
                    'root_pwd'] != orig_host_meta['root_pwd']:
                msg = \
                    _(" root_pwd of %s has been modified") % (
                        orig_host_meta.get('name'))
                LOG.info(msg)
            else:
                host_meta['root_pwd'] = orig_host_meta['root_pwd']
        else:
            if not host_meta.get(
                    'root_pwd',
                    None) and not orig_host_meta.get(
                'root_pwd',
                    None):
                host_meta['root_pwd'] = utils.aes_encrypt(
                    api_cmn.get_default_pwd())

    def _check_and_update_role_id_list(self, req, host_meta):
        if 'role' in host_meta:
            params = self._get_query_params(req)
            role_list = registry.get_roles_detail(req.context, **params)
            role_id_list = []
            if 'cluster' in host_meta:
                host_roles = list()
                for role_name in role_list:
                    if role_name['cluster_id'] == host_meta['cluster']:
                        host_roles = list(eval(host_meta['role']))
                        for host_role in host_roles:
                            if role_name['name'] == host_role:
                                role_id_list.append(role_name['id'])
                                continue
                if len(role_id_list) != len(
                        host_roles) and host_meta['role'] != u"[u'']":
                    msg = "The role of params %s is not exist, " \
                          "please use the right name" % host_roles
                    LOG.error(msg)
                    raise HTTPNotFound(msg)
                host_meta['role'] = role_id_list
            else:
                msg = "cluster params is none"
                LOG.error(msg)
                raise HTTPNotFound(msg)

    def _check_os_status_param(self, host_meta):
        if 'os_status' in host_meta:
            if host_meta['os_status'] not in \
                    ['init', 'installing', 'active', 'failed', 'none']:
                msg = "os_status is not valid."
                LOG.error(msg)
                raise HTTPNotFound(msg)

    def _check_and_update_os_version(self, req, host_meta, orig_host_meta,
                                     host_os_status):
        if host_os_status == 'active':
            if host_meta.get('os_version', None) and utils.is_uuid_like(
                    host_meta['os_version']) and host_meta['os_version'] != \
                    orig_host_meta['os_version_id']:
                msg = \
                    _("failed to update host metadata: "
                      "current os_version %s not equal to os_version_id "
                      "%s of %s") % (host_meta['os_version'],
                                     orig_host_meta['os_version_id'],
                                     orig_host_meta.get('name'))
                raise HTTPForbidden(explanation=msg)
            if host_meta.get('os_version', None) and not utils.is_uuid_like(
                    host_meta['os_version']) and host_meta['os_version'] != \
                    orig_host_meta['os_version_file']:
                msg = \
                    _("failed to update host metadata: "
                      "current os_version %s not equal to os_version_file "
                      "%s of %s") % (host_meta['os_version'],
                                     orig_host_meta['os_version_file'],
                                     orig_host_meta.get('name'))
                raise HTTPForbidden(explanation=msg)
            if host_meta.get('group_list', None) and \
                    host_meta['group_list'] != \
                    orig_host_meta['group_list']:
                msg = \
                    _("failed to update host metadata: "
                      "current group_list %s not equal to group_list "
                      "%s of %s") % (host_meta['group_list'],
                                     orig_host_meta['group_list'],
                                     orig_host_meta.get('name'))
                LOG.error(msg)
                raise HTTPForbidden(explanation=msg)

    def _check_and_update_config_set_id(self, req, host_meta, orig_host_meta):
        if (host_meta.get('config_set_id') and
            host_meta['config_set_id'] !=
                orig_host_meta.get('config_set_id')):
            self.get_config_set_meta_or_404(req,
                                            host_meta['config_set_id'])

    def _check_and_update_ironic_keywords(self, host_meta):
        for ironic_keyword in ['cpu', 'system', 'memory',
                               'pci', 'disks', 'devices']:
            if host_meta.get(ironic_keyword):
                host_meta[ironic_keyword] = eval(host_meta[ironic_keyword]) \
                    if isinstance(host_meta[ironic_keyword], six.string_types)\
                    else host_meta.get(ironic_keyword)

    @utils.mutating
    def update_host_4_linux_bond(self, req, host_id, host_meta):
        # used before tecs dataplane configed
        host_networks_entity = host_networks.HostNetworksEntity(req.context)
        host_networks_entity.update_host_4_linux_bond(host_id, host_meta)

    def get_bridge_and_slaves_port(self, req, orig_host_meta):
        bridge_bond_names_list = list()
        bond_slaves_list = list()
        is_daisy_host = orig_host_meta.get('tecs_daisy_host', 0)
        for interface_param in orig_host_meta.get('interfaces', []):
            if is_daisy_host and \
                    interface_param.get('type', '') == 'bond' and \
                    interface_param.get('bond_type', '') == 'ovs':
                bridge_bond_names_list.append(interface_param['name'])
            if interface_param.get('slaves', None):
                for slave in interface_param['slaves']:
                    bond_slaves_list.append(slave)
        return bridge_bond_names_list, bond_slaves_list

    def _check_asged_port(self, req, host_id, interfaces):
        columns = 'name, interfaces, tecs_daisy_host'
        orig_host_meta = db_api.column_host_get(
            req.context, host_id, columns)
        bridge_bond_names_list, bond_slaves_list = \
            self.get_bridge_and_slaves_port(req, orig_host_meta)
        cluster_networks = self.get_cluster_networks_info(req)
        # 需要全集群的平面
        networks_name_detail_dict = {}
        for network in cluster_networks:
            networks_name_detail_dict[network['name']] = network
        for interface_param in interfaces:
            if ('assigned_networks' in interface_param and
                interface_param['assigned_networks'] != [''] and
                    interface_param['assigned_networks']):
                if interface_param.get('name', '') and \
                        interface_param['name'] in bond_slaves_list:
                    msg = "Cannot map any net plane into bound slave port" \
                          "%s on host %s." \
                          % (interface_param['name'],
                             orig_host_meta.get('name'))
                    LOG.error(msg)
                    raise HTTPBadRequest(explanation=msg,
                                         request=req,
                                         content_type="text/plain")

    def check_assigned_networks(self, req, host_id, host_meta):
        interface_num = 0
        assigned_networks_of_interfaces = []
        self._check_asged_port(req, host_id,
                               host_meta['interfaces'])
        for interface_param in host_meta['interfaces']:
            # check assigned networks
            if ('assigned_networks' in interface_param and
                interface_param['assigned_networks'] != [''] and
                    interface_param['assigned_networks']):
                LOG.info(
                    "interface['assigned_networks']: %s" %
                    interface_param['assigned_networks'])
                self.is_net_on_ptp_bridge(
                    req, host_id, interface_param['name'])
                if interface_param.get('type', None) == "bond":
                    bond_type = interface_param.get("bond_type", None)
                    if host_meta.get('networks', None):
                        networks = host_meta.get('networks')
                        assigned_networks_of_interface = \
                            self._check_asged_net(
                                req,
                                interface_param['assigned_networks'],
                                bond_type, networks=networks,
                                interface_name=interface_param.get('name', ''))
                    else:
                        assigned_networks_of_interface = \
                            self._check_asged_net(
                                req,
                                interface_param['assigned_networks'],
                                bond_type,
                                interface_name=interface_param.get('name', ''))
                elif host_meta.get('networks', None):
                    networks = host_meta.get('networks')
                    assigned_networks_of_interface = \
                        self._check_asged_net(
                            req,
                            interface_param['assigned_networks'],
                            networks=networks)
                    for assigned_network in assigned_networks_of_interface:
                        for network in interface_param['assigned_networks']:
                            if assigned_network['name'] == network['name']:
                                assigned_network['ip'] = network.get('ip')
                else:
                    assigned_networks_of_interface = \
                        self._check_asged_net(
                            req,
                            interface_param['assigned_networks'])

                assigned_networks_of_interfaces. \
                    append(assigned_networks_of_interface)
            else:
                assigned_networks_of_interfaces.append([])
            interface_num += 1

        self._compare_assigned_networks_between_interfaces(
            interface_num, assigned_networks_of_interfaces)

    @utils.mutating
    def update_host_4_assigned_networks(self, req, host_id, host_meta):
        if not host_meta.get('interfaces'):
            msg = "The Interfaces for host %s must be given" \
                  % host_meta.get('name') or host_id
            LOG.error(msg)
            raise HTTPBadRequest(explanation=msg,
                                 request=req,
                                 content_type="text/plain")
        host_meta['interfaces'] = \
            api_cmn.lower_ip_in_assigned_networks(host_meta['interfaces'])
        LOG.info("Check bond for host %s" % host_id)
        self.check_assigned_networks(req, host_id, host_meta)

        try:
            LOG.info("Update assigned_networks for host %s" % host_id)
            host_meta = registry.update_host_metadata(req.context, host_id,
                                                      host_meta)
        except Exception as e:
            msg = (_("Failed to update host metadata. Got error: %s") %
                   utils.exception_to_str(e))
            LOG.error(msg)
            raise HTTPBadRequest(explanation=msg,
                                 request=req,
                                 content_type="text/plain")

    def _filter_out_enhanced_params(self, host_meta):
        invalid_keys = []
        for k in api_cmn.Enhanced_Filter_Params:
            if k in host_meta:
                invalid_keys.append(k)
        for k in invalid_keys:
            host_meta.pop(k)

    def _check_assigned_networks_num(self, interfaces):
        network_interfaces_dict = defaultdict(list)
        for interface in interfaces:
            for assigned_network in interface.get('assigned_networks', []):
                if assigned_network['network_type'] in ['DATAPLANE']:
                    continue
                network_interfaces_dict[assigned_network['name']].append(
                    interface['name'])
        for network_name, interfaces_list in network_interfaces_dict.items():
            if len(set(interfaces_list)) > 1:
                msg = 'Network {} has beed assigned for more than one ' \
                      'time'.format(network_name)
                LOG.error(msg)
                raise HTTPBadRequest(msg)

    @utils.mutating
    def update_host(self, req, id, host_meta, tcf_scenario_info=None):
        """
        Updates an existing host with the registry.

        :param request: The WSGI/Webob Request object
        :param id: The opaque image identifier
        :param tcf_scenario_info: tcf scenario id, is bm or vm,
            is controller or minion, e.g. {
                "tcf_scenario_id": "3",
                "is_bm": True,
                "is_controller": True
            }

        :retval Returns the updated image information as a mapping
        """
        self._enforce(req, 'update_host')
        orig_host_meta = self._get_orig_host_meta(req, id)
        self._verify_host_name(req, id, orig_host_meta, host_meta)
        if "interfaces" in host_meta:
            host_meta['interfaces'] = \
                api_cmn.lower_ip_in_assigned_networks(host_meta['interfaces'])
            self._check_interface_on_update_host(req, host_meta,
                                                 orig_host_meta)
        host_os_status = self._get_host_os_status(req, id)
        self._validate_interface_vf_num(req, host_meta, orig_host_meta,
                                        host_os_status)
        self._check_supported_resource_type(host_meta)
        self._check_and_update_disk(req, id, host_meta, orig_host_meta,
                                    host_os_status, tcf_scenario_info)
        self._check_and_update_root_pwd(host_meta, orig_host_meta,
                                        host_os_status)
        self._check_and_update_role_id_list(req, host_meta)
        self._check_os_status_param(host_meta)
        self._check_and_update_os_version(req, host_meta, orig_host_meta,
                                          host_os_status)
        self._check_and_update_config_set_id(req, host_meta, orig_host_meta)
        if host_os_status == 'init':
            self._ready_to_discover_host(req, host_meta, orig_host_meta)
        self._check_and_update_ironic_keywords(host_meta)
        self._filter_out_enhanced_params(host_meta)

        try:
            host_meta = registry.update_host_metadata(req.context, id,
                                                      host_meta)
        except exception.Invalid as e:
            msg = (_("Failed to update host metadata. Got error: %s") %
                   utils.exception_to_str(e))
            LOG.error(msg)
            raise HTTPBadRequest(explanation=msg,
                                 request=req,
                                 content_type="text/plain")
        except exception.NotFound as e:
            msg = (_("Failed to find host to update: %s") %
                   utils.exception_to_str(e))
            LOG.error(msg)
            raise HTTPNotFound(explanation=msg,
                               request=req,
                               content_type="text/plain")
        except exception.Forbidden as e:
            msg = (_("Forbidden to update host: %s") %
                   utils.exception_to_str(e))
            LOG.error(msg)
            raise HTTPForbidden(explanation=msg,
                                request=req,
                                content_type="text/plain")
        except (exception.Conflict, exception.Duplicate) as e:
            LOG.error(utils.exception_to_str(e))
            raise HTTPConflict(body=_('Host operation conflicts'),
                               request=req,
                               content_type='text/plain')

        return {'host_meta': host_meta}

    def update_progress_to_db(self, req, update_info, discover_host_meta):
        discover = {}
        discover['status'] = update_info['status']
        discover['message'] = update_info['message']
        if update_info.get('host_id'):
            discover['host_id'] = update_info['host_id']
        LOG.info("discover:%s", discover)
        db_api.discover_host_update(req.context,
                                    discover_host_meta['id'],
                                    discover)

    def add_host_to_cluster(self, req, host_meta):
        if host_meta.get('cluster'):
            return
        # get cluster, default first cluster
        default_cluster = None
        try:
            cluster_list = registry.get_clusters_detail(req.context, **{})
            if cluster_list:
                for cluster in cluster_list:
                    if cluster['type'] is None or cluster['type'] == 'TECS':
                        default_cluster = cluster
                        break
            if not default_cluster:
                default_cluster = registry.add_cluster_metadata(req.context, {
                    "name": "Cluster",
                    "description": "Default Cluster",
                    "use_dns": "1",
                    "type": "TECS"})
            host_meta.update({
                'cluster': default_cluster['id']})
        except Exception as e:
            msg = 'add host added to cluster failed :%s' % (e)
            LOG.error(msg)
            raise HTTPBadRequest(explanation=msg, request=req)

    @utils.mutating
    def discover_host(self, req, host_meta):
        try:
            hds = HostDiscoverService(req.context)
            hds.discover_host(host_meta)
        except exception.SSHHostDiscoverError as e:
            LOG.exception(e.msg)
            raise HTTPBadRequest(explanation="ssh discover host error", request=req)
        except exception.SafeBadRequest as e:
            LOG.exception(e)
            raise HTTPBadRequest(explanation=e, request=req)
        except Exception as e:
            LOG.exception(e)
            raise HTTPBadRequest(explanation="discover host error", request=req)
        return {"status": "begin discover host"}

    def _valid_discover_params(self, req, host_meta):
        if host_meta.get('discover_mode', '') not in ['SSH', 'PXE', 'HWM']:
            msg = "discover mode is not 'SSH' or 'PXE' or 'HWM'"
            raise HTTPBadRequest(explanation=msg)
        if db_api.check_bios_raid_task(req.context):
            msg = ('A bios and raid config task in processing, '
                   'forbbiden to discover hosts.')
            LOG.error(msg)
            raise HTTPBadRequest(explanation=msg)
        if host_meta['discover_mode'] == 'SSH':
            host_meta['ip'] = self.validate_ip_format(host_meta['ip'])
            host = self._get_discover_host_filter_by_ip(req,
                                                        host_meta['ip'])
            if host:
                msg = "Host %s already existed. If the host information " \
                      "changes, please delete the host,re-use the ip of " \
                      "MANAGEMENT discover it." % host_meta['ip']
                # EC: 614012661466
                # in some cases, host has been discovered before,
                # but it's not an error, change level to warning.
                LOG.warning(msg)
                raise exception.SSHHostDiscoverIPIsExisted(msg)
            if host_meta.get('user') == "vtu":
                msg = "don't to discover host by user vtu"
                LOG.error(msg)
                raise HTTPBadRequest(explanation=msg)
        elif host_meta['discover_mode'] == "PXE":
            slot_id = host_meta.get('neo_slot_id')
            daisy_cmn.check_pxe_service()
            host_meta['ipmi_addr'] = \
                self.validate_ip_format(host_meta['ipmi_addr'])
            exist_host = False
            db_hosts = db_api.column_hosts_get(
                req, 'ipmi_addr,mark_replace,system')
            for db_host in db_hosts:
                if host_meta['ipmi_addr'] not in db_host.get(
                        "ipmi_addr", '').split(","):
                    continue
                if (slot_id and db_hosts.get('system', {}).get('neo_slot_id')
                        and slot_id != db_hosts['system']['neo_slot_id']):
                    continue
                if db_host.get('mark_replace') != 1:
                    exist_host = True
            discover_host = self._get_discover_host_by_mac_and_ipmi_addr(
                req, host_meta)
            if (discover_host and discover_host['status'] !=
                    'DISCOVERY_SUCCESSFUL'):
                msg = _("ipmi addr %s already existed in discover hosts" %
                        host_meta['ipmi_addr'])
                raise exception.SSHHostDiscoverIPIsExisted(msg)
            elif discover_host or exist_host:
                msg = _(
                    "ipmi addr %s already existed and this host has been "
                    "discovered successfully.If the host need to discover"
                    "again, please delete it." % host_meta['ipmi_addr'])
                raise HTTPForbidden(explanation=msg, request=req)

    @utils.mutating
    def add_discover_host(self, req, host_meta):
        """
        Adds a new discover host to Daisy

        :param req: The WSGI/Webob Request object
        :param host_meta: Mapping of metadata about host

        :raises HTTPBadRequest if x-host-name is missing
        """
        self._enforce(req, 'add_discover_host')
        try:
            hds = HostDiscoverService(req.context)
            discover_host_info = hds.add_discover_host(host_meta)
            host_meta = discover_host_info.get('host_meta')
            host_meta.pop('passwd', None)
            host_meta.pop('ipmi_passwd', None)
            host_meta.pop('hwm_id', None)
            host_meta.pop('hwm_ip', None)
            host_meta.pop('nova_instance_id', None)
            host_meta.pop('hwm_name', None)
        except Exception as e:
            # Started by AICoder, pid:8e674ze56eu535214523085da01c0e034e278b21
            if hasattr(e, 'explanation'):
                msg = e.explanation
            else:
                msg = utils.exception_to_str(e)
            err_msg = f"add discover host failed, {msg}"
            LOG.error(err_msg)
            raise HTTPBadRequest(explanation=err_msg, request=req)
            # Ended by AICoder, pid:8e674ze56eu535214523085da01c0e034e278b21
        return discover_host_info

    @utils.mutating
    def delete_discover_host(self, req, id):
        """
        Deletes a discover host from Daisy.

        :param req: The WSGI/Webob Request object
        :param image_meta: Mapping of metadata about host

        :raises HTTPBadRequest if x-host-name is missing
        """
        self._enforce(req, 'delete_discover_host')
        try:
            host_meta = db_api.discover_host_get(req.context, id)
            if host_meta.get('node_uuid') and \
                    host_meta.get('status') == "REGISTER_SUCCESSFUL":
                ironic_obj = IronicClient()
                ironic_obj.delete_node(host_meta['node_uuid'])
            registry.delete_discover_host_metadata(req.context, id)
        except exception.NotFound as e:
            msg = ("Failed to find host to delete: %s" %
                   utils.exception_to_str(e))
            LOG.error(msg)
            raise HTTPNotFound(explanation="Failed to find host to delete",
                               request=req,
                               content_type="text/plain")
        except exception.Forbidden as e:
            msg = ("Forbidden to delete host: %s" %
                   utils.exception_to_str(e))
            LOG.error(msg)
            raise HTTPForbidden(explanation="Forbidden to delete host",
                                request=req,
                                content_type="text/plain")
        except exception.InUseByStore as e:
            msg = ("Host %(id)s could not be deleted because it is in use: "
                   "%(exc)s" % {"id": id, "exc": utils.exception_to_str(e)})
            LOG.error(msg)
            raise HTTPConflict(explanation="The host cannot be \
                            deleted while it is in use",
                               request=req,
                               content_type="text/plain")
        else:
            return Response(body='', status=200)

    def detail_discover_host(self, req):
        """
        Returns detailed information for all available nodes

        :param req: The WSGI/Webob Request object
        :retval The response body is a mapping of the following form::

            {'nodes': [
                {'id': <ID>,
                 'name': <NAME>,
                 'description': <DESCRIPTION>,
                 'created_at': <TIMESTAMP>,
                 'updated_at': <TIMESTAMP>,
                 'deleted_at': <TIMESTAMP>|<NONE>,}, ...
            ]}
        """

        self._enforce(req, 'get_discover_hosts')
        params = self._get_query_params(req)
        try:
            nodes = db_api.discover_host_get_all(req.context, **params)
            for node in nodes:
                node.pop('passwd', None)
                node.pop('ipmi_passwd', None)
        except exception.Invalid as e:
            msg = 'failed to get discover hosts'
            LOG.exception("%s: %s" % (msg, e))
            raise HTTPBadRequest(explanation=msg, request=req)
        except Exception as e:
            msg = 'unexpected error when get discover hosts'
            LOG.exception("%s: %s" % (msg, e))
            raise HTTPInternalServerError(explanation=msg, request=req)
        return dict(nodes=nodes)

    def get_first_node_mac(self):
        interfaces_list = netifaces.interfaces()
        mac_list = []
        for nic in interfaces_list:
            mac_list.append(self.getHwAddr(nic))
        return mac_list

    def getHwAddr(self, nic_name):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        info = fcntl.ioctl(s.fileno(), 0x8927,
                           struct.pack('256s', nic_name[:15]))
        return ':'.join(['%02x' % ord(char) for char in info[18:24]])

    def update_discover_host(self, req, id, host_meta):
        try:
            self._enforce(req, 'update_discover_host')
            old_host_meta = db_api._discover_host_get(req.context, id)
            old_status = old_host_meta.get('status')
            if host_meta.get('discover_mode', None) == "SSH":
                host_meta['ip'] = self.validate_ip_format(host_meta['ip'])
                if old_status == 'DISCOVERY_SUCCESSFUL':
                    msg = "Host with ip %s already has been discovered, " \
                          "can not change host" % old_host_meta['ip']
                    LOG.error(msg)
                    raise HTTPForbidden(explanation=msg,
                                        request=req,
                                        content_type="text/plain")
            elif host_meta.get('discover_mode', None) == "PXE":
                host_meta['ipmi_addr'] = \
                    self.validate_ip_format(host_meta['ipmi_addr'])
                if old_status == 'DISCOVERY_SUCCESSFUL':
                    msg = "Host with ipmi %s already has been discovered, " \
                          "can not change" % (old_host_meta['ipmi_addr'])
                    LOG.error(msg)
                    raise HTTPForbidden(explanation=msg,
                                        request=req,
                                        content_type="text/plain")
            # only hwm + ssh use this interface
            elif host_meta.get('discover_mode', None) == "HWM":
                # if the sub discover is pxe
                if not host_meta.get('ip', None):
                    providerclient = daisy_cmn.get_provider_client(
                        old_host_meta['hwm_ip'])
                    host_info_by_provider = providerclient.node.get(
                        **{"hwm_id": old_host_meta['hwm_id']})
                    host_mac_by_provider = [interface['mac'].lower() for
                                            interface in
                                            host_info_by_provider.interfaces]
                    first_node_mac = self.get_first_node_mac()
                    if set(first_node_mac) & set(host_mac_by_provider):
                        msg = 'the %s is the node with daisy, forbbiden to' \
                              ' find it with pxe' % old_host_meta['position']
                        LOG.error(msg)
                        raise HTTPForbidden(explanation=msg,
                                            request=req,
                                            content_type="text/plain")
                if host_meta.get('ip', None):
                    host_meta['ip'] = self.validate_ip_format(host_meta['ip'])
                if old_status == 'DISCOVERY_SUCCESSFUL':
                    msg = "Host with ipmi %s already has been discovered, " \
                          "can not change" % old_host_meta.get('ipmi_addr')
                    LOG.error(msg)
                    raise HTTPForbidden(explanation=msg,
                                        request=req,
                                        content_type="text/plain")
            host_meta['message'] = ''
            if host_meta.get('passwd'):
                host_meta['passwd'] = \
                    utils.aes_encrypt(host_meta['passwd'])
            host_meta = registry.update_discover_host_metadata(req.context,
                                                               id,
                                                               host_meta)
        except exception.Invalid as e:
            msg = (_("Failed to update host metadata. %s") %
                   utils.exception_to_str(e))
            LOG.error(msg)
            raise HTTPBadRequest(explanation=msg,
                                 request=req,
                                 content_type="text/plain")
        except exception.NotFound as e:
            msg = (_("Failed to find host to update: %s") %
                   utils.exception_to_str(e))
            LOG.error(msg)
            raise HTTPNotFound(explanation=msg,
                               request=req,
                               content_type="text/plain")
        except exception.Forbidden as e:
            msg = (_("Forbidden to update host: %s") %
                   utils.exception_to_str(e))
            LOG.error(msg)
            raise HTTPForbidden(explanation=msg,
                                request=req,
                                content_type="text/plain")
        except (exception.Conflict, exception.Duplicate) as e:
            LOG.error(utils.exception_to_str(e))
            raise HTTPConflict(body=_('Host operation conflicts'),
                               request=req,
                               content_type='text/plain')

        return {'host_meta': host_meta}

    def _get_discover_host_filter_by_ip(self, req, host_ip):
        discover_hosts = \
            db_api.discover_host_get_all(req.context, **{})
        for host in discover_hosts:
            if host.get('ip') == host_ip:
                return host
        return

    def _get_discover_host_by_mac_and_ipmi_addr(self, req, host_meta):
        ipmi_addr = host_meta.get('ipmi_addr', '').split(',')
        interfaces = ast.literal_eval(str(host_meta.get('interfaces', '[]')))
        node_mac_list = [interface.get('mac') for interface in interfaces]
        discover_hosts = db_api.discover_host_get_all(req.context, **{})
        for host in discover_hosts:
            # use mac first
            if ((host.get('mac') and set(host['mac'].split(",")) &
                    set(node_mac_list)) or host.get('ipmi_addr') in ipmi_addr):
                if host.get('host_id') and db_api.host_get(
                        req.context, host['host_id']).get('mark_replace') == 1:
                    LOG.info('ignore mac or ipmi_addr conflict '
                             'when marking replace')
                else:
                    return host
        return

    def _get_discover_host_filter_by_ipmi_addr(self, req, ipmi_addr):
        if ',' in ipmi_addr:
            ipmi_addr = ipmi_addr.split(',')
        else:
            ipmi_addr = [ipmi_addr]
        discover_hosts = \
            db_api.discover_host_get_all(req.context, **{})
        for host in discover_hosts:
            if host.get('ipmi_addr') in ipmi_addr:
                if host.get('host_id') and db_api.host_get(
                        req.context, host['host_id']).get('mark_replace') == 1:
                    LOG.info('ignore ipmi_addr conflict when marking replace')
                else:
                    return host
        return

    def get_discover_host_detail(self, req, discover_host_id):
        '''
        '''
        try:
            host_meta = db_api._discover_host_get(req.context,
                                                  discover_host_id).to_dict()
            host_meta.pop('passwd', None)
            host_meta.pop('ipmi_passwd', None)
        except exception.Invalid as e:
            msg = (_("Failed to update host metadata. Got error: %s") %
                   utils.exception_to_str(e))
            LOG.error(msg)
            raise HTTPBadRequest(explanation=msg,
                                 request=req,
                                 content_type="text/plain")
        except exception.NotFound as e:
            msg = (_("Failed to find host to update: %s") %
                   utils.exception_to_str(e))
            LOG.error(msg)
            raise HTTPNotFound(explanation=msg,
                               request=req,
                               content_type="text/plain")
        except exception.Forbidden as e:
            msg = (_("Forbidden to update host: %s") %
                   utils.exception_to_str(e))
            LOG.error(msg)
            raise HTTPForbidden(explanation=msg,
                                request=req,
                                content_type="text/plain")
        except (exception.Conflict, exception.Duplicate) as e:
            LOG.error(utils.exception_to_str(e))
            raise HTTPConflict(body=_('Host operation conflicts'),
                               request=req,
                               content_type='text/plain')

        return {'host_meta': host_meta}

    def _host_ipmi_check(self, host_id, host_meta):
        ipmi_check_result = {}
        if host_meta['os_status'] == 'active':
            ipmi_check_result['ipmi_check_result'] = \
                'active host do not need ipmi check'
            LOG.info('active host %s do not need ipmi '
                     'check' % host_id)
        else:
            ipmi_ip = host_meta.get('ipmi_addr', None)
            ipmi_user = host_meta.get('ipmi_user', None)
            ipmi_password = utils.aes_decrypt(
                host_meta.get('ipmi_passwd', None))
            ipmi_config = [{'ipmi address': ipmi_ip},
                           {'ipmi user': ipmi_user}
                           ]
            for i in ipmi_config:
                if not list(i.values())[0]:
                    ipmi_check_result['ipmi_check_result'] = \
                        "No %s configed for host %s, please " \
                        "check" % (list(i.keys())[0], host_id)
                    LOG.info('No %s configed for host %s' %
                             (list(i.keys())[0], host_id))
                    return ipmi_check_result
            if ',' in ipmi_ip:
                ipmi_ip = ipmi_ip.split(',')[0]
            cmd = 'sudo ipmitool -I lanplus -H %s  -U %s -P %s chassis ' \
                  'power status' % (ipmi_ip, ipmi_user, ipmi_password)
            kwargs = {
                'shell': True,
                'stdout': subprocess.PIPE,
                'stderr': subprocess.PIPE,
                'universal_newlines': True
            }

            obj = subprocess.Popen(cmd, **kwargs)
            (stdoutput, erroutput) = obj.communicate()
            if 'Chassis Power is on' in stdoutput:
                ipmi_check_result['ipmi_check_result'] = \
                    'ipmi check successfully'
                LOG.info('host %s ipmi check '
                         'successfully' % host_id)
            elif 'Unable to get Chassis Power Status' in erroutput:
                ipmi_check_result['ipmi_check_result'] = \
                    'ipmi check failed'
                LOG.info('host %s ipmi check failed' % host_id)
        return ipmi_check_result

    @utils.mutating
    def host_check(self, req, host_meta):
        host_id = host_meta['id']
        orig_host_meta = self.get_host_meta_or_404(req, host_id)
        check_item = host_meta['check_item']
        if check_item == 'ipmi':
            path = os.path.join(os.path.abspath(os.path.dirname(
                os.path.realpath(__file__))), 'ext')
            for root, dirs, names in os.walk(path):
                filename = 'router.py'
                if filename in names:
                    ext_name = root.split(path)[1].strip('/')
                    ext_func = "%s.api.hosts" % ext_name
                    extension = importutils.import_module(
                        'daisy.api.v1.ext.%s' % ext_func)
                    if 'check_hwm_host_with_ipmi' in dir(extension):
                        ipmi_check_result = extension.check_hwm_host_with_ipmi(
                            host_id, orig_host_meta)
                        if ipmi_check_result:
                            return {'check_result': ipmi_check_result}
            ipmi_check_result = self._host_ipmi_check(host_id, orig_host_meta)
            return {'check_result': ipmi_check_result}

    def get_interface(self, request, interface_id):
        """
        Grabs the host metadata for an host with a supplied
        identifier or raises an HTTPNotFound (404) response

        :param request: The WSGI/Webob Request object
        :param interface_id: The opaque interface identifier

        :raises HTTPNotFound if interface does not exist
        """
        context = request.context
        try:
            return registry.get_interface_metadata(context, interface_id)
        except exception.NotFound:
            msg = "Interface with identifier %s not found" % interface_id
            LOG.debug(msg)
            raise HTTPNotFound(
                msg, request=request, content_type='text/plain')
        except exception.Forbidden:
            msg = "Forbidden interface access"
            LOG.debug(msg)
            raise HTTPForbidden(msg,
                                request=request,
                                content_type='text/plain')

    def get_cluster_ha_vip(self, request):
        cluster = api_cmn.get_default_cluster_detail(request)
        controller_ha_role_type = ['reverse_proxy']
        controller_ha_hosts_detail = \
            tecs_cmn.get_tecs_hosts_detail(
                request, cluster['id'], controller_ha_role_type)
        ha_vip = self.get_ha_vip(request, cluster, controller_ha_hosts_detail)
        if not ha_vip:
            msg = 'ha vip is empty'
            LOG.error(msg)
            raise HTTPForbidden(explanation=msg,
                                request=request,
                                content_type="text/plain")
        return {'ha_vip': ha_vip}

    def get_host_osd_disks(self, req, host_meta):
        self._enforce(req, 'get_host_osd_disks')
        osd_disks = []
        host_meta['clusters'] = ast.literal_eval(
            host_meta.get('clusters', '[]'))
        host_meta['interfaces'] = ast.literal_eval(
            host_meta.get('interfaces', '[]'))
        clusters = host_meta.get('clusters', [])
        clove_cluster_ids = [cluster.get('id') for cluster in clusters
                             if cluster.get('type') == 'CloveStorage']
        if not clove_cluster_ids:
            LOG.warning('Host %s does not in a CloveStorage cluster')
            return {'osd_disks': {'check_result': 'failed',
                                  'osd_disks': osd_disks}}
        try:
            ceph_login_ip = \
                daisy_cmn.get_storage_login_ip(req.context,
                                               clove_cluster_ids[0],
                                               'CloveStorage')
            host_management_ip = daisy_cmn.get_management_ip(host_meta)
            root_pwd = api_cmn.get_host_password(host_meta)
            host_meta_param = {'host': host_management_ip,
                               'username': host_meta.get('root_user', 'tecs'),
                               'password': utils.aes_decrypt(root_pwd)
                               }
            host_disk_info = api_cmn.get_host_osd_disks(
                req.context, ceph_login_ip, clove_cluster_ids[0],
                host_meta_param)
            if not host_disk_info.get('error'):
                osd_disk_type = {
                    'bcache_disk', 'cache_disk', 'bcache_backend',
                    'cache_backend', 'osd_disk', 'osd_data',
                    'journal_data'}
                for disk in host_disk_info.get('disks', []):
                    disk_with_osd_tag = \
                        list(osd_disk_type & set(disk.get('tag', [])))
                    if disk_with_osd_tag:
                        disk_name = disk.get('diskname', '').split('/dev/')[1]
                        osd_disks.append(disk_name)
                return {'osd_disks': {'check_result': 'success',
                                      'osd_disks': osd_disks}}
            else:
                LOG.warning('Get host osd disks from ceph for host %s '
                            'failed: %s' %
                            (host_meta.get('name'),
                             host_disk_info.get('error_message')))
                return {'osd_disks': {'check_result': 'failed',
                                      'osd_disks': osd_disks}}
        except Exception as e:
            msg = "Get host osd disks failed for host %s: %s" % \
                  (host_meta.get('name'), e)
            LOG.warning(msg)
            return {'osd_disks': {'check_result': 'failed',
                                  'osd_disks': osd_disks}}

    def get_hosts_with_instance(self, req):
        self._enforce(req, 'get_hosts_with_instance')
        try:
            hosts_with_instance_names = []
            nova_client_info = daisy_cmn.get_nova_client(req)
            nova_client = nova_client_info['client']
            token_id = nova_client_info['token_id']
            nova_url = nova_client_info['nova_url']
            hosts_with_instance = nova_client. \
                get_hosts_with_instance(token_id, nova_url)
            hosts_with_instance_info = hosts_with_instance.get('servers', [])
            for host_info in hosts_with_instance_info:
                hosts_with_instance_names.append(
                    host_info.get('OS-EXT-SRV-ATTR:host'))
            hosts_names = list(set(hosts_with_instance_names))
            return {'instance_meta': {'hosts_names': hosts_names}}
        except Exception as e:
            msg = 'Get host with instance failed: %s' % e
            LOG.warning(msg)
            return {'instance_meta': {'hosts_names': []}}

    def get_hosts_can_not_restart(self, req):
        self._enforce(req, 'get_hosts_can_not_restart')
        try:
            nova_client_info = daisy_cmn.get_nova_client(req)
            nova_client = nova_client_info['client']
            token_id = nova_client_info['token_id']
            nova_url = nova_client_info['nova_url']
            hosts_names = nova_client.get_hosts_can_not_restart(
                token_id, nova_url
            )
        except Exception as e:
            msg = 'Get hosts can not restart failed: %s' % e
            LOG.warning(msg)
            hosts_names = []
        return {'hosts': {'hosts_names': hosts_names}}


class HostDeserializer(wsgi.JSONRequestDeserializer):
    """Handles deserialization of specific controller method requests."""

    def _deserialize(self, request):
        result = {}
        result["host_meta"] = utils.get_host_meta(request)
        return result

    def add_host(self, request):
        return self._deserialize(request)

    def delete_host(self, request):
        return self._deserialize(request)

    def update_host(self, request):
        return self._deserialize(request)

    def discover_host(self, request):
        return self._deserialize(request)

    def add_discover_host(self, request):
        return self._deserialize(request)

    def update_discover_host(self, request):
        return self._deserialize(request)

    def update_support_vf(self, request):
        return self._deserialize(request)

    def host_check(self, request):
        return self._deserialize(request)

    def get_host_osd_disks(self, request):
        return self._deserialize(request)


class HostSerializer(wsgi.JSONResponseSerializer):
    """Handles serialization of specific controller method responses."""

    def add_host(self, response, result):
        host_meta = result['host_meta']
        response.status = 201
        response.headers['Content-Type'] = 'application/json'
        body = self.to_json(dict(host=host_meta))
        response.body = encodeutils.to_utf8(body)
        return response

    def delete_host(self, response, result):
        host_meta = result['host_meta']
        response.status = 201
        response.headers['Content-Type'] = 'application/json'
        body = self.to_json(dict(host=host_meta))
        response.body = encodeutils.to_utf8(body)
        return response

    def get_host(self, response, result):
        host_meta = result['host_meta']
        response.status = 201
        response.headers['Content-Type'] = 'application/json'
        body = self.to_json(dict(host=host_meta))
        response.body = encodeutils.to_utf8(body)
        return response

    def get_host_column(self, response, result):
        host_meta = result['host_meta']
        response.status = 201
        response.headers['Content-Type'] = 'application/json'
        body = self.to_json(dict(host=host_meta))
        response.body = encodeutils.to_utf8(body)
        return response

    def get_interface(self, response, result):
        response.status = 201
        response.headers['Content-Type'] = 'application/json'
        body = self.to_json(dict(interface=result))
        response.body = encodeutils.to_utf8(body)
        return response

    def discover_host(self, response, result):
        host_meta = result
        response.status = 201
        response.headers['Content-Type'] = 'application/json'
        body = self.to_json(dict(host_meta))
        response.body = encodeutils.to_utf8(body)
        return response

    def add_discover_host(self, response, result):
        host_meta = result['host_meta']
        response.status = 201
        response.headers['Content-Type'] = 'application/json'
        body = self.to_json(dict(host=host_meta))
        response.body = encodeutils.to_utf8(body)
        return response

    def update_discover_host(self, response, result):
        host_meta = result['host_meta']
        response.status = 201
        response.headers['Content-Type'] = 'application/json'
        body = self.to_json(dict(host=host_meta))
        response.body = encodeutils.to_utf8(body)

    def update_support_vf(self, response, result):
        host_meta = result['result']
        response.status = 201
        response.headers['Content-Type'] = 'application/json'
        body = self.to_json(dict(host=host_meta))
        response.body = encodeutils.to_utf8(body)

    def get_discover_host_detail(self, response, result):
        host_meta = result['host_meta']
        response.status = 201
        response.headers['Content-Type'] = 'application/json'
        body = self.to_json(dict(host=host_meta))
        response.body = encodeutils.to_utf8(body)
        return response

    def host_check(self, response, result):
        host_meta = result['check_result']
        response.status = 201
        response.headers['Content-Type'] = 'application/json'
        body = self.to_json(dict(host=host_meta))
        response.body = encodeutils.to_utf8(body)

    def get_cluster_ha_vip(self, response, result):
        response.status = 201
        response.headers['Content-Type'] = 'application/json'
        body = self.to_json(result)
        response.body = encodeutils.to_utf8(body)

    def get_host_osd_disks(self, response, result):
        disk_meta = result['osd_disks']
        response.status = 201
        response.headers['Content-Type'] = 'application/json'
        body = self.to_json(dict(osd_disks=disk_meta))
        response.body = encodeutils.to_utf8(body)
        return response

    def get_hosts_with_instance(self, response, result):
        host_meta = result['instance_meta']
        response.status = 201
        response.headers['Content-Type'] = 'application/json'
        body = self.to_json(dict(hosts=host_meta))
        response.body = encodeutils.to_utf8(body)
        return response


def create_resource():
    """Hosts resource factory method"""
    deserializer = HostDeserializer()
    serializer = HostSerializer()
    return wsgi.Resource(Controller(), deserializer, serializer)
